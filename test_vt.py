#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""vt.py 语音输入引擎测试 (假桥/假麦, 全离线): python3 test_vt.py

FakeBridge/FakeMic 走真 os.pipe (worker 的 select/os.read 真跑), 只把
xiaozhi WebSocket 和 arecord 换成脚本化假件; 时间常数按实例缩小加速.
"""

import os
import select
import struct
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vt as vtmod

LOUD = struct.pack("<1600h", *([3000] * 1600))    # 3200B, rms≈3000 (开口)
SIL = struct.pack("<1600h", *([10] * 1600))       # 静音 (底噪)
STT = '{"event":"stt","text":"你好 世界。"}'


class FakeProc:
    """真管道假进程: stdout 可 select/os.read, stdin 写入可观测."""

    def __init__(self, on_cmd=None):
        sr, sw = os.pipe()
        ir, iw = os.pipe()
        self._sw = sw                          # 假件写 stdout (worker 读)
        self._ir = ir                          # 观测 worker 写来的 cmd
        self.stdout = os.fdopen(sr, "rb", buffering=0)
        self.stdin = os.fdopen(iw, "wb", buffering=0)
        self.alive = True
        self.cmds = []
        self._lk = threading.Lock()
        threading.Thread(target=self._cmd_loop, daemon=True).start()
        if on_cmd:
            self._on_cmd = on_cmd

    def _on_cmd(self, s):                      # 默认只记账
        pass

    def _cmd_loop(self):
        buf = b""
        while True:
            try:
                d = os.read(self._ir, 4096)
            except OSError:
                break
            if not d:
                break
            buf += d
            while b"\n" in buf:
                ln, buf = buf.split(b"\n", 1)
                s = ln.decode(errors="replace")
                with self._lk:
                    self.cmds.append(s)
                self._on_cmd(s)

    def fileno(self):
        return self.stdout.fileno()

    def emit(self, s):
        try:
            os.write(self._sw, (s + "\n").encode())
        except OSError:
            pass

    def feed(self, b):
        try:
            os.write(self._sw, b)
        except OSError:
            pass

    def cmds_txt(self):
        with self._lk:
            return "\n".join(self.cmds)

    def terminate(self):
        with self._lk:
            if not self.alive:
                return
            self.alive = False
            try:
                os.close(self._sw)
            except OSError:
                pass

    kill = terminate

    def poll(self):
        return None if self.alive else 0

    def wait(self, timeout=None):
        return 0


class FakeBridge(FakeProc):
    """连上即发 connected; 见 listen_stop 发 stt (可关)."""

    def __init__(self, stt_on_stop=True, stt_delay=0.15):
        super().__init__(on_cmd=self._cmd)
        self.stt_on_stop = stt_on_stop
        self.stt_delay = stt_delay
        self.emit('{"event":"connected"}')

    def _cmd(self, s):
        if '"listen_stop"' in s and self.stt_on_stop:
            threading.Timer(self.stt_delay,
                            lambda: self.emit(STT)).start()


def mic_spawn(loud=10, sil=8, interval=0.08):
    """假麦: 静音前导盖过底噪实测窗口 (0.3s) → loud 帧 → sil 帧尾静音."""
    def spawn():
        p = FakeProc()

        def run():
            for _ in range(8):             # ~0.6s 静音前导
                if not p.alive:
                    return
                p.feed(SIL)
                time.sleep(0.07)
            for _ in range(loud):
                if not p.alive:
                    return
                p.feed(LOUD)
                time.sleep(0.01)
            for _ in range(sil):
                if not p.alive:
                    return
                p.feed(SIL)
                time.sleep(interval)
        threading.Thread(target=run, daemon=True).start()
        return p
    return spawn


def make_voice(bridge_spawn, mic_spawn):
    d = tempfile.mkdtemp(prefix="vtt")
    ident = os.path.join(d, "ident.env")
    open(ident, "w").write("DEVICE_ID=aa:bb\nCLIENT_ID=cid-1\n")
    brp = os.path.join(d, "bridge.py")
    open(brp, "w").write("#!/usr/bin/python3\n")
    v = vtmod.Voice(tag="t", mixer_apply=lambda: (True, ""),
                    bridge_path=brp, identity_path=ident,
                    log_path=os.path.join(d, "vt.log"))
    v.CONNECT_WAIT = 0.5
    v.STOP_WAIT = 0.8
    v.STT_WAIT = 0.6
    v.VAD_TAIL = 0.4
    v.VAD_MINB = 8000                      # 3 帧响声即够 (真机 ~0.75s)
    v.MIC_RETRY_AT = 99.0                  # 测试默认禁重开 (CM0 慢机会和喂
    #                                        音时序打架; 只在 test_mic_stall 开)
    v._spawn_bridge = bridge_spawn
    v._spawn_mic = mic_spawn
    return v


def wait_done(v, timeout=10):
    t0 = time.monotonic()
    while v.phase not in ("done", "idle") \
            and time.monotonic() - t0 < timeout:
        time.sleep(0.02)
    return v.phase


def counter_spawn(factory, log):
    def spawn():
        log.append(factory())
        return log[-1]
    return spawn


def test_vad_auto():
    """开口→尾静音自动收音→stt 落地, 全程无手动 stop."""
    brs = []
    v = make_voice(counter_spawn(lambda: FakeBridge(), brs),
                   mic_spawn(loud=10, sil=8, interval=0.08))
    assert v.available()
    assert v.start("idea")
    assert wait_done(v) == "done"
    r = v.take()
    assert r == ("idea", "你好 世界。", None), r
    cmds = brs[0].cmds_txt()
    assert '"listen_start"' in cmds and '"listen_stop"' in cmds
    assert '"audio"' in cmds


def test_manual_stop():
    """收音中手动 stop → transcribing → stt."""
    brs = []
    v = make_voice(counter_spawn(lambda: FakeBridge(), brs),
                   mic_spawn(loud=120, sil=4, interval=0.3))
    v.start("mu")
    time.sleep(1.0)                  # 过静音前导 (0.6s), 必在响声段中段
                                     # (loud 至 2.4s — 自动收音要等尾静音,
                                     # 不会抢跑; CM0 慢机同款安全)
    assert v.phase == "listening"
    v.stop()
    assert wait_done(v) == "done"
    assert v.take() == ("mu", "你好 世界。", None)


def test_no_speech():
    """没说话 (无开口能量) → 未识别到语音."""
    brs = []
    v = make_voice(counter_spawn(lambda: FakeBridge(stt_on_stop=False), brs),
                   mic_spawn(loud=0, sil=8, interval=0.08))
    v.start("idea")
    time.sleep(0.3)
    v.stop()
    assert wait_done(v) == "done"
    r = v.take()
    assert r[1] is None and r[2] == "未识别到语音", r


def test_cloud_silent():
    """流了音频但云端无 stt → 云端无响应 (免费链路抖动分类)."""
    brs = []
    v = make_voice(counter_spawn(lambda: FakeBridge(stt_on_stop=False), brs),
                   mic_spawn(loud=30, sil=6, interval=0.3))
    v.start("idea")
    time.sleep(1.8)                  # 过静音前导, 响声段已在读 (CM0 慢机
                                     # worker ~0.2s/圈, 0.8s 不够读到响段)
    v.stop()
    assert wait_done(v) == "done"
    r = v.take()
    assert r[1] is None and r[2] == "云端无响应", r


def test_connect_fail():
    """桥 spawn 抛异常 → 连接失败."""
    def boom():
        raise RuntimeError("no exec")
    v = make_voice(boom, mic_spawn())
    v.start("idea")
    assert wait_done(v) == "done"
    r = v.take()
    assert r[1] is None and r[2] == "连接失败", r


def test_connect_timeout():
    """桥不回 connected → 连接失败."""
    class Dumb(FakeProc):
        pass
    v = make_voice(lambda: Dumb(), mic_spawn())
    v.start("idea")
    assert wait_done(v) == "done"
    assert v.take()[2] == "连接失败"


def test_bridge_die_and_respawn():
    """桥流中 EOF → 连接中断; 下一轮自动重启桥并成功 (spawn 数 2)."""
    brs = []
    first = [True]

    def factory():
        if not first[0]:
            return FakeBridge()            # 后续桥健康 (测自动重启)
        first[0] = False
        b = FakeBridge()
        n = {"audio": 0}

        def on_cmd(s):
            if '"audio"' in s:
                n["audio"] += 1
                if n["audio"] >= 2:
                    b.terminate()          # EOF mid-stream (仅第一个桥)
        b._on_cmd = on_cmd
        return b
    v = make_voice(counter_spawn(factory, brs),
                   mic_spawn(loud=30, sil=4, interval=0.3))
    v.start("idea")
    assert wait_done(v) == "done"
    r = v.take()
    assert r[1] is None and r[2] == "连接中断", r
    # 第二轮换新桥 → 成功
    v.start("idea")
    assert wait_done(v) == "done"
    assert v.take() == ("idea", "你好 世界。", None)
    assert len(brs) == 2, len(brs)


def test_keepalive_reuse():
    """两轮成功只 spawn 一个桥 (轮间保活, 0 连接延迟); PSM 每轮 off→on."""
    brs = []
    v = make_voice(counter_spawn(lambda: FakeBridge(), brs),
                   mic_spawn(loud=6, sil=6, interval=0.08))
    psm_log = []
    v._psm_set = lambda on, vlog: psm_log.append(on)
    v.start("idea")
    assert wait_done(v) == "done"
    assert v.take()[1] == "你好 世界。"
    v.start("idea")
    assert wait_done(v) == "done"
    assert v.take()[1] == "你好 世界。"
    assert len(brs) == 1, len(brs)
    assert brs[0].cmds_txt().count('"listen_start"') == 2
    assert psm_log == [False, True, False, True], psm_log


def test_stale_goodbye_respawn():
    """轮间桥被服务端 goodbye → 下轮自动换新桥."""
    brs = []
    v = make_voice(counter_spawn(lambda: FakeBridge(), brs),
                   mic_spawn(loud=6, sil=6, interval=0.08))
    v.start("idea")
    assert wait_done(v) == "done"
    v.take()
    brs[0].emit('{"type":"goodbye"}')      # 服务端挂断 (残留事件)
    time.sleep(0.05)
    v.start("idea")
    assert wait_done(v) == "done"
    assert v.take()[1] == "你好 世界。"
    assert len(brs) == 2, len(brs)


def test_cancel():
    """转写等待中取消 → phase 回 idle, 无结果."""
    brs = []
    v = make_voice(counter_spawn(lambda: FakeBridge(stt_on_stop=False), brs),
                   mic_spawn(loud=10, sil=20, interval=0.3))
    v.start("idea")
    time.sleep(0.3)
    v.stop()
    time.sleep(0.1)
    v.cancel()
    assert wait_done(v) == "idle"
    assert v.take() is None


def test_mic_stall():
    """麦 fork 后零字节 (多线程 preexec 竞态形态) → 看门狗 4s 内报 麦克风不可用."""
    brs = []

    spawned = [0]

    def dead_mic():
        spawned[0] += 1                     # 不喂任何数据 (respawn 计数验证)
        return FakeProc()
    v = make_voice(counter_spawn(lambda: FakeBridge(), brs), dead_mic)
    v.CONNECT_WAIT = 0.5
    v.STOP_WAIT = 0.8
    v.STT_WAIT = 0.6
    v.VAD_TAIL = 0.4
    v.VAD_MINB = 8000                      # 3 帧响声即够 (真机 ~0.75s)
    v.MIC_RETRY_AT = 0.3                   # 本测试专开重开 (make_voice 默认禁)
    v.MIC_RESPAWNS = 1
    v.MIC_TOTAL = 1.2
    v.start("idea")
    t0 = time.monotonic()
    assert wait_done(v) == "done"
    r = v.take()
    if r is None or r[2] != "麦克风不可用":   # 慢机时序竞态: 倾倒实例日志
        print("MIC_STALL DBG:", open(v.log_path).read()[-800:])
    assert r[1] is None and r[2] == "麦克风不可用", r
    assert time.monotonic() - t0 < 4, "watchdog too slow"
    assert spawned[0] == 3, spawned          # 底噪实测 1 + 主麦 1 + 重开 1


def test_identity_and_available():
    """身份缺一项 / 桥文件缺 → 不可用."""
    d = tempfile.mkdtemp(prefix="vtt")
    ident = os.path.join(d, "i.env")
    open(ident, "w").write("DEVICE_ID=x\n")     # 缺 CLIENT_ID
    brp = os.path.join(d, "b.py")
    open(brp, "w").write("#")
    v = vtmod.Voice(identity_path=ident, bridge_path=brp,
                    log_path=os.path.join(d, "l"))
    assert not v.available()
    open(ident, "w").write("DEVICE_ID=x\nCLIENT_ID=y\n")
    assert v.available()
    v2 = vtmod.Voice(identity_path=ident, bridge_path=os.path.join(d, "no"),
                     log_path=os.path.join(d, "l"))
    assert not v2.available()


def test_cli():
    """CLI 双模: 不可用 exit 2; 正常轮 stdout 出文本 exit 0."""
    import contextlib
    import io
    d = tempfile.mkdtemp(prefix="vtt")
    ident = os.path.join(d, "i.env")
    open(ident, "w").write("DEVICE_ID=x\nCLIENT_ID=y\n")
    miss = os.path.join(d, "no.py")
    v = vtmod.Voice(identity_path=ident, bridge_path=miss,
                    log_path=os.path.join(d, "l"))
    rc = vtmod.main(["--max", "5"], voice=v)
    assert rc == 2, rc
    # 正常轮
    brs = []
    v2 = make_voice(counter_spawn(lambda: FakeBridge(), brs),
                    mic_spawn(loud=8, sil=8, interval=0.08))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = vtmod.main(["--max", "10", "--json"], voice=v2)
    assert rc == 0, rc
    assert '"你好 世界。"' in out.getvalue(), out.getvalue()


if __name__ == "__main__":
    t0 = time.monotonic()
    test_vad_auto()
    test_manual_stop()
    test_no_speech()
    test_cloud_silent()
    test_connect_fail()
    test_connect_timeout()
    test_bridge_die_and_respawn()
    test_keepalive_reuse()
    test_stale_goodbye_respawn()
    test_cancel()
    test_mic_stall()
    test_identity_and_available()
    test_cli()
    print("ALL PASS %.1fs" % (time.monotonic() - t0))
