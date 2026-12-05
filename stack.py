#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""堆塔 (工具卡) — 游戏逻辑 + 等距投影几何. 不依赖 pygame (渲染/按键/音效接线
在 oneapp.py: draw_stack / stack_key / frame).

玩法同 car-dash games/stack (maitri-vv/3D-Blockstack, MIT): 方块沿 x / z 轴
交替从远处滑入, Enter/空格 放下 — 与下层重叠的部分留下成为新层, 露出的部分
掉落; 方块整个滑过塔顶 (或放得太早没搭上) = 结束, 得分 = 层数。
本版加两处: 完美对齐 (不裁 + 闪光 + 连击, 连击每满 3 次方块回宽一截)、
逐层加速。

坐标系: 层 i 占 y ∈ [i, i+1] (中心 i+0.5); x/z 为塔面坐标, 基座 3×3 居中原点。
"""

import colorsys
import functools
import math
import random
import time

BOX_H = 1.0                 # 层高 (单位)
BOX0 = 3.0                  # 初始边长
START = -9.0                # 滑入起点 (沿轴; 塔面在 0 附近 ±1.5)
V0, V_RAMP, V_MAX = 7.5, 0.16, 14.0     # 滑速 (单位/s): 初速 / 每层加速 / 上限
GRAV = 26.0                 # 碎块重力 (单位/s²); 原版是 cannon 刚体直直下落, 无横向漂移
LAND_MIN = 0.12              # 碎块落上塔层/已停碎块的最小重叠 (两轴各算), 再小 = 没搭着继续掉
COM_MARGIN = 0.02            # 碎块重心 (盒中心) 须落在托着它的面之内 (留这点余量), 悬空太多 = 翻下去
TIP_V = 1.0                  # 翻下去时沿悬出方向滑离的速度 (单位/s); 无旋转, 用滑离近似翻倒
PERFECT_TOL = 0.22          # |偏差| ≤ min(PERFECT_TOL, 边长×12%) = 完美
GROW_EVERY, GROW = 3, 0.35  # 连击每满 3 次 → 两轴各回宽 0.35 (上限初始边长)
HUE_STEP = 4.0              # 每层色相 +4° (car-dash 同款)
RING_T, SPARK_T = 0.6, 0.55  # 完美扩散环 / 火花 寿命 (秒)
OVER_LOCK = 0.5             # 结束后多久才接受重开 (防慌乱连按)
START_GRACE = 0.3           # 开局后多久内忽略放下 (同上)
DEBOUNCE = 0.06             # 两次放下最小间隔 (按键抖动)
MAX_DT = 0.1                # 单帧最大步长 (卡顿后不瞬移)

# 等距投影: 相机在 (+1,+1,+1) 方向正交俯视 (three.js (3,3,3) 机位同款):
#   屏幕 x ∝ (x−z)/√2, 屏幕 y ∝ (x+z−2y)/√6
ISO_X = 1 / math.sqrt(2)
ISO_Y = 1 / math.sqrt(6)
ISO_UP = 2 * ISO_Y          # 每单位高度的屏幕像素 (× 比例)


# ── 几何 (纯函数) ────────────────────────────────────────────────────────────
def proj(x, y, z, s, cx, cy, cam=0.0):
    """世界 (x,y,z) → 屏幕 (px,py). cam = 相机抬高的层数 (塔越长视野跟着上移)."""
    return (cx + ISO_X * s * (x - z),
            cy + ISO_Y * s * (x + z - 2.0 * (y - cam)))


def box_faces(x, y, z, w, d, h=BOX_H):
    """轴对齐长方体可见三面 (顶 / 左=+z 面 / 右=+x 面) 的四角世界坐标."""
    hw, hd, hh = w / 2.0, d / 2.0, h / 2.0
    yt, yb = y + hh, y - hh
    top = [(x - hw, yt, z - hd), (x + hw, yt, z - hd),
           (x + hw, yt, z + hd), (x - hw, yt, z + hd)]
    left = [(x - hw, yt, z + hd), (x + hw, yt, z + hd),
            (x + hw, yb, z + hd), (x - hw, yb, z + hd)]
    right = [(x + hw, yt, z + hd), (x + hw, yt, z - hd),
             (x + hw, yb, z - hd), (x + hw, yb, z + hd)]
    return top, left, right


def box_outline(top, left, right):
    """三面 → 外轮廓六边形 (描边用: 顶点 → 右点 → 右面底 → 底点 → 左面底 → 左点)."""
    return [top[0], top[1], right[2], right[3], left[3], top[3]]


def hue_of(rgb):
    """主题 accent 色 → 起始色相 (塔的第一层取主题色系, 逐层 +4° 推进)."""
    return colorsys.rgb_to_hsv(*[c / 255.0 for c in rgb[:3]])[0] * 360.0


def mix(c, t, f):
    """c 向 t 混合 f (0..1)."""
    return tuple(int(round(a + (b - a) * f)) for a, b in zip(c[:3], t[:3]))


@functools.lru_cache(maxsize=1024)   # 每帧逐层取色: 同 (色相, 层号) 直接查表
def layer_rgb(hue, i, flash=0.0):
    """第 i 层三面色 (顶 / 左 / 右) — 色相 hue+4i, 顶面最亮右侧最暗 (三面立方
    体积感); flash>0 整体向白闪 (放置/完美反馈)."""
    h = ((hue + i * HUE_STEP) % 360.0) / 360.0
    cols = [(colorsys.hsv_to_rgb(h, sv, v)) for sv, v in
            ((0.42, 1.0), (0.78, 0.82), (0.92, 0.54))]
    out = []
    for c in cols:
        rgb = tuple(int(round(v * 255)) for v in c)
        if flash > 0:
            rgb = mix(rgb, (255, 255, 255), min(1.0, flash) * 0.85)
        out.append(rgb)
    return tuple(out)


class Game:
    def __init__(self, best=0, sound=True):
        self.best = int(best or 0)
        self.sound = bool(sound)
        self.hue = 30.0                   # 起始色相 (UI 按主题写入)
        self.frame_rt = 0.0               # 上次 step 的墙钟 (按键时间戳回溯用)
        self.placed_rt = 0.0              # 上次放下/开局的墙钟 (防抖)
        self.events = []                  # 待 UI 消费: start/place/perfect/grow/miss
        self.reset()

    # ── 生命周期 ──
    def reset(self):
        """回到标题态: 示例塔静态展示 (基座 + 5 层错位, 每层都在下一层范围内)."""
        self.layers = [{"x": 0.0, "z": 0.0, "w": BOX0, "d": BOX0}]
        self.pieces = []                  # 掉落碎块
        self.sparks = []                  # 完美火花
        self.ring = None                  # 完美扩散环
        self.state = "title"              # title | play | over
        self.score = 0
        self.streak = 0
        self.axis = "x"
        self.pos = START
        self.v = V0
        self.cam = 0.0
        self.flash = 0.0
        self.t = 0.0
        self.over_t = 0.0
        self.grace = 0.0
        self.record = False
        self.events = []
        for ax, pos in (("x", 0.3), ("z", -0.35), ("x", 0.5), ("z", 0.0),
                        ("x", 0.9)):
            self.axis = ax
            self._place(pos, demo=True)
        self.streak = 0                            # 示例塔里的"完美"不算连击
        self.cam = float(len(self.layers) - 1)

    def enter(self):
        """进卡 (工具打开): 中途退出的残局不续 → 回标题态."""
        if self.state != "title":
            self.reset()

    def start(self):
        self.layers = [{"x": 0.0, "z": 0.0, "w": BOX0, "d": BOX0}]
        self.pieces, self.sparks, self.ring = [], [], None
        self.state = "play"
        self.score = 0
        self.streak = 0
        self.axis = "x"
        self.pos = START
        self.v = V0
        self.cam = 0.0
        self.flash = 0.0
        self.t = 0.0
        self.record = False
        self.grace = START_GRACE
        self.placed_rt = time.time()
        self.events.append("start")

    # ── 输入 ──
    def press(self, now_rt=0.0):
        """Enter/空格: 标题/结束 → 开局; 游戏中 → 放下方块. 事件经 take_events
        取. now_rt = evdev 按键时间戳 (CLOCK_REALTIME 秒, 0=未知): 按键发生在
        上一帧之后, 方块实际已多走 v×间隔 — 回溯到按下瞬间的位置再判."""
        ts = now_rt or time.time()
        if self.state != "play":
            if self.state == "over" and self.t - self.over_t < OVER_LOCK:
                return
            self.start()
            return
        if self.grace > 0.0 or ts <= self.placed_rt + DEBOUNCE:
            return
        pos = self.pos
        if now_rt and abs(now_rt - self.frame_rt) < 1.0:   # 时钟不对盘不回溯
            pos += self.v * max(-MAX_DT, min(MAX_DT, now_rt - self.frame_rt))
        self.placed_rt = ts
        self._place(pos)

    def take_events(self):
        ev, self.events = self.events, []
        return ev

    # ── 推进 ──
    def step(self, dt, now_rt=0.0):
        """每帧步进 (真实 dt, 秒): 滑块前进 / 错过判定 / 碎块掉落 / 相机跟随 /
        特效衰减. 标题与结束态只有碎块和特效在动."""
        dt = min(max(dt, 0.0), MAX_DT)
        self.t += dt
        self.frame_rt = now_rt
        if self.state == "play":
            self.grace = max(0.0, self.grace - dt)
            self.pos += self.v * dt
            top = self.layers[-1]
            if self.pos - top[self.axis] >= self.size():
                self._miss()              # 整个滑过塔顶
        keep = []
        for p in self.pieces:
            if p.get("rest"):                 # 已停在塔层/别的碎块上: 不动, 掉出视野才丢
                if p["y"] > self.cam - 14.0:
                    keep.append(p)
                continue
            y0 = p["y"]
            p["vy"] -= GRAV * dt
            p["y"] += p["vy"] * dt
            p["x"] += p["vx"] * dt
            p["z"] += p["vz"] * dt
            if self._land(p, y0) or p["y"] > self.cam - 14.0:
                keep.append(p)
        self.pieces = keep
        keep = []
        for sp in self.sparks:
            sp["t"] += dt
            sp["vy"] -= GRAV * 0.35 * dt
            sp["x"] += sp["vx"] * dt
            sp["y"] += sp["vy"] * dt
            sp["z"] += sp["vz"] * dt
            if sp["t"] < SPARK_T:
                keep.append(sp)
        self.sparks = keep
        tgt = len(self.layers) - 1
        self.cam += (tgt - self.cam) * min(1.0, dt * 6.0)
        if abs(tgt - self.cam) < 0.004:       # ≈0.06px: 落位, 静止后精灵不再换相位
            self.cam = tgt
        self.flash = max(0.0, self.flash - dt * 3.5)
        if self.ring is not None:
            self.ring["t"] += dt
            if self.ring["t"] >= RING_T:
                self.ring = None

    def size(self):
        """滑块沿移动轴的边长 (= 塔顶层沿该轴边长)."""
        return self.layers[-1]["w"] if self.axis == "x" else self.layers[-1]["d"]

    # ── 内部 ──
    def _place(self, pos, demo=False):
        top = self.layers[-1]
        ax = self.axis
        size = top["w"] if ax == "x" else top["d"]
        delta = pos - top[ax]
        overlap = size - abs(delta)
        y = len(self.layers)            # 新层序号 = 层底高度
        if overlap <= 1e-6:
            self._miss(pos)
            return
        new = dict(top)
        if abs(delta) <= min(PERFECT_TOL, size * 0.12):
            self.streak += 1
            ev = "perfect"
            if self.streak % GROW_EVERY == 0 and \
                    (new["w"] < BOX0 - 1e-6 or new["d"] < BOX0 - 1e-6):
                new["w"] = min(BOX0, new["w"] + GROW)
                new["d"] = min(BOX0, new["d"] + GROW)
                ev = "grow"
            if not demo:
                self.flash = 1.0
                self.ring = {"x": new["x"], "y": y + BOX_H, "z": new["z"],
                             "r": max(new["w"], new["d"]) / 2.0, "t": 0.0}
                self._sparks(new["x"], y + BOX_H, new["z"])
        else:
            self.streak = 0
            ev = "place"
            if ax == "x":
                new["x"] = (top["x"] + pos) / 2.0
                new["w"] = overlap
            else:
                new["z"] = (top["z"] + pos) / 2.0
                new["d"] = overlap
            # 露出部分 → 碎块 (方块外侧那一段, 直直下落; 下方有塔层托着就地停住,
            # 见 _land); 中心 = 留下段的中心 ± (重叠+露出)/2 = 留下段中心 ± 边长/2.
            # sg = 露出段在切落轴的哪一侧: 按晚了 +1 (塔前), 按早了 -1 (塔的背后,
            # 渲染要让塔盖住它)
            sg = 1.0 if delta > 0 else -1.0
            p = {"x": new["x"], "z": new["z"], "y": y + BOX_H / 2.0,
                 "w": new["w"], "d": new["d"], "i": y, "sg": sg, "rest": False,
                 "vx": 0.0, "vy": 0.0, "vz": 0.0}
            if ax == "x":
                p["x"] = new["x"] + sg * size / 2.0
                p["w"] = abs(delta)
            else:
                p["z"] = new["z"] + sg * size / 2.0
                p["d"] = abs(delta)
            if not demo:
                self.pieces.append(p)
                self.flash = 0.45
        self.layers.append(new)
        if not demo:
            self.events.append(ev)
            self.score = len(self.layers) - 1
            self.v = min(V_MAX, V0 + V_RAMP * self.score)
            self.axis = "z" if ax == "x" else "x"
            self.pos = START

    def _miss(self, pos=None):
        """没搭上: 滑块整块掉落, 结束."""
        top = self.layers[-1]
        ax = self.axis
        pos = self.pos if pos is None else pos
        sg = 1.0 if pos - top[ax] > 0 else -1.0
        p = {"x": pos if ax == "x" else top["x"],    # pos 是沿切落轴的坐标 (同 mover)
             "z": top["z"] if ax == "x" else pos,
             "y": len(self.layers) + BOX_H / 2.0,
             "w": top["w"], "d": top["d"], "i": len(self.layers), "sg": sg,
             "rest": False, "vx": 0.0, "vy": 0.0, "vz": 0.0}
        self.pieces.append(p)
        self.state = "over"
        self.over_t = self.t
        self.streak = 0
        self.record = self.score > self.best
        if self.record:
            self.best = self.score
        self.events.append("miss")

    def _land(self, p, y0):
        """碎块这一步 (底面 y0−半高 → 当前) 有没有落到下方塔层 / 已停碎块的顶面
        上, 且停得住. 原版下方塔层是 cannon 静态体、露出段是刚体: 搭上就受支撑,
        但重心 (盒中心) 得落在托着它的面之内 — 悬空太多重心在外面就绕棱翻下去.
        规则: 取这一步跨过的最高那个面, 两轴重叠都得 ≥ LAND_MIN (只擦个边 = 没搭
        着); 再看重心是否落在其中某个支撑面内 (留 COM_MARGIN) — 在 = 就地停住叠在
        上面; 不在 = 沿悬出方向滑离继续掉 (无旋转, 用滑离近似翻倒), 更下面更宽的层
        还接得住就停在那."""
        hb = BOX_H / 2.0
        b0, b1 = y0 - hb, p["y"] - hb            # 这一步前后的底面高度
        x0, x1 = p["x"] - p["w"] / 2.0, p["x"] + p["w"] / 2.0
        z0, z1 = p["z"] - p["d"] / 2.0, p["z"] + p["d"] / 2.0
        best, sups = None, []                    # 最高支撑面高度 + 该高度上托着它的面

        def hit(cx, cw, cz, cd, top):
            nonlocal best, sups
            if top > b0 + 1e-9 or top <= b1 + 1e-9:
                return                           # 这一步没跨过这个面
            sx0, sx1 = max(x0, cx - cw / 2.0), min(x1, cx + cw / 2.0)
            sz0, sz1 = max(z0, cz - cd / 2.0), min(z1, cz + cd / 2.0)
            if sx1 - sx0 < LAND_MIN or sz1 - sz0 < LAND_MIN:
                return                           # 只擦个边 = 没搭着
            if best is None or top > best + 1e-9:
                best, sups = top, []
            if top >= best - 1e-9:
                sups.append((cx - cw / 2.0, cx + cw / 2.0, cz - cd / 2.0, cz + cd / 2.0,
                             (sx1 - sx0) * (sz1 - sz0)))
        n = len(self.layers)
        for i in range(max(0, int(b1) - 2), min(n, int(b0) + 2)):
            L = self.layers[i]
            hit(L["x"], L["w"], L["z"], L["d"], i + 1.0)
        for q in self.pieces:
            if q is not p and q.get("rest"):
                hit(q["x"], q["w"], q["z"], q["d"], q["y"] + hb)
        if best is None:
            return False
        m = COM_MARGIN
        for sx0, sx1, sz0, sz1, _ in sups:
            if sx0 + m <= p["x"] <= sx1 - m and sz0 + m <= p["z"] <= sz1 - m:
                p["y"] = best + hb               # 重心在支撑面内: 站得住
                p["vx"] = p["vy"] = p["vz"] = 0.0
                p["rest"] = True
                return True
        sx0, sx1, sz0, sz1, _ = max(sups, key=lambda s: s[4])   # 重心悬出: 朝接触面最大的那块的外侧翻
        if p["x"] > sx1 - m:
            p["vx"] = TIP_V
        elif p["x"] < sx0 + m:
            p["vx"] = -TIP_V
        if p["z"] > sz1 - m:
            p["vz"] = TIP_V
        elif p["z"] < sz0 + m:
            p["vz"] = -TIP_V
        return False

    def falling(self):
        """还有碎块在掉 (已停在塔上的不算) — 帧率开关用."""
        return any(not p.get("rest") for p in self.pieces)

    def _sparks(self, x, y, z):
        for i in range(12):
            a = i / 12.0 * 2 * math.pi + random.uniform(-0.2, 0.2)
            sp = random.uniform(1.4, 2.6)
            self.sparks.append({"x": x, "y": y, "z": z,
                                "vx": math.cos(a) * sp,
                                "vy": random.uniform(1.8, 3.2),
                                "vz": math.sin(a) * sp, "t": 0.0})

    # ── 查询 (渲染用) ──
    def mover(self):
        """滑块盒 (x,y,z,w,d) 或 None (无滑块时)."""
        if self.state != "play":
            return None
        top = self.layers[-1]
        return (self.pos if self.axis == "x" else top["x"],
                len(self.layers) + BOX_H / 2.0,
                top["z"] if self.axis == "x" else self.pos,
                top["w"], top["d"])
