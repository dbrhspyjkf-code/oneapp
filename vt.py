"""语音输入引擎 (xiaozhi 云 ASR; 自包含, ≈ime.py 定位 — 任何 app 可复用).

链路: 本进程 → ws_bridge.py 子进程 (xiaozhi WebSocket, opus 16k) → 云端
ASR → {"event":"stt"} 文本. 收音 arecord (ES8389, 16k s16 mono), 录前
mixer 重置+底噪闭环 (漂移态底噪 rms≈3700, 云端只听到噪声 → 识别全废).

双模 (stdlib-only):
  import vt; v = vt.Voice(tag="oneapp")          # UI app: 非阻塞轮询
    v.start(target) / v.stop() / v.cancel() / v.take() / v.phase
  python3 vt.py --max 30                          # CLI: 阻塞一轮
    stdout 打印识别文本 (exit 0); 失败写 stderr (exit 1/2)

桥接器进程轮间保活 (90s 空闲回收): 第二轮起 0 连接延迟; error/goodbye/
EOF 自动判死, 下轮重启; 父进程死 → stdin EOF → 桥自退. 同 DEVICE_ID 与
xiaozhi 主助手互斥, 靠 launcher 暂停语义 (与 dashzero 语音输入同约定).
"""
import base64
import json
import os
import select
import struct
import subprocess
import sys
import threading
import time

BRIDGE = "/usr/share/APPLaunch/share/xiaozhi/ws_bridge.py"
IDENTITY_PATH = os.path.expanduser("~/.config/xiaozhi/sim_identity.env")
BRIDGE_URL = "wss://api.tenclass.net/xiaozhi/v1/"
BRIDGE_TOKEN = "test-token"
REC_DEV = "plughw:CARD=ES8389Audio,DEV=0"
IDLE_REAP = 90.0                        # 桥空闲回收 (秒)


# 防孤儿不靠 PDEATHSIG (preexec_fn 在多线程进程里 fork 竞态: 子进程卡死
# 在 exec 前 — 活着/零字节/不退出, 2026-12-02 用户 app 内两轮 nb=0 而单线
# 程探针正常; 蓝牙音箱的 ffplay 仍用 PDEATHSIG 因播放无人读管道)。这里
# 收音/桥都有 EOF 自退: 桥 stdin EOF → 自发 exit, arecord 写断管 → EPIPE 退。
_PROC_KW = {"start_new_session": True} if sys.platform.startswith("linux") \
    else {}
_AUDIO_ENV = dict(os.environ,
                  XDG_RUNTIME_DIR=os.environ.get("XDG_RUNTIME_DIR",
                                                 "/run/user/1000"))

# ── 录音 mixer (单源; oneapp dash.py 的 rec_mixer_apply 即本函数别名) ──
# amixer 路由照抄 xiaozhi_launcher 已知良好配置 — 驱动默认态=错误路由
# (底噪 RMS 2767, 配置后 258), 且会漂. 数值控制必须 cset numid 直写 (本机
# sset 对全名报找不到, 模糊匹配时灵时不灵); numid 由驱动固定枚举顺序,
# ES8389 同内核版本稳定. 录前回读全表取证, 不符即报漂移项.
REC_MIXER = [
    ("str", "ADC MUX", "AMIC"),
    ("str", "PGAL Select", "DifferentialL"),
    ("str", "PGAR Select", "DifferentialR"),
    ("num", 2, 160),                     # ADCL Capture Volume 0-255
    ("num", 3, 160),                     # ADCR Capture Volume
    ("num", 4, 6),                       # ADCL PGA Volume 0-14 ×3dB
    ("num", 5, 6),                       # ADCR PGA Volume
    ("num", 19, 0),                      # ADC2DAC Mixer Volume
    ("str", "ADC Mixer DACL ADCL Mixer", "off"),   # 防 DAC→ADC 回环
    ("str", "ADC Mixer DACR ADCR Mixer", "off"),
]


