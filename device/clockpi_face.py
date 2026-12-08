#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""clockpi_face.py — ClockworkPi GameShell 的 AI 实体界面（MCP over streamable-http）

零 pip 依赖：MCP JSON-RPC 用标准库 http.server 实现，文字用 python3-pil + 文泉驿渲染到 /dev/fb0，
按键直接读 evdev。工具：show / notify / ask / wait_button / status。
运行：python3 clockpi_face.py   ->  http://<设备IP>:8765/mcp
"""
import fcntl
import glob
import json
import math
import os
import queue
import re
import select
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import wave
import http.cookiejar
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

from PIL import Image, ImageDraw, ImageFont

FB = "/dev/fb0"
HOST, PORT = "0.0.0.0", 8765
FBIOGET_VSCREENINFO = 0x4600
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]

# GameShell 内置键盘（HID）键码 -> 名称
KEYS = {
    103: "UP", 108: "DOWN", 105: "LEFT", 106: "RIGHT",
    28: "OK",     # Start/Enter
    57: "A",      # Space
    29: "B",      # LeftCtrl
    56: "X",      # LeftAlt
    42: "Y",      # LeftShift
    15: "L1",     # Tab
    14: "R1",     # BackSpace
    97: "SELECT", 102: "MENU", 1: "ESC",
}
layout_path = "/home/cpi/launcher/.buttonslayout"
try:
    snes_layout = open(layout_path).read().strip() == "snes"
except OSError:
    snes_layout = False
# 实机校准：用户按机壳 A，日志确认 EV_KEY=37 (K)。
# AI 界面遵循机壳标识，不随 launcher 的软件布局切换。
A_CODE, B_CODE = 37, 36
KEYS.update({A_CODE: "A", B_CODE: "B", 22: "X", 23: "Y",
             28: "START", 57: "SELECT", 1: "MENU", 35: "L1", 38: "R1"})
CONFIRM = (28, A_CODE)
CANCEL = (B_CODE, 1)
UP_KEYS, DOWN_KEYS = (103, 105), (108, 106)


def log(msg):
    sys.stderr.write("[clockpi-face] {0}\n".format(msg))
    sys.stderr.flush()


XENV = dict(os.environ, DISPLAY=":0", XAUTHORITY="/home/cpi/.Xauthority")
BL_DIR = "/sys/class/backlight"


def xset(*args):
    """关掉 X 省电熄屏；顺带唤醒已经被 blank 掉的面板。"""
    try:
        subprocess.Popen(["xset"] + list(args), env=XENV,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def wake():
    """面板可能被 X blank / launcher 关掉背光：有内容进来就强制点亮。

    实测故障：X screensaver 10 分钟 blank 后 backlight brightness 变 0，
    此时窗口内容还在（fb0 截图正常），但物理屏全黑。
    """
    xset("s", "reset")
    for d in glob.glob(BL_DIR + "/*"):
        try:
            p = os.path.join(d, "brightness")
            if os.path.exists(p):
                mx = int(open(os.path.join(d, "max_brightness")).read().strip()) or 1
                # 不只是 0 才补：开机后缺省可能停在 1/9，暗到看不清，展示时一律给满。
                if int(open(p).read().strip()) < mx:
                    with open(p, "w") as f:
                        f.write(str(mx))
        except Exception:
            pass
        try:
            p = os.path.join(d, "bl_power")
            if os.path.exists(p) and int(open(p).read().strip()) != 0:
                with open(p, "w") as f:
                    f.write("0")
        except Exception:
            pass


# 打断等待中的交互（网页端先答 → 插件调 hide；或显式 cancel）。
abort = threading.Event()


# ---------------- 屏幕 ----------------
class Screen(object):
    def __init__(self):
        self.lock = threading.Lock()
        self.img = None
        self.hold = False
        self._geom()
        t = threading.Thread(target=self._loop)
        t.daemon = True
        t.start()

    def _geom(self):
        f = open(FB, "rb")
        v = bytearray(160)
        fcntl.ioctl(f.fileno(), FBIOGET_VSCREENINFO, v, True)
        f.close()
        self.w, self.h = struct.unpack_from("II", v, 0)
        self.bpp = struct.unpack_from("I", v, 24)[0]

    def _font(self, size):
        for p in FONT_CANDIDATES:
            if os.path.exists(p):
                try:
                    return ImageFont.truetype(p, size)
                except Exception:
                    pass
        return ImageFont.load_default()

    def _loop(self):
        # 正式 X11 窗口显示；不向 fbdev 的离屏缓冲写入。
        # 桌面尚未就绪时等待，窗口关闭后仅在下次 draw 时再次打开。
        self.viewer = None
        self.pending_open = False
        self.grab_hold_until = 0.0
        while True:
            with self.lock:
                if self.pending_open and self.img is not None:
                    if self.viewer is None or self.viewer.poll() is not None:
                        self.viewer = subprocess.Popen([
                            "feh", "--fullscreen", "--borderless", "--hide-pointer",
                            # 0.25s 而不是 1s：feh 靠轮询重读 PNG，1 秒会让每次更新
                            # 明显滞后（提问/通知要等近 1 秒才出现在屏上）。
                            "--reload", "0.25", "--title", "Clockpi AI Interface",
                            "/home/cpi/clockpi-face/current.png"], env=XENV)
                    if self.viewer.poll() is None:
                        self.pending_open = False
                visible = self.viewer is not None and self.viewer.poll() is None
                hold = time.time() < self.grab_hold_until
            if globals().get("keys") is not None:
                # 关窗后继续独占一小段时间，吞掉 Menu(ESC) 的剩余事件，
                # 否则释放事件会漏到 launcher 并弹出快捷菜单。
                keys.grab(visible or hold)
            # AI 窗口在前台时每 2s 兜底检查一次背光：别让省电熄屏把内容藏起来。
            self._ticks = getattr(self, "_ticks", 0) + 1
            if visible and self._ticks % 10 == 0:
                wake()
            time.sleep(0.2)

    def _blit(self, img):
        # 原子替换图片，避免 viewer 在写文件中途读到半张图片。
        path = "/home/cpi/clockpi-face/current.png"
        img.save(path + ".new", format="PNG")
        os.replace(path + ".new", path)
        self.pending_open = True

    def hide(self):
        # 网页端先答时插件会立刻调 hide：此时 ask 线程还占着 interaction_lock，
        # 所以 hide 不取锁，而是打断等待中的任务再关窗，否则掌机会一直停在旧问题。
        abort.set()
        with task_lock:
            for rec in tasks.values():
                if rec["status"] == "pending":
                    rec["status"] = "cancelled"
        with self.lock:
            self.pending_open = False
            if self.viewer is not None and self.viewer.poll() is None:
                self.viewer.terminate()
                self.viewer.wait(timeout=3)
        self.grab_hold_until = time.time() + 2.0
        if globals().get("keys") is not None:
            keys.grab(True)
        log("hide: window closed, keyboard held 2.0s to swallow Menu events")

    def draw(self, text, title=None):
        img = Image.new("RGB", (self.w, self.h), (10, 12, 18))
        d = ImageDraw.Draw(img)
        f_title = self._font(max(12, self.h // 16))
        f_body = self._font(max(11, self.h // 20))
        lh = self.h // 20 + 4
        y = 4
        if title:
            th = self.h // 16 + 6
            d.rectangle([0, 0, self.w, th], fill=(20, 40, 70))
            d.text((4, 3), title, fill=(120, 200, 255), font=f_title)
            y = th + 4
        for para in str(text).split("\n"):
            line = ""
            for ch in para:
                if d.textsize(line + ch, font=f_body)[0] > self.w - 10:
                    d.text((5, y), line, fill=(235, 235, 235), font=f_body)
                    y += lh
                    line = ch
                    if y > self.h - lh:
                        break
                else:
                    line += ch
            if y > self.h - lh:
                break
            if line:
                d.text((5, y), line, fill=(235, 235, 235), font=f_body)
                y += lh
        with self.lock:
            self.img = img
            self.hold = True
        self._blit(img)
        # 面板可能已进入省电黑屏（X screensaver timeout / 背光 0），必须点亮。
        wake()
        return img


# ---------------- 按键 ----------------
class Keys(object):
    def __init__(self):
        self.fds = {}
        self.grabbed = False
        self.events = queue.Queue()
        self.guard = threading.Lock()
        for p in sorted(glob.glob("/dev/input/event*")):
            ev = os.path.basename(p)
            name = ""
            try:
                name = open("/sys/class/input/{0}/device/name".format(ev)).read().strip()
            except Exception:
                pass
            if "axp20x" in name:      # 电源键不参与，避免误触
                continue
            try:
                self.fds[os.open(p, os.O_RDONLY | os.O_NONBLOCK)] = name or p
            except OSError:
                pass
        log("key devices: {0}".format(list(self.fds.values())))
        self._drain()
        threading.Thread(target=self._pump, daemon=True).start()

    def grab(self, enabled):
        with self.guard:
            if enabled == self.grabbed:
                return
            for fd in self.fds:
                fcntl.ioctl(fd, 0x40044590, int(enabled))
            self.grabbed = enabled
            log("exclusive keyboard: {0}".format(enabled))

    def _pump(self):
        fmt = "llHHI"
        step = struct.calcsize(fmt)
        while True:
            ready, _, _ = select.select(list(self.fds), [], [], 0.25)
            for fd in ready:
                data = os.read(fd, 4096)
                for i in range(0, len(data) - step + 1, step):
                    _, _, typ, code, val = struct.unpack_from(fmt, data, i)
                    if typ != 1 or val != 1 or not self.grabbed:
                        continue
                    log("key code={0} name={1}".format(code, KEYS.get(code)))
                    self.events.put((time.monotonic(), code,
                                     KEYS.get(code, "KEY{0}".format(code))))
                    if code == 1:
                        # Menu 释放前台；hide() 会继续独占 2s，
                        # 吞掉 ESC 的 release/repeat，避免 launcher 弹出快捷菜单。
                        threading.Thread(target=screen.hide, daemon=True).start()

    def _drain(self):
        for fd in self.fds:
            try:
                while os.read(fd, 4096):
                    pass
            except OSError:
                pass

    def wait(self, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if abort.is_set():
                return None, "aborted"
            try:
                at, code, name = self.events.get(
                    timeout=max(0, min(0.25, end - time.monotonic())))
                if time.monotonic() - at < 2:
                    return code, name
            except queue.Empty:
                continue
        return None, "timeout"


# 提醒音：C5-E5-G5 上行 + C5 收尾，约 1.5s。
# 用户实机验收轨迹：三段音"更适合作为提醒的音效" → 加长到 2.4s → 反馈"再短一点"，
# 定稿为 0.24/0.24/0.36 + 停顿 0.12 + 0.55。改音型时记得换 ALERT_FILE 版本号，
# 否则设备上已缓存的 WAV 不会重建。
ALERT_FILE = "/home/cpi/clockpi-face/alert-v2.wav"
ALERT_RATE = 22050
ALERT_AMP = 0.55
ALERT_NOTES = ((523.25, 0.24),   # C5
               (659.25, 0.24),   # E5
               (783.99, 0.36),   # G5
               None,             # 停顿 0.12s
               (523.25, 0.55))   # C5 收尾
ALERT_PAUSE = 0.12


def build_alert(path, repeat=1):
    """生成提醒音 WAV：正弦音 + 8ms 淡入/50ms 淡出，避免爆音。"""
    rate = ALERT_RATE
    frames = []
    for _ in range(max(1, repeat)):
        for note in ALERT_NOTES:
            if note is None:
                frames.extend([0] * int(rate * ALERT_PAUSE))
                continue
            freq, seconds = note
            n = int(rate * seconds)
            fade_in = max(1, int(rate * 0.008))
            fade_out = max(1, int(rate * 0.05))
            for i in range(n):
                env = 1.0
                if i < fade_in:
                    env = float(i) / fade_in
                elif i > n - fade_out:
                    env = float(n - i) / fade_out
                frames.append(int(127 * ALERT_AMP * env
                                  * math.sin(2 * math.pi * freq * i / rate)))
        if repeat > 1:
            frames.extend([0] * int(rate * 0.30))
    with wave.open(path, "w") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("B", 128 + v) for v in frames))
    log("alert built: {0} ({1} samples, repeat={2})".format(path, len(frames), repeat))
    return path


def beep(repeat=1):
    """播放提醒音（默认约 2.5s）。WAV 生成一次后缓存，后续直接 aplay。"""
    try:
        path = ALERT_FILE if repeat == 1 else \
            "/tmp/clockpi_alert_x{0}.wav".format(repeat)
        if not os.path.exists(path):
            build_alert(path, repeat)
        subprocess.Popen(["aplay", "-q", path],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 用户选择：蓝牙耳机连着时喇叭和耳机一起响，摘下耳机也不会漏听。
        for mac in bt_a2dp_sinks():
            subprocess.Popen(["aplay", "-q", "-D",
                              "bluealsa:DEV={0},PROFILE=a2dp".format(mac), path],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env=dict(os.environ, LIBASOUND_THREAD_SAFE="0"))
    except Exception:
        pass


def bt_a2dp_sinks():
    """问 bluealsa 当前有哪些已连接的 A2DP 耳机，返回 MAC 列表；没有 bluealsa 时返回空。"""
    try:
        out = subprocess.run(
            ["dbus-send", "--system", "--print-reply", "--dest=org.bluealsa",
             "/org/bluealsa", "org.bluealsa.Manager1.GetPCMs"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2).stdout
    except Exception:
        return []
    found = re.findall(r"/dev_([0-9A-F_]{17})/a2dpsrc/sink",
                       out.decode("utf-8", "replace"))
    return sorted(set(m.replace("_", ":") for m in found))


def status():
    ip = ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    bat = temp = None
    for p in glob.glob("/sys/class/power_supply/*/capacity"):
        try:
            bat = int(open(p).read().strip())
            break
        except Exception:
            pass
    for p in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            temp = int(open(p).read().strip()) / 1000.0
            break
        except Exception:
            pass
    mem = {}
    for line in open("/proc/meminfo"):
        k, v = line.split(":")
        if k in ("MemTotal", "MemAvailable"):
            mem[k] = int(v.split()[0]) // 1024
    up = float(open("/proc/uptime").read().split()[0]) / 3600.0
    return {"ip": ip, "battery_pct": bat, "cpu_temp_c": temp,
            "mem_total_mb": mem.get("MemTotal"), "mem_avail_mb": mem.get("MemAvailable"),
            "uptime_h": round(up, 1)}


# Only main() initializes real hardware; tests can inject fake devices.
screen = None
keys = None
interaction_lock = threading.Lock()
tasks = {}
task_seq = [0]
task_lock = threading.Lock()
MAX_POLL_WAIT = 25          # 单次 answer 最长阻塞，必须小于 MCP 客户端超时


def ask_impl(question, options, timeout):
    while not keys.events.empty():
        try:
            keys.events.get_nowait()
        except queue.Empty:
            break
    options = [str(o) for o in (options or [])]
    if not options:
        screen.draw(question, "按任意键继续")
        return keys.wait(timeout)[1]
    idx = [0]

    def render():
        lines = [("▶ " if i == idx[0] else "  ") + o for i, o in enumerate(options)]
        screen.draw(question + "\n" + "\n".join(lines), "A=确认  B=取消")

    end = time.time() + timeout
    render()
    # 问题出现时也响一声：用户常在电脑前，靠声音才会注意到掌机上有待答项。
    beep()
    while time.time() < end:
        code, name = keys.wait(max(1, end - time.time()))
        if name == "aborted":
            return "cancel"
        if code is None:
            return "timeout"
        if code in CONFIRM:
            return options[idx[0]]
        if code in CANCEL:
            return "cancel"
        if code in UP_KEYS:
            idx[0] = (idx[0] - 1) % len(options)
            if not abort.is_set():
                render()
        elif code in DOWN_KEYS:
            idx[0] = (idx[0] + 1) % len(options)
            if not abort.is_set():
                render()
    return "timeout"


TOOLS = [
    {"name": "show", "description": "在 GameShell 屏幕上显示一段文字（支持换行，自动折行）。返回 'ok'。",
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string"}, "title": {"type": "string"}}, "required": ["text"]}},
    {"name": "notify", "description": "向 GameShell 屏幕推送一条通知（带时间戳），可选蜂鸣提醒。返回 'ok'。",
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string"}, "beep": {"type": "boolean"}}, "required": ["text"]}},
    {"name": "ask", "description": "在屏幕上显示问题与选项，立即返回 task_id（不阻塞）。用户用上下键选择、A 键确认。随后用 answer(task_id) 取结果：所选选项文本；'cancel' 表示按了 B；'timeout' 表示超时；'pending' 表示还在等。",
     "inputSchema": {"type": "object", "properties": {
         "question": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}},
         "timeout": {"type": "integer"}}, "required": ["question"]}},
    {"name": "wait_button", "description": "显示等待提示并立即返回 task_id（不阻塞）。用 answer(task_id) 取按键名（A/B/START/MENU/UP/...）或 'timeout'/'pending'。",
     "inputSchema": {"type": "object", "properties": {"timeout": {"type": "integer"}}, "required": []}},
    {"name": "answer", "description": "查询/等待 ask 或 wait_button 的结果。wait_seconds 最多 25 秒，超时未完成返回 'pending'，可重复调用；任务完成后同一 task_id 始终返回同一结果。",
     "inputSchema": {"type": "object", "properties": {
         "task_id": {"type": "string"}, "wait_seconds": {"type": "integer"}},
         "required": ["task_id"]}},
    {"name": "status", "description": "返回 GameShell 状态：IP、电量百分比、CPU 温度、内存、运行时长（JSON 字符串）。",
     "inputSchema": {"type": "object", "properties": {}, "required": []}},
    {"name": "hide", "description": "关闭 AI 窗口并释放按键，返回原桌面。下一次 show/notify/ask 会重新打开界面。",
     "inputSchema": {"type": "object", "properties": {}, "required": []}},
    {"name": "cancel", "description": "取消一个等待中的 ask/wait_button 任务，立即返回 'cancelled'。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}},
         "required": ["task_id"]}},
]


def start_task(kind, fn):
    if not interaction_lock.acquire(False):
        raise ValueError("busy: another display/keyboard task is active")
    abort.clear()
    with task_lock:
        task_seq[0] += 1
        tid = "{0}-{1}".format(kind, task_seq[0])
        tasks[tid] = {"kind": kind, "status": "pending", "result": None,
                      "done": threading.Event()}
        rec = tasks[tid]

    def run():
        try:
            result = fn()
        except Exception as ex:
            result = "error: {0}".format(ex)
        with task_lock:
            if rec["status"] != "cancelled":
                rec["status"] = "done"
                rec["result"] = result
        rec["done"].set()
        interaction_lock.release()

    threading.Thread(target=run, daemon=True).start()
    return "task_id={0} status=pending（已显示在掌机，用 answer 取结果）".format(tid)


def read_task(tid, wait_seconds):
    with task_lock:
        rec = tasks.get(tid)
    if rec is None:
        raise ValueError("unknown task_id: {0}".format(tid))
    rec["done"].wait(wait_seconds)
    with task_lock:
        if rec["status"] == "pending":
            return "pending"
        if rec["status"] == "cancelled":
            return "cancelled"
        return rec["result"]


def tool_call(name, args):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    if name == "status":
        out = status()
        out["interaction_busy"] = interaction_lock.locked()
        out["keyboard_exclusive"] = keys.grabbed
        with task_lock:
            out["pending_tasks"] = [k for k, v in tasks.items() if v["status"] == "pending"]
        return json.dumps(out, ensure_ascii=False)
    if name == "answer":
        tid = args.get("task_id")
        if not isinstance(tid, str) or not tid:
            raise ValueError("task_id is required")
        wait = args.get("wait_seconds", 15)
        if type(wait) is not int or not 0 <= wait <= MAX_POLL_WAIT:
            raise ValueError("wait_seconds must be an integer between 0 and {0}".format(MAX_POLL_WAIT))
        return read_task(tid, wait)
    if name == "cancel":
        tid = args.get("task_id")
        with task_lock:
            rec = tasks.get(tid) if isinstance(tid, str) else None
            if rec is None:
                raise ValueError("unknown task_id: {0}".format(tid))
            rec["status"] = "cancelled"
        abort.set()
        return "cancelled"
    if name == "ask":
        question, options, timeout = validated_ask_args(args)
        return start_task("ask", lambda: ask_impl(question, options, timeout))
    if name == "wait_button":
        timeout = validated_timeout(args)
        return start_task("button", lambda: wait_button_impl(timeout))
    if name == "hide":
        # 不取 interaction_lock：hide 的意义就是打断正在等待的交互（网页先答的场景）。
        screen.hide()
        return "ok"
    if not interaction_lock.acquire(False):
        raise ValueError("busy: another display/keyboard request is active")
    try:
        return interactive_call(name, args)
    finally:
        interaction_lock.release()


def validated_timeout(args):
    timeout = args.get("timeout", 60)
    if type(timeout) is not int or not 1 <= timeout <= 300:
        raise ValueError("timeout must be an integer between 1 and 300")
    return timeout


def validated_ask_args(args):
    question = args.get("question")
    if not isinstance(question, str) or not question or len(question) > 4000:
        raise ValueError("question must be a nonempty string, max 4000 characters")
    options = args.get("options", [])
    if not isinstance(options, list) or len(options) > 6 or any(
            not isinstance(o, str) or not o or len(o) > 80 for o in options):
        raise ValueError("options must contain at most 6 nonempty strings, max 80 characters each")
    return question, options, validated_timeout(args)


def wait_button_impl(timeout):
    while not keys.events.empty():
        try:
            keys.events.get_nowait()
        except queue.Empty:
            break
    screen.draw("请按任意键…\nMenu 返回桌面", "等待按键")
    code, name = keys.wait(timeout)
    return "cancel" if name == "aborted" else name


def interactive_call(name, args):
    for field in ("text", "title"):
        if field in args and (not isinstance(args[field], str) or len(args[field]) > 4000):
            raise ValueError(field + " must be a string, max 4000 characters")
    if name in ("show", "notify") and "text" not in args:
        raise ValueError("text is required")
    if name == "show":
        screen.draw(args.get("text", ""), args.get("title") or None)
        return "ok"
    if name == "notify":
        text = time.strftime("%H:%M ") + str(args.get("text", ""))
        screen.draw(text, "通知")
        if args.get("beep", True):
            beep()
        return "ok"
    raise ValueError("unknown tool: {0}".format(name))


class Handler(BaseHTTPRequestHandler):
    server_version = "clockpi-face/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        log((fmt % a).strip())

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _empty(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        if self.path.split("?")[0] != "/mcp":
            self._empty(404)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= 65536:
                raise ValueError()
        except ValueError:
            self.close_connection = True
            self._empty(413)
            return
        raw = self.rfile.read(n) if n else b""
        try:
            req = json.loads(raw.decode("utf-8"))
        except Exception:
            self._json(400, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "parse error"}})
            return
        if isinstance(req, list):
            out = [r for r in (self._handle(x) for x in req) if r is not None]
            self._json(200, out if out else {})
            return
        resp = self._handle(req)
        if resp is None:
            self._empty(202)
        else:
            self._json(200, resp)

    def do_GET(self):
        self._empty(405)

    def do_DELETE(self):
        self._empty(200)

    def _handle(self, req):
        if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32600, "message": "invalid request"}}
        method = req.get("method")
        rid = req.get("id")
        if method == "initialize":
            pv = (req.get("params") or {}).get("protocolVersion") or "2025-03-26"
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": pv,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "clockpi-face", "version": "1.0.0"},
                "instructions": "GameShell 实体界面：ask 做审批/选择，notify 推送通知，show 显示任意文字，wait_button 等按键，status 查状态。"}}
        if rid is None:
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": rid, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
        if method == "tools/call":
            p = req.get("params") or {}
            try:
                out = tool_call(p.get("name"), p.get("arguments") or {})
                return {"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": str(out)}], "isError": False}}
            except Exception as ex:
                return {"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": "error: {0}".format(ex)}],
                    "isError": True}}
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": "method not found"}}


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------- 远程提问：掌机主动连 DSH 网站 ----------------
# DSH 插件 gameshell-terminal 把每个提问 / 审批挂到 /api/gameshell/poll，
# 这里长轮询取题、复用上面的 ask 界面作答，再 POST 到 /api/gameshell/answer。
# 方向是掌机 → 网站，所以只要掌机能上网，在不在家都能收到。
DSH_URL = os.environ.get("DSH_URL", "").rstrip("/")   # 例如 https://dsh.example.com；不设则不启用远程提问
DSH_COOKIE_FILE = "/home/cpi/.dsh-lite-session"   # 与 dsh-lite 共用配对得到的登录 cookie
REMOTE_ROUNDS = 6            # 每轮 300 秒没人答就重弹（带提示音），最多 6 轮
REMOTE_POLL_TIMEOUT = 40     # 服务端最长挂 25 秒


class RemoteAuthError(Exception):
    pass


class Remote(object):
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.primed = False
        self.lock = threading.Lock()
        self.current = None      # 正在掌机上显示的题：{id, tid, prompt, rounds, cancelled}

    def prime(self):
        """像浏览器一样先 GET /，让站点补签 dsh-auth cookie。"""
        try:
            raw = open(DSH_COOKIE_FILE).read().strip()
        except OSError:
            raise RemoteAuthError("未配对：缺 " + DSH_COOKIE_FILE)
        if raw.startswith("dsh_session="):
            raw = raw[len("dsh_session="):]
        host = DSH_URL.split("://", 1)[1].split("/", 1)[0]
        self.jar.clear()
        self.jar.set_cookie(http.cookiejar.Cookie(
            0, "dsh_session", raw, None, False, host, False, False, "/", True,
            DSH_URL.startswith("https"), None, False, None, None, {}))
        try:
            self.opener.open(DSH_URL + "/", timeout=20).close()
        except urllib.error.HTTPError as ex:
            if ex.code in (401, 403):
                raise RemoteAuthError("cookie 失效，需要重新配对")
            raise
        self.primed = True

    def call(self, path, data=None, timeout=20):
        if not self.primed:
            self.prime()
        for attempt in (0, 1):
            req = urllib.request.Request(DSH_URL + path, data)
            if data is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with self.opener.open(req, timeout=timeout) as f:
                    return json.loads(f.read().decode("utf-8"))
            except urllib.error.HTTPError as ex:
                if ex.code not in (401, 403):
                    raise
                if attempt:
                    raise RemoteAuthError("cookie 失效，需要重新配对")
                self.prime()

    def loop(self):
        version = 0
        while True:
            try:
                snap = self.call("/api/gameshell/poll?since={0}".format(version),
                                 timeout=REMOTE_POLL_TIMEOUT)
            except RemoteAuthError as ex:
                log("remote: {0}".format(ex))
                self.primed = False
                time.sleep(60)
                continue
            except Exception as ex:
                log("remote poll failed: {0}".format(ex))
                time.sleep(5)
                continue
            version = snap.get("version", 0)
            self.sync(snap.get("prompts") or [])

    def sync(self, prompts):
        """对齐服务端的待答列表：被撤回的题收起，空闲时显示最早的一题。"""
        ids = [p.get("id") for p in prompts]
        with self.lock:
            cur = self.current
            if cur is not None and cur["id"] not in ids:
                cur["cancelled"] = True          # 网页已答或请求撤回
                try:
                    tool_call("cancel", {"task_id": cur["tid"]})
                except Exception:
                    pass
                screen.hide()
                self.current = None
            if self.current is None and prompts:
                self.start(prompts[0])

    def ask(self, prompt):
        started = tool_call("ask", {"question": prompt["question"],
                                    "options": prompt["options"], "timeout": 300})
        return started.split()[0].split("=", 1)[1]

    def start(self, prompt):
        try:
            tid = self.ask(prompt)
        except ValueError as ex:                 # MCP 那边正占着屏幕：下一次轮询再试
            log("remote: cannot show prompt: {0}".format(ex))
            return
        cur = {"id": prompt["id"], "tid": tid, "prompt": prompt, "rounds": 1, "cancelled": False}
        self.current = cur
        threading.Thread(target=self.watch, args=(cur,), daemon=True).start()

    def watch(self, cur):
        while True:
            result = read_task(cur["tid"], MAX_POLL_WAIT)
            if result == "pending":
                continue
            if cur["cancelled"] or result == "cancelled":
                return
            if result != "timeout" or cur["rounds"] >= REMOTE_ROUNDS:
                break
            with self.lock:                      # 没人答：重弹一次（会再响铃）
                if cur["cancelled"]:
                    return
                try:
                    cur["tid"] = self.ask(cur["prompt"])
                except ValueError:
                    break
                cur["rounds"] += 1
        choice = result if result in cur["prompt"]["options"] else None   # B / 超时 → 交给网页
        screen.hide()
        with self.lock:
            if self.current is cur:
                self.current = None
        body = json.dumps({"id": cur["id"], "choice": choice}).encode("utf-8")
        try:
            self.call("/api/gameshell/answer", body)
        except Exception as ex:
            log("remote answer failed: {0}".format(ex))
        log("remote prompt {0} -> {1}".format(cur["id"][:8], choice))


def main():
    global screen, keys
    # 掌机是常亮终端：关掉 X 的 10 分钟省电熄屏，否则消息来了屏幕仍是黑的。
    xset("s", "off", "-dpms")
    screen = Screen()
    keys = Keys()
    screen.draw("ClockworkPi 就绪\n等待 AI 连接…\n\nMCP: {0}:{1}/mcp".format(
        status().get("ip", "192.168.1.210"), PORT), "AI 实体界面")
    log("serving on {0}:{1}/mcp  screen {2}x{3}@{4}bpp".format(
        HOST, PORT, screen.w, screen.h, screen.bpp))
    if DSH_URL:
        threading.Thread(target=Remote().loop, daemon=True).start()
    else:
        log("DSH_URL not set, remote questions disabled")
    Server((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
