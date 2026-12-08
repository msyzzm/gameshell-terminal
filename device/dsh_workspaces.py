#!/opt/python3.11/bin/python3.11
"""dsh_workspaces.py —— 列出 DSH 工作区（网页侧栏里的那些），供 dsh_sessions.py 新建会话用。

工作区列表只有流式接口 workspace/follow，走网关的 WebSocket 复用通道 /api/remote.mux；
python2 没有 websocket 库，所以单独用 python3.11 跑，取第一帧 baseline 后就断开。
输出一行 JSON：{"items":[{"workspaceId","path","title"}...]} 或 {"error": "..."}。
"""
import http.cookiejar
import json
import os
import ssl
import sys
import urllib.request
import uuid

import certifi
import websocket

BASE_URL = os.environ.get('DSH_URL', 'https://dsh.example.com')
COOKIE_FILE = os.path.expanduser('~/.dsh-lite-session')
COOKIE_NAME = 'dsh_session'
TIMEOUT = 10


def load_cookie():
    v = open(COOKIE_FILE).read().strip()
    if v.startswith(COOKIE_NAME + '='):
        v = v[len(COOKIE_NAME) + 1:]
    return v


def auth_cookies():
    """像 dsh_sessions.py 一样先 GET / 和一次 /api，让 dsh-remote 补签 dsh-auth cookie。"""
    host = BASE_URL.split('://', 1)[1].split('/', 1)[0]
    jar = http.cookiejar.CookieJar()
    jar.set_cookie(http.cookiejar.Cookie(
        0, COOKIE_NAME, load_cookie(), None, False, host, False, False,
        '/', True, BASE_URL.startswith('https'), None, False, None, None, {}))
    ctx = ssl.create_default_context(cafile=certifi.where())
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar),
                                         urllib.request.HTTPSHandler(context=ctx))
    opener.open(BASE_URL + '/', timeout=TIMEOUT).close()
    body = json.dumps({'type': 'client-request', 'rpcId': str(uuid.uuid4()),
                       'method': 'session/list', 'payload': {'args': {'_request': {}}}}).encode()
    req = urllib.request.Request(BASE_URL + '/api/session/list', body,
                                 {'Content-Type': 'application/json'})
    opener.open(req, timeout=TIMEOUT).close()
    return '; '.join('%s=%s' % (c.name, c.value) for c in jar), ctx


def follow_baseline():
    cookie, ctx = auth_cookies()
    url = BASE_URL.replace('https://', 'wss://').replace('http://', 'ws://') + '/api/remote.mux'
    ws = websocket.create_connection(url, timeout=TIMEOUT, header=['Cookie: ' + cookie],
                                     origin=BASE_URL, sslopt={'ca_certs': certifi.where()})
    try:
        sid = str(uuid.uuid4())
        ws.send(json.dumps({'type': 'open', 'streamId': sid,
                            'endpoint': 'workspace/follow', 'payload': {'args': {}}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get('streamId') != sid:
                continue
            if msg.get('type') == 'error':
                raise RuntimeError(json.dumps(msg.get('error'))[:200])
            if msg.get('type') == 'end':
                raise RuntimeError('stream ended without baseline')
            frame = msg.get('value') or {}
            if frame.get('type') in ('baseline', 'replace'):
                return frame.get('value') or {}
    finally:
        try:
            ws.close()
        except Exception:
            pass


def main():
    try:
        base = follow_baseline()
        items = [{'workspaceId': w.get('workspaceId'), 'path': w.get('path') or '',
                  'title': w.get('title') or ''} for w in base.get('items') or []]
        print(json.dumps({'items': items}, ensure_ascii=False))
    except Exception as e:
        print(json.dumps({'error': '%s: %s' % (type(e).__name__, str(e)[:200])}, ensure_ascii=False))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