def rec_mixer_apply():
    """应用录音 mixer 配置并逐项回读验证. → (ok, 失败项描述).

    回读走 amixer contents 全表 (numid 与 name= 同行, enum 的 values= 是
    索引需经 items 表映射成名字)."""
    for kind, ident, v in REC_MIXER:
        if kind == "num":
            subprocess.run(["amixer", "-c", "1", "cset", "numid=%d" % ident,
                            "--", str(v)],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=4, check=False)
        else:
            subprocess.run(["amixer", "-c", "1", "sset", ident, v],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=4, check=False)
    try:
        out = subprocess.run(["amixer", "-c", "1", "contents"],
                             capture_output=True, text=True,
                             timeout=6).stdout
    except Exception:
        return False, "amixer contents 回读失败"
    vals, enum_items, name, numid = {}, {}, None, None
    for ln in out.splitlines():
        s = ln.strip()
        if "name='" in s:
            name = s.split("name='", 1)[1].rsplit("'", 1)[0]
            numid = None
            if s.startswith("numid="):
                numid = int(s.split("numid=", 1)[1].split(",")[0])
        elif s.startswith("; Item #") and name and "'" in s:
            enum_items.setdefault(name, []).append(s.split("'")[1])
        elif s.startswith(": values=") and name:
            v0 = s[len(": values="):].strip()
            vals[name] = v0
            if numid is not None:
                vals[numid] = v0
    bad = []
    for kind, ident, v in REC_MIXER:
        if kind == "num":
            cur = vals.get(ident)
            ok = (cur is not None
                  and cur.split(",")[0][:1].isdigit()
                  and float(cur.split(",")[0]) >= float(v))
            label = "numid%d" % ident
        else:
            cur = vals.get(ident)
            if cur and ident in enum_items \
                    and cur.split(",")[0][:1].isdigit():
                idx = int(cur.split(",")[0])
                cur = (enum_items[ident][idx]
                       if idx < len(enum_items[ident]) else cur)
            ok = cur is not None and cur.split(",")[0] == v
            label = ident
        if not ok:
            bad.append("%s=%s≠%s" % (label, cur, v))
    return (not bad), ";".join(bad)


