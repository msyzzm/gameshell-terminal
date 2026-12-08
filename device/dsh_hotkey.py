#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""dsh_hotkey.py —— 后台常驻：DSH 来提问响铃，任何时候按 R2 叫出待答 / 会话页。

- 长轮询 gameshell-terminal 插件的 /api/gameshell/poll，出现新的待答就播提醒音。
  只提醒、从不替用户作答（不会 POST null 把题推给网页）。
- 在 X 根窗口上被动抢 R2（灯键，键码 o）：游戏和桌面都收不到这个键。
  按下时暂停当前前台程序（SIGSTOP），开 dsh_sessions.py --overlay；
  它退出后恢复（SIGCONT）、把焦点还给原窗口，窗口被缩了就恢复 320×240。
- 上次异常退出时留下的暂停进程，启动时先恢复。X 断开即退出，由 systemd 重启。

python2（Xlib 只装在 python2 下）。由 dsh-hotkey.service 托管。
"""
from __future__ import print_function

import os
import signal
import subprocess
import sys
import threading
import time

from Xlib import X, XK, display

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import dsh_sessions as ds  # noqa: E402

HOTKEY = 'o'                     # R2 灯键；RetroArch 里原本是 R2，已让出
ALERT = os.path.join(HERE, 'alert.wav')   # 1.5 秒三音阶 C5-E5-G5 + C5
PAUSED_FILE = '/tmp/dsh-hotkey.paused'
POLL_TIMEOUT = 40                # 服务端最长挂 25 秒
APP_W, APP_H = 320, 240
DEVNULL = open(os.devnull, 'w')


def log(msg):
    print(time.strftime('%H:%M:%S'), msg)
    sys.stdout.flush()


def beep():
    try:
        subprocess.Popen(['aplay', '-q', ALERT], stdout=DEVNULL, stderr=DEVNULL)
    except OSError as e:
        log('beep failed: %s' % e)


def poll_loop():
    """新待答出现就响一次；答掉 / 撤回的不管。"""
    version, seen = 0, set()
    while True:
        try:
            snap = ds.gs_call('/api/gameshell/poll?since=%d' % version, timeout=POLL_TIMEOUT)
        except ds.AuthError as e:
            log('poll auth: %s' % e.args[0].encode('utf-8'))
            ds._primed[0] = False
            time.sleep(60)
            continue
        except Exception as e:
            log('poll failed: %s' % e)
            time.sleep(5)
            continue
        version = snap.get('version', 0)
        ids = set(p.get('id') for p in snap.get('prompts') or [])
        if ids - seen:
            log('new prompt x%d' % len(ids - seen))
            beep()
        seen = ids


def xdo(*args):
    try:
        return subprocess.check_output(('xdotool',) + args, stderr=DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return ''


def cmdline(pid):
    try:
        return open('/proc/%d/cmdline' % pid).read().replace('\0', ' ')
    except IOError:
        return ''


def resume(pid):
    try:
        os.kill(pid, signal.SIGCONT)
    except OSError:
        pass
    try:
        os.remove(PAUSED_FILE)
    except OSError:
        pass


def resume_leftover():
    try:
        pid = int(open(PAUSED_FILE).read().strip())
    except (IOError, ValueError):
        return
    log('resume leftover pid %d' % pid)
    resume(pid)


def restore_window(wid):
    xdo('windowactivate', wid)
    geo = [ln for ln in xdo('getwindowgeometry', wid).splitlines() if 'Geometry:' in ln]
    if geo and geo[0].split()[-1] != '%dx%d' % (APP_W, APP_H):
        xdo('windowsize', wid, str(APP_W), str(APP_H))


def overlay():
    wid = xdo('getactivewindow')
    pid = int(xdo('getwindowpid', wid) or 0) if wid else 0
    if pid and 'dsh_sessions.py' in cmdline(pid):
        return                                   # 会话页已经在前台
    paused = False
    try:
        if pid and pid != os.getpid():
            open(PAUSED_FILE, 'w').write(str(pid))
            os.kill(pid, signal.SIGSTOP)
            paused = True
        log('overlay over pid %d' % pid)
        subprocess.call(['python', os.path.join(HERE, 'dsh_sessions.py'), '--overlay'], cwd=HERE)
    finally:
        if paused:
            resume(pid)
        if wid:
            restore_window(wid)
        log('back to pid %d' % pid)


def main():
    resume_leftover()
    d = display.Display()                        # X 没起来就直接失败，交给 systemd 重启
    # 掌机是常亮终端（原先 clockpi-face 做这件事）：关掉 X 的 10 分钟熄屏，否则来消息时屏幕是黑的
    subprocess.call(['xset', 's', 'off', '-dpms'], stdout=DEVNULL, stderr=DEVNULL)
    root = d.screen().root
    kc = d.keysym_to_keycode(XK.string_to_keysym(HOTKEY))
    root.grab_key(kc, X.AnyModifier, True, X.GrabModeAsync, X.GrabModeAsync)
    d.sync()
    t = threading.Thread(target=poll_loop)
    t.daemon = True
    t.start()
    log('ready: hotkey keycode %d, %s' % (kc, ds.BASE_URL))
    while True:
        e = d.next_event()                       # X 断开会抛异常，进程退出
        if e.type == X.KeyPress and e.detail == kc:
            overlay()
            while d.pending_events():            # 叫出期间多按的 R2 丢掉
                d.next_event()


if __name__ == '__main__':
    main()