class Voice:
    """一轮收音→转写状态机 (worker 线程跑, UI 线程只读属性/轮询 take).

    phase: idle|listening|transcribing|done; take() 弹出已完成结果
    (target, text, err) — 取消轮不出结果 (phase 回 idle).
    测试注入点: _spawn_bridge / _spawn_mic 换成假件即可跑真状态机
    (时间常数可按实例缩小加速测试).
    """

    CONNECT_WAIT = 8.0                    # 桥 hello 握手上限 (秒)
    STOP_WAIT = 6.0                       # 收音后等 stt 上限 (秒)
    STT_WAIT = 5.0                        # post-wait 二段等 stt
    VAD_TAIL = 1.2                        # 尾静音自动收音 (秒)
    VAD_MINB = 24000                      # 自动收音最少音频 (~0.75s)
    MIC_RETRY_AT = 1.2                    # 零字节重开间隔 (秒)
    MIC_RESPAWNS = 3                      # 静音重开次数上限
    MIC_TOTAL = 8.0                       # 静音总预算 (重开耗尽后再等这么久 → 不可用)

    def __init__(self, tag="app", mixer_apply=None, rec_max=60,
                 bridge_path=BRIDGE, identity_path=IDENTITY_PATH,
                 log_path="/tmp/zero_vt.log"):
        self.tag = tag
        self.mixer_apply = mixer_apply or rec_mixer_apply
        self.rec_max = rec_max
        self.bridge_path = bridge_path
        self.identity_path = identity_path
        self.log_path = log_path
        self.phase = "idle"
        self.target = None
        self.started = 0.0
        self.text = None                       # 最近一轮结果 (诊断直读)
        self.err = None
        self._th = None
        self._stop = threading.Event()         # 收音转写 (graceful)
        self._cancel = threading.Event()       # 硬取消 (丢弃)
        self._br = None                        # 保活桥接器进程
        self._br_buf = b""                     # 桥 stdout 行缓冲 (跨轮续用)
        self._br_last = ""                     # 最近一条桥事件 (诊断/判死)
        self._reap = None                      # 空闲回收定时器
        self._lock = threading.Lock()
        self._done_q = []                      # 完成轮队列 (take 弹出)

    # ── 可用性与身份 ──
    def _identity(self):
        did = cid = ""
        try:
            for line in open(self.identity_path):
                if line.startswith("DEVICE_ID="):
                    did = line.split("=", 1)[1].strip()
                elif line.startswith("CLIENT_ID="):
                    cid = line.split("=", 1)[1].strip()
        except Exception:
            pass
        return did, cid

    def available(self):
        did, cid = self._identity()
        return bool(did and cid and os.path.exists(self.bridge_path))

    # ── 子进程工厂 (测试注入口) ──
    def _spawn_bridge(self):
        did, cid = self._identity()
        return subprocess.Popen(
            [sys.executable, self.bridge_path,
             "--url", BRIDGE_URL, "--token", BRIDGE_TOKEN,
             "--device-id", did, "--client-id", cid],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, **_PROC_KW)

    def _spawn_mic(self):
        try:
            err = open(self.log_path, "a")     # arecord 自述进诊断日志
        except Exception:
            err = subprocess.DEVNULL
        return subprocess.Popen(
            ["arecord", "-D", REC_DEV, "-f", "S16_LE",
             "-r", "16000", "-c", "1", "-t", "raw"],
            stdout=subprocess.PIPE, stderr=err,
            env=_AUDIO_ENV, **_PROC_KW)

    # ── UI 线程接口 ──
    def start(self, target):
        """开始一轮收音. 已在轮中/引擎不可用 → False."""
        if self._th and self._th.is_alive():
            return False
        if not self.available():
            return False
        self._reap_cancel()
        self.target = target
        self.text = None
        self.err = None
        self._stop.clear()
        self._cancel.clear()
        self.phase = "listening"
        self.started = time.monotonic()
        self._th = threading.Thread(target=self._worker,
                                    args=(target,), daemon=True)
        self._th.start()
        return True

    def stop(self):
        """收音转写 (listening → transcribing)."""
        self._stop.set()

    def cancel(self):
        """硬取消当轮 (丢弃结果, phase 回 idle)."""
        self._cancel.set()
        self._stop.set()

    def toggle(self):
        """TAB 语义: 空闲=开收 / 聆听=收音转写 / 转写中=取消. 返回新态."""
        if self.phase == "listening":
            self.stop()
            return "transcribing"
        if self.phase == "transcribing":
            self.cancel()
            return "idle"
        self.start(self.target)            # 复用上轮 target (app 会重设)
        return self.phase

    def take(self):
        """弹出已完成轮结果 (target, text, err); 无/已取/取消轮 → None."""
        with self._lock:
            return self._done_q.pop(0) if self._done_q else None

    def close(self):
        """收掉桥与定时器 (app 退出调)."""
        self._reap_cancel()
        self.cancel()
        self._br_kill()

    @staticmethod
    def _kill_mic(mic):
        """SIGTERM + 回收 — 采集口释放以进程退出为准, 不 wait 等于没释放."""
        if mic is None:
            return
        try:
            mic.terminate()
        except Exception:
            pass
        try:
            mic.wait(timeout=2)
        except Exception:
            try:
                mic.kill()
            except Exception:
                pass

    # ── WiFi PSM (2026-12-02 破案: PSM 下流式 TCP 停摆 — 桥接器消费不动,
    #   worker 阻塞, arecord XRUN 丢音 → 云端只拿到碎片 → 识别全废; 蓝牙
    #   卡顿案同机制. launcher 免密窄 sudoers 同款命令, 无规则时降级跳过) ──
    def _psm_set(self, on, vlog):
        try:
            r = subprocess.run(["sudo", "-n", "/usr/sbin/iw", "dev", "wlan0",
                                "set", "power_save", "on" if on else "off"],
                               capture_output=True, timeout=4)
            vlog("psm %s rc=%d" % (on, r.returncode))
        except Exception as e:
            vlog("psm err: %r" % e)

    # ── 保活桥 ──
    def _br_kill(self):
        br, self._br, self._br_buf = self._br, None, b""
        if br is not None:
            try:
                br.stdin.close()
            except Exception:
                pass
            try:
                br.terminate()
            except Exception:
                pass

    def _reap_arm(self):
        self._reap_cancel()
        self._reap = threading.Timer(IDLE_REAP, self._br_kill)
        self._reap.daemon = True
        self._reap.start()

    def _reap_cancel(self):
        if self._reap is not None:
            self._reap.cancel()
            self._reap = None

    def _poll_line(self, fd, timeout):
        """非阻塞读桥一行: str / None(EOF) / ""(超时)."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            nl = self._br_buf.find(b"\n")
            if nl >= 0:
                line = self._br_buf[:nl].decode(errors="replace")
                self._br_buf = self._br_buf[nl + 1:]
                return line
            r, _, _ = select.select([fd], [], [], 0.2)
            if r:
                try:
                    d = os.read(fd, 16384)
                except Exception:
                    return None
                if not d:
                    return None
                self._br_buf += d
        return ""

    def _ensure_bridge(self, vlog):
        """取活桥: 复用 (先排空轮间残留事件) 或新连 (hello ≤8s).
        返回 (proc, fd) 或 None."""
        if self._br is not None and self._br.poll() is None:
            fd = self._br.stdout.fileno()
            dead, last = False, ""
            while True:                    # 排空残留 (goodbye/error/tts)
                line = self._poll_line(fd, 0.15)
                if line is None:           # EOF → 桥已死
                    dead = True
                    break
                if line == "":             # 排空完
                    break
                last = line
                if '"goodbye"' in line or '"error"' in line:
                    dead = True
                    break
            if not dead:
                return self._br, fd
            vlog("stale bridge (%s) — respawn" % (last or "eof")[:60])
            self._br_kill()
        try:
            br = self._spawn_bridge()
        except Exception as e:
            vlog("spawn fail: %r" % e)
            return None
        self._br, self._br_buf, self._br_last = br, b"", ""
        fd = br.stdout.fileno()
        line = self._poll_line(fd, self.CONNECT_WAIT)
        if line is None or '"connected"' not in (line or ""):
            vlog("fail: no connected (line=%r)" % (line or "")[:60])
            self._br_kill()
            return None
        return br, fd

    # ── mixer 底噪闭环 ──
    def _mixer_noise(self, vlog):
        """mixer 重置 → 实测底噪; 仍噪 (>1200) 再来一轮并 dump 取证.
        返回净噪 rms (VAD 阈值基准)."""
        def _measure():
            mic = self._spawn_mic()
            got = b""
            t0 = time.monotonic()
            while time.monotonic() - t0 < 0.3:
                r, _, _ = select.select([mic.stdout], [], [], 0.1)
                if r:
                    got += os.read(mic.stdout.fileno(), 4096)
            self._kill_mic(mic)
            n = len(got) // 2
            if n < 100:
                return 0.0
            sm = struct.unpack("<%dh" % n, got[:n * 2])
            return (sum(v * v for v in sm) / n) ** 0.5

        noise = 0.0
        for attempt in (1, 2):
            try:
                ok, bad = self.mixer_apply()
                if not ok:
                    vlog("mixer apply #%d FAIL: %s" % (attempt, bad[:150]))
            except Exception as e:
                vlog("mixer reset err: %r" % e)
                ok = False
            m = _measure()
            noise = min(noise, m) if attempt > 1 else m
            vlog("mixer reset #%d noise-rms=%.0f" % (attempt, noise))
            if ok and noise <= 1200:
                return noise
        vlog("STILL NOISY after 2 resets — dumping capture controls:")
        try:
            r = subprocess.run(["amixer", "-c", "1", "contents"],
                               capture_output=True, text=True, timeout=5)
            vlog(r.stdout[:4000])
        except Exception:
            pass
        return noise

    # ── worker ──
    def _vlog(self, msg):
        """诊断日志 (100KB 上限): 识别问题先看这里."""
        try:
            if os.path.exists(self.log_path) \
                    and os.path.getsize(self.log_path) > 100 * 1024:
                os.truncate(self.log_path, 0)
            with open(self.log_path, "a") as f:
                f.write("%s [%s] %s\n" % (time.strftime("%m-%d %H:%M:%S"),
                                          self.tag, msg))
        except Exception:
            pass

    def _worker(self, target):
        vlog = self._vlog
        vlog("start target=%s" % target)
        t0 = time.monotonic()
        text = None
        streamed = False
        mic = None
        nb = 0                          # 已送云端字节 (诊断)
        max_rms = 0.0                   # 峰值能量 (诊断/调阈值)
        speech = False                  # 检测到开口 (能量>阈值)
        br_dead = False                 # 桥 EOF/goodbye/error 而死
        try:
            got = self._ensure_bridge(vlog)
            if got is None:
                self.err = "连接失败"
                return
            br, fd = got
            if self._cancel.is_set():
                return
            wfd = br.stdin

            def send(obj):
                try:
                    wfd.write((json.dumps(obj) + "\n").encode())
                    wfd.flush()
                except Exception:
                    pass

            self._psm_set(False, vlog)     # 上行流期间禁 WiFi 省电
            noise = self._mixer_noise(vlog)
            vad_th = max(800.0, noise * 2.0)   # 自适应开口阈值 (×3+下限600
                # 在底噪 1362 时给出 4087, 真语音 rms 1424 被吞 — 2026-12-02)
            send({"cmd": "listen_start"})
            mic = self._spawn_mic()
            mfd = mic.stdout.fileno()
            stop_at = None
            sil_at = None                   # 尾静音起始
            prog_at = time.monotonic()      # 上次 mic 字节推进时刻
            prog_nb = 0
            respawns = 0
            vlog("connected, mic on (noise=%.0f th=%.0f)" % (noise, vad_th))
            while True:
                now = time.monotonic()
                if self._cancel.is_set():
                    vlog("canceled by user (nb=%d)" % nb)
                    return
                if self._stop.is_set() and stop_at is None:
                    stop_at = now
                    self._kill_mic(mic)
                    send({"cmd": "listen_stop"})
                    self.phase = "transcribing"
                if stop_at is not None and now - stop_at > self.STOP_WAIT:
                    break                          # 收音后 6s 还没 stt → 放弃
                if now - t0 >= self.rec_max:
                    break
                r, _, _ = select.select([mfd], [], [], 0.1)
                if r:
                    chunk = os.read(mfd, 16384)
                    if chunk:
                        streamed = True
                        nb += len(chunk)
                        # VAD-lite: 开口(能量>阈值)后尾静音 1.2s 自动收音 —
                        # 不依赖手动再按 (残句 1s 是识别不准主因, 日志实证)
                        try:
                            ns = len(chunk) // 2
                            sm = struct.unpack("<%dh" % ns, chunk[:ns * 2])
                            rms = (sum(v * v for v in sm) / ns) ** 0.5
                            max_rms = max(max_rms, rms)
                            if rms > vad_th:
                                speech = True
                                sil_at = None
                            elif speech and sil_at is None:
                                sil_at = now
                        except Exception:
                            rms = 0.0
                        send({"cmd": "audio",
                              "pcm": base64.b64encode(chunk).decode()})
                    elif stop_at is None:          # 麦克风意外 EOF
                        stop_at = now
                        self._kill_mic(mic)
                        send({"cmd": "listen_stop"})
                        self.phase = "transcribing"
                if nb == prog_nb:
                    # 零字节 1.2s = 本把 open 没拿到流 (驱动半死态: open 成功
                    # banner 正常但 ADC 不吐) → 完整回收后 fresh open, 3 次兜底
                    if now - prog_at > self.MIC_RETRY_AT \
                            and respawns < self.MIC_RESPAWNS \
                            and stop_at is None:
                        respawns += 1
                        vlog("mic silent %.1fs nb=%d — respawn #%d"
                             % (now - prog_at, nb, respawns))
                        self._kill_mic(mic)
                        mic = self._spawn_mic()
                        mfd = mic.stdout.fileno()
                        prog_at = now
                    elif now - prog_at > self.MIC_TOTAL:
                        self.err = "麦克风不可用"    # 重开也没救回来
                        vlog("mic stall %.1fs nb=%d — abort"
                             % (now - prog_at, nb))
                        self._kill_mic(mic)
                        break
                else:
                    prog_at, prog_nb = now, nb
                # VAD 自动收音: 每轮循环必查 (不随音频块到达 — 流停顿/
                # 积压时尾静音超时也要生效, 否则空转到 rec_max)
                if speech and sil_at is not None and stop_at is None \
                        and now - sil_at > self.VAD_TAIL \
                        and nb > self.VAD_MINB:
                    speech = False          # 说完 (≥0.75s 音 + 尾静音)
                    vlog("auto-stop (nb=%d rms=%.0f)" % (nb, max_rms))
                    try:
                        mic.terminate()
                    except Exception:
                        pass
                    send({"cmd": "listen_stop"})
                    self.phase = "transcribing"
                    stop_at = now
                line = self._poll_line(fd, 0.02)
                if line is None:
                    self.err = "连接中断"
                    br_dead = True
                    vlog("bridge exited mid-stream (nb=%d)" % nb)
                    self._br_kill()
                    break                          # 桥接器退出
                if line and '"stt"' in line:
                    try:
                        text = json.loads(line).get("text", "").strip()
                    except Exception:
                        text = ""
                    break
                if line and ('"error"' in line or '"goodbye"' in line):
                    vlog("bridge line: %s" % line[:80])
                    br_dead = True
                    self._br_kill()
                    break
            if text is None and stop_at is not None and not br_dead \
                    and not self._cancel.is_set():
                t2 = time.monotonic()
                while time.monotonic() - t2 < self.STT_WAIT:
                    line = self._poll_line(fd, 0.3)
                    if line is None:
                        br_dead = True
                        self._br_kill()
                        break
                    if line and '"stt"' in line:
                        try:
                            text = json.loads(line).get("text", "").strip()
                        except Exception:
                            text = ""
                        break
                    if line and '"error"' in line:
                        vlog("bridge line: %s" % line[:80])
                        br_dead = True
                        self._br_kill()
                        break
        finally:
            self._psm_set(True, vlog)      # 轮末恢复省电 (launcher 语义)
            self._kill_mic(mic)
            if self._br is not None and self._br.poll() is None:
                try:                       # 掐 LLM/TTS 管线; 桥保活复用
                    self._br.stdin.write(b'{"cmd":"abort"}\n')
                    self._br.stdin.flush()
                except Exception:
                    self._br_kill()
            if self._cancel.is_set():
                self.phase = "idle"        # 取消轮不出结果
            else:
                self.text = text if text else None
                if text is None and not self.err:
                    # 有开口能量仍无 stt = 云端静默 (免费链路异常/限流), 否则没说话
                    # (以 speech 为准, streamed 会把纯静音也误报成云端故障)
                    self.err = ("云端无响应" if speech else "未识别到语音")
                vlog("done text=%r err=%s nb=%dB rms=%.0f elapsed=%.1fs" % (
                    self.text, self.err, nb, max_rms,
                    time.monotonic() - t0))
                with self._lock:
                    self._done_q.append((target, self.text, self.err))
                self.phase = "done"
                self._reap_arm()           # 桥空闲 90s 回收


def main(argv=None, voice=None):
    """CLI: 阻塞一轮收音→转写, stdout 打印文本. 供任何语言/脚本 popen."""
    import argparse
    ap = argparse.ArgumentParser(description="ZERO 语音输入 (xiaozhi ASR)")
    ap.add_argument("--max", type=int, default=30, help="收音上限秒")
    ap.add_argument("--tag", default="cli", help="日志标签")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    args = ap.parse_args(argv)
    if voice is None:
        voice = Voice(tag=args.tag, rec_max=args.max)
    v = voice
    if not v.available():
        print("vt: 不可用 (缺 %s 或 %s)" % (v.bridge_path, v.identity_path),
              file=sys.stderr)
        return 2
    if not v.start("cli"):
        print("vt: 忙", file=sys.stderr)
        return 1
    t0 = time.monotonic()
    while v.phase in ("listening", "transcribing") \
            and time.monotonic() - t0 < args.max + 20:
        time.sleep(0.05)
    r = v.take()
    if r and r[1]:
        print(json.dumps({"text": r[1]}, ensure_ascii=False)
              if args.json else r[1])
        return 0
    print("vt: %s" % (r[2] if r and r[2] else "失败"), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
