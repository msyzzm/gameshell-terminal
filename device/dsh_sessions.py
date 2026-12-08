#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""dsh_sessions.py —— 掌机上的迷你 DSH：浏览所有会话（pygame，跟 launcher 同一套）

数据直接走 DSH 官方 RPC（经域名，在家在外同一条路；需要内核带 IPv6）：
    POST https://dsh.example.com/api/session/list
    POST https://dsh.example.com/api/session/events
    POST https://dsh.example.com/api/session/prompt   （语音发消息）
    POST https://dsh.example.com/api/session/create   （新建会话）
鉴权：dsh-remote 的 dsh_session cookie，存在 ~/.dsh-lite-session（0600），
由 PC 上的 gameshell/pair_dsh_session.ps1 写入。过期（401/403）时屏幕提示重新配对。

按键（读 launcher 的 .buttonslayout，本机 snes：A=K_k B=K_j Y=K_u；xbox：A=K_j B=K_k Y=K_i）：
    上/下 移动     左/右 翻页      A 打开会话      B 返回 / 退出
    Start 刷新（列表页刷新列表，会话页刷新消息）；从会话页按 B 返回也会自动刷新列表
    打开会话默认停在最新消息；会话页 A 跳到最早、Select 跳到最新（列表页 Select 同 Start）
    会话只先拉最近一段；顶部提示「按 L1 加载更早消息」，按 L1 或在顶部再按上加载更早一段
    列表里按 Y 新建会话：选工作区（网页侧栏同一份，dsh_workspaces.py 读取），A 建好后直接进入；
    会话里按住 Y 说话，松开后识别（asr_doubao.py），A 发送 / Y 重录 / B 取消；
    发送后每 3 秒刷新，直到 AI 回复完。录音和降噪复用 /home/cpi/recorder/recorder.py。
    消息里的图片（含 AI 看过的工具截图）显示成「▣ 图片 N」一行；会话里按 X 全屏看图
    （从当前屏的第一张开始），左右切换，B/X 返回。图片经 session/attachment 取回。

待答：AI 的提问 / 审批（gameshell-terminal 插件 /api/gameshell/poll、/answer）。启动时和列表页
    按 Start 时若有待答，先进待答页：上下选、A 确定、左右翻长问题、B 关闭（题还留着，网页也能答）。
    提问（非审批、非多选）可按住 Y 说出回答，A 交上去作为「其他」文字；审批只有允许 / 拒绝。
    --overlay：由 dsh_hotkey.py 在游戏里按 R2 叫出，无边框窗口；答完或 B 即退出回游戏。

命令行自检（不开界面）：python dsh_sessions.py --check
"""
from __future__ import print_function

import json
import os
import subprocess
import sys
import time
import uuid

try:
    from urllib2 import Request, HTTPError, build_opener, HTTPCookieProcessor
    import cookielib
except ImportError:
    from urllib.request import Request, build_opener, HTTPCookieProcessor
    from urllib.error import HTTPError
    import http.cookiejar as cookielib

BASE_URL = os.environ.get('DSH_URL', 'https://dsh.example.com')
COOKIE_FILE = os.path.expanduser('~/.dsh-lite-session')
COOKIE_NAME = 'dsh_session'
FONT = '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc'
BL_DIR = '/sys/class/backlight/backlight'

W, H = 320, 240
ROW_H = 34          # 每行会话占两行文字
VISIBLE = 5         # 一屏显示几行会话
DETAIL_ROWS = 9     # 会话详情一屏几行
PAGE_MSGS = 120     # 每次向 DSH 要多少条消息（含只调工具的 AI 消息，过滤后约 30 条可显示）
EARLIER_TRIES = 3   # 往前翻一页若全是工具步骤（过滤后为空），最多再往前补几页
TIMEOUT = 8

RECORDER_DIR = '/home/cpi/recorder'
PY3 = '/opt/python3.11/bin/python3.11'
ASR_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'asr_doubao.py')
WS_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'dsh_workspaces.py')
WS_TIMEOUT = 20
VOICE_WAV = '/tmp/dsh-voice.wav'
ASR_TIMEOUT = 60
MIN_VOICE_SECS = 0.6       # 太短的按键当误触
POLL_SECS = 3              # 发送后刷新间隔
WAIT_MAX_SECS = 600        # 最多等 AI 10 分钟
PICK_ROWS = 6              # 新建会话时工作区列表一屏几行
NEW_TITLE = u'新会话'


def wake_screen():
    try:
        mx = int(open(os.path.join(BL_DIR, 'max_brightness')).read().strip())
        cur = int(open(os.path.join(BL_DIR, 'brightness')).read().strip())
        if cur < mx:
            open(os.path.join(BL_DIR, 'brightness'), 'w').write(str(mx))
    except Exception:
        pass


def layout_keys():
    mode = 'xbox'
    for p in ('/home/cpi/launcher/sys.py/.buttonslayout',
              '/home/cpi/launcher/.buttonslayout'):
        try:
            v = open(p).read().strip()
            if v in ('xbox', 'snes'):
                mode = v
                break
        except Exception:
            pass
    if mode == 'snes':
        return pygame.K_k, pygame.K_j, pygame.K_u, pygame.K_i, mode
    return pygame.K_j, pygame.K_k, pygame.K_i, pygame.K_u, mode


class AuthError(Exception):
    pass


def load_cookie():
    try:
        v = open(COOKIE_FILE).read().strip()
    except IOError:
        raise AuthError(u'未配对：缺 ~/.dsh-lite-session')
    if v.startswith(COOKIE_NAME + '='):
        v = v[len(COOKIE_NAME) + 1:]
    if not v:
        raise AuthError(u'未配对：cookie 为空')
    return v


# 像浏览器一样用 cookie 罐：dsh_session 之外，DSH 内核还要 dsh-auth-<hash> cookie。
# GET / 时 dsh-remote 给原域名补签一个，首次 /api 时再补签 loopback 那个，之后都存在罐里。
_jar = cookielib.CookieJar()
_opener = build_opener(HTTPCookieProcessor(_jar))
_primed = [False]


def _prime():
    host = BASE_URL.split('://', 1)[1].split('/', 1)[0]
    _jar.clear()
    _jar.set_cookie(cookielib.Cookie(
        0, COOKIE_NAME, load_cookie(), None, False, host, False, False,
        '/', True, BASE_URL.startswith('https'), None, False, None, None, {}))
    try:
        _opener.open(BASE_URL + '/', timeout=TIMEOUT).close()
    except HTTPError as e:
        if e.code in (401, 403):
            raise AuthError(u'cookie 失效，请在 PC 重新配对')
        raise
    _primed[0] = True


def _post(endpoint, body):
    req = Request(BASE_URL + '/api/' + endpoint, body)
    req.add_header('Content-Type', 'application/json')
    f = _opener.open(req, timeout=TIMEOUT)
    raw = f.read()
    f.close()
    return raw


def rpc(endpoint, payload):
    rpc_id = str(uuid.uuid4())
    body = json.dumps({'type': 'client-request', 'rpcId': rpc_id,
                       'method': endpoint, 'payload': {'args': payload}}).encode('utf-8')
    if not _primed[0]:
        _prime()
    try:
        raw = _post(endpoint, body)
    except HTTPError as e:
        if e.code not in (401, 403):
            raise
        _prime()                      # dsh-auth 过期或被清：重握一次
        try:
            raw = _post(endpoint, body)
        except HTTPError as e2:
            if e2.code in (401, 403):
                raise AuthError(u'cookie 失效，请在 PC 重新配对')
            raise
    data = json.loads(raw.decode('utf-8'))
    result = data.get('result') or {}
    if not result.get('ok'):
        err = result.get('error') or {}
        raise RuntimeError('%s: %s %s' % (endpoint, err.get('code'), err.get('message')))
    return result.get('value') or {}


def title_of(s):
    v = (s.get('projections') or {}).get('values') or {}
    t = v.get('title', v.get('sessionTitle'))
    if isinstance(t, dict):
        t = t.get('title')
    return t if isinstance(t, basestring if sys.version_info[0] == 2 else str) else ''


def ws_of(cwd):
    parts = [p for p in (cwd or '').replace('\\', '/').split('/') if p]
    return parts[-1] if parts else ''


def list_sessions():
    value = rpc('session/list', {'_request': {}})
    items = []
    for s in value.get('items') or []:
        if s.get('blank') or s.get('origin') == 'subagent':
            continue
        items.append({'id': s.get('sessionId'), 'ws': ws_of(s.get('cwd')),
                      'title': title_of(s) or '(untitled)',
                      'running': bool(s.get('running')),
                      'updatedAt': s.get('updatedAt') or 0})
    items.sort(key=lambda x: x['updatedAt'], reverse=True)
    return items


def text_of(data):
    data = data or {}
    msg = data.get('message')
    c = (msg if isinstance(msg, dict) else data).get('content')
    if isinstance(c, list):
        return '\n'.join(p.get('text') or '' for p in c
                         if isinstance(p, dict) and p.get('type') == 'text')
    return c if isinstance(c, (type(u''), str)) else ''


COMPACT_NOTE = u'—— 早前对话已压缩 ——'
IMG_MARK = u'▣ '
IMG_KEYS = ('attachmentId', 'mediaType', 'bytes', 'width', 'height', 'name', 'originalDimensions')


def images_of(data):
    """消息里的图片引用（DSH ImageAttachmentRef），只留接口认的字段。"""
    data = data or {}
    msg = data.get('message')
    c = (msg if isinstance(msg, dict) else data).get('content')
    refs = []
    for p in c if isinstance(c, list) else []:
        a = p.get('attachment') if isinstance(p, dict) and p.get('type') == 'image' else None
        if isinstance(a, dict) and a.get('attachmentId'):
            refs.append(dict((k, a[k]) for k in IMG_KEYS if k in a))
    return refs


def read_image(sid, ref):
    """取一张图片的原始字节（session/attachment 返回 base64）。"""
    import base64
    value = rpc('session/attachment', {'request': {'sessionId': sid, 'attachment': ref}})
    return base64.b64decode(value.get('data') or '')


def session_messages(sid, limit=PAGE_MSGS, before=None):
    """从日志末尾（或 before 这个序号之前）往回取一段。
    返回 (消息列表, 这段最早事件的 seq, 更早是否还有)。"""
    req = {'address': {'kind': 'session', 'sessionId': sid}, 'maxMessages': limit}
    if before is not None:
        req['beforeSeq'] = before
    value = rpc('session/events', {'request': req})
    records = value.get('records') or []
    seqs = [((r or {}).get('event') or {}).get('seq') for r in records]
    seqs = [q for q in seqs if isinstance(q, int)]
    first_seq = min(seqs) if seqs else before
    msgs = []
    for rec in records:
        ev = (rec or {}).get('event') or {}
        kind = ev.get('type')
        if kind not in ('user/message', 'assistant/message', 'tool/result'):
            continue
        data = ev.get('data') or {}
        if (data.get('source') or {}).get('kind') == 'compact-checkpoint':
            msgs.append({'role': 'note', 'text': COMPACT_NOTE})   # DSH 压缩上下文时插入的摘要
            continue
        imgs = images_of(data)
        if kind == 'tool/result':          # 工具结果只要图片（比如 AI 看过的截图）
            if imgs:
                msgs.append({'role': 'ai', 'text': u'', 'images': imgs})
            continue
        text = text_of(data)
        if not text.strip() or text.lstrip().startswith(u'<'):
            text = u''
        if text or imgs:
            msgs.append({'role': 'you' if kind == 'user/message' else 'ai', 'text': text, 'images': imgs})
    return msgs, first_seq, bool(value.get('hasMore')) and bool(seqs)


PENDING_LABELS = {'question': u'待回答', 'approval': u'待审批'}


def pending_input(sid):
    """AI 正等着用户的东西（提问 / 审批），读不到就当没有。
    回答走掌机弹窗或网页，这里只用来标记。"""
    try:
        state = rpc('session/state', {'request': {'sessionId': sid}})
    except Exception:
        return []
    return [k for k in (state.get('pendingInput') or []) if k in PENDING_LABELS]


def gs_call(path, data=None, timeout=TIMEOUT):
    """gameshell-terminal 插件的普通 HTTP 接口（不是 RPC），同一套 cookie。"""
    if not _primed[0]:
        _prime()
    for attempt in (0, 1):
        req = Request(BASE_URL + path, data)
        if data is not None:
            req.add_header('Content-Type', 'application/json')
        try:
            f = _opener.open(req, timeout=timeout)
            raw = f.read()
            f.close()
            return json.loads(raw.decode('utf-8'))
        except HTTPError as e:
            if e.code not in (401, 403):
                raise
            if attempt:
                raise AuthError(u'cookie 失效，请在 PC 重新配对')
            _prime()


def fetch_prompts():
    """插件挂着的待答提问 / 审批：[{'id','question','options','voice'}]。
    voice=True 的题可以用语音作答（选项可能为空）。
    since=-1 永远不等于版本号，服务端立刻返回，不会长轮询挂住。"""
    snap = gs_call('/api/gameshell/poll?since=-1')
    return [p for p in snap.get('prompts') or []
            if p.get('id') and (p.get('options') or p.get('voice'))]


def answer_prompt(pid, choice=None, custom=None):
    body = {'id': pid, 'custom': custom} if custom is not None else {'id': pid, 'choice': choice}
    gs_call('/api/gameshell/answer', json.dumps(body).encode('utf-8'))


def send_prompt(sid, text):
    rpc('session/prompt', {'request': {
        'requestId': str(uuid.uuid4()), 'sessionId': sid, 'mode': 'queue',
        'content': [{'type': 'text', 'text': text}]}})


def session_info(sid):
    """会话列表里的这一项；新会话发消息前是 blank、不在列表里，返回 None。"""
    for it in list_sessions():
        if it['id'] == sid:
            return it
    return None


def create_session(workspace_id):
    # 必须带 workspaceId：只给 cwd 的会话不归属任何工作区，网页侧栏里落在“未分组”
    value = rpc('session/create', {'request': {'workspaceId': workspace_id}})
    sid = value.get('sessionId')
    if not sid:
        raise RuntimeError('session/create: no sessionId')
    return sid


def list_workspaces():
    """网页侧栏的工作区（顺序一致）：[{'workspaceId','path','title'}]。
    工作区列表只有 WebSocket 流式接口，交给 python3.11 的 dsh_workspaces.py。"""
    proc = subprocess.Popen([PY3, '-W', 'ignore', WS_SCRIPT],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    t0 = time.time()
    while proc.poll() is None:
        if time.time() - t0 > WS_TIMEOUT:
            proc.kill()
            proc.wait()
            raise RuntimeError(u'读取工作区超时')
        time.sleep(0.1)
    out = proc.stdout.read().decode('utf-8', 'replace').strip()
    try:
        res = json.loads(out.splitlines()[-1]) if out else {}
    except ValueError:
        res = {}
    if res.get('error') or 'items' not in res:
        raise RuntimeError(res.get('error') or u'读取工作区失败')
    return [w for w in res['items'] if w.get('workspaceId')]


def age(ms):
    if not ms:
        return '-'
    d = time.time() - ms / 1000.0
    if d < 60:
        return '%ds' % int(d)
    if d < 3600:
        return '%dm' % int(d / 60)
    if d < 86400:
        return '%dh' % int(d / 3600)
    return '%dd' % int(d / 86400)


def short_ws(ws):
    s = ws.strip('-')
    if s.startswith('F-') or s.startswith('C-'):
        s = s[2:]
    return s[:18]


def clip(font, text, width):
    """按像素宽度截断，超出时末尾加省略号。"""
    t = u' '.join((text or u'').split())
    if font.size(t)[0] <= width:
        return t
    while t and font.size(t + u'…')[0] > width:
        t = t[:-1]
    return t + u'…'


def wrap(font, text, width, first, rest):
    """按像素宽度折行；first/rest 是首行和后续行的前缀。"""
    cache = {}

    def cw(ch):
        if ch not in cache:
            cache[ch] = font.size(ch)[0]
        return cache[ch]

    lines, cur, prefix = [], u'', first
    used = font.size(prefix)[0]
    for ch in text:
        w = cw(ch)
        if cur and used + w > width:
            lines.append(prefix + cur)
            cur, prefix = u'', rest
            used = font.size(prefix)[0]
        cur += ch
        used += w
    lines.append(prefix + cur)
    return lines


def load_voice_tools():
    """录音机里的 Recorder / save_wav（含降噪）；缺了就返回 None，语音功能不可用。"""
    if RECORDER_DIR not in sys.path:
        sys.path.insert(0, RECORDER_DIR)
    try:
        import recorder
    except ImportError:
        return None
    return recorder


ASK_POLL_SECS = 3          # 待答页多久重拉一次（网页先答了就收起）
ASK_OPT_H = 22


class App(object):
    def __init__(self, overlay=False):
        self.overlay = overlay  # 被 dsh_hotkey 从游戏里叫出来：答完最后一题就退出回游戏
        self.ask = None         # 待答：{'prompts', 'i', 'sel', 'scroll', 'msg', 'next'}
        # 不用 pygame.init()：它会打开 mixer 以 22050Hz 占住声卡，录音会少一半数据
        pygame.display.init()
        pygame.font.init()
        pygame.display.set_caption('DSH Sessions')
        self.scr = pygame.display.set_mode((W, H), pygame.NOFRAME if overlay else 0)
        self.f_big = pygame.font.Font(FONT, 16)
        self.f = pygame.font.Font(FONT, 13)
        self.f_small = pygame.font.Font(FONT, 12)
        self.a_key, self.b_key, self.y_key, self.x_key, self.mode = layout_keys()
        self.viewer = None      # 全屏看图：{'i': 图片表下标, 'surf', 'msg'}
        self.img_cache = {}     # attachmentId -> 缩放好的 Surface
        self.items = []
        self.sel = 0
        self.top = 0
        self.detail = None      # {'sid','title','lines':[...], 'scroll':0}
        self.voice = None       # {'stage': rec/asr/confirm/error, ...}
        self.voice_ask = None   # 语音是在回答哪道待答题（None：给会话发消息）
        self.wait = None        # 发送后等 AI：{'t0','next','seen'}
        self.picker = None      # 新建会话选工作区：{'items':[{'workspaceId','path','title'}], 'sel', 'top'}
        self.rec_mod = load_voice_tools()
        self.status = u'按 Start 刷新'
        self.status_until = time.time() + 3

    # ---------- 绘制
    def draw_bar(self, title, right=u''):
        pygame.draw.rect(self.scr, (24, 40, 64), (0, 0, W, 24))
        self.scr.blit(self.f_big.render(title, True, (240, 244, 255)), (6, 2))
        if right:
            surf = self.f_small.render(right, True, (150, 200, 255))
            self.scr.blit(surf, (W - surf.get_width() - 6, 6))

    def draw_list(self):
        self.scr.fill((12, 14, 20))
        self.draw_bar(u'DSH 会话 %d' % len(self.items), self.status if time.time() < self.status_until else '')
        y = 28
        for i in range(self.top, min(len(self.items), self.top + VISIBLE)):
            it = self.items[i]
            if i == self.sel:
                pygame.draw.rect(self.scr, (40, 70, 110), (0, y - 2, W, ROW_H - 2))
            title = clip(self.f, it.get('title') or '(untitled)', W - 12)
            meta = u'%s · %s%s' % (short_ws(it.get('ws') or ''), age(it.get('updatedAt')),
                                   u' · 运行中' if it.get('running') else u'')
            self.scr.blit(self.f.render(title, True, (235, 240, 250)), (6, y))
            self.scr.blit(self.f_small.render(meta, True, (150, 170, 200)), (6, y + 15))
            y += ROW_H
        pygame.draw.rect(self.scr, (20, 22, 30), (0, H - 24, W, 24))
        hint = u'A 打开  Y 新建  Start 刷新  B 退出'
        self.scr.blit(self.f_small.render(hint, True, (150, 200, 255)), (6, H - 19))

    def draw_picker(self):
        """列表页上的“新建会话：选工作区”浮层。"""
        p = self.picker
        box = pygame.Rect(10, 30, W - 20, H - 60)
        pygame.draw.rect(self.scr, (28, 32, 46), box)
        pygame.draw.rect(self.scr, (90, 110, 150), box, 1)
        self.scr.blit(self.f.render(u'新建会话：选工作区', True, (235, 240, 250)), (box.x + 8, box.y + 6))
        y = box.y + 28
        for i in range(p['top'], min(len(p['items']), p['top'] + PICK_ROWS)):
            if i == p['sel']:
                pygame.draw.rect(self.scr, (40, 70, 110), (box.x + 2, y - 1, box.width - 4, 20))
            w = p['items'][i]
            name = clip(self.f, w['title'] or ws_of(w['path']), box.width - 16)
            self.scr.blit(self.f.render(name, True, (235, 240, 250)), (box.x + 8, y))
            y += 21
        msg = p.get('msg') or u'A 新建   B 取消'
        self.scr.blit(self.f_small.render(msg, True, (150, 200, 255)), (box.x + 8, box.bottom - 20))

    def draw_detail(self):
        self.scr.fill((12, 14, 20))
        d = self.detail
        right = u'%d/%d' % (d['scroll'] + 1, max(1, len(d['lines'])))
        if d.get('pending'):
            right = u'/'.join(PENDING_LABELS[k] for k in d['pending']) + u' ' + right
        elif self.wait:
            right = u'AI 回复中… ' + right
        if d.get('loading'):
            right = u'加载中… ' + right
        room = W - 18 - self.f_small.size(right)[0]
        self.draw_bar(clip(self.f_big, d['title'], room), right)
        y = 28
        for line in d['lines'][d['scroll']:d['scroll'] + DETAIL_ROWS]:
            color = (235, 240, 250)
            if line.startswith(u'你: '):
                color = (150, 220, 255)
            elif line.startswith(u'AI: '):
                color = (210, 235, 210)
            elif line == COMPACT_NOTE or line.startswith(u'——'):
                color = (120, 130, 150)
            if IMG_MARK in line:
                color = (240, 210, 140)
            self.scr.blit(self.f.render(line, True, color), (4, y))
            y += 20
        pygame.draw.rect(self.scr, (20, 22, 30), (0, H - 24, W, 24))
        if d.get('imgs'):
            hint = (u'上下翻  X 看图  按住Y说话  Start 刷新  B 返回' if self.rec_mod
                    else u'上下翻  X 看图  Select 最新  Start 刷新  B 返回')
        else:
            hint = (u'上下翻  按住Y说话  Select 最新  Start 刷新  B 返回' if self.rec_mod
                    else u'上下翻  Select 最新  Start 刷新  B 返回')
        self.scr.blit(self.f_small.render(hint, True, (150, 200, 255)), (6, H - 19))

    def draw_voice(self):
        """会话页上的语音浮层。"""
        v = self.voice
        box = pygame.Rect(10, 40, W - 20, H - 80)
        pygame.draw.rect(self.scr, (28, 32, 46), box)
        pygame.draw.rect(self.scr, (90, 110, 150), box, 1)
        stage = v['stage']
        lines, hint, color = [], u'', (235, 240, 250)
        if stage == 'rec':
            secs = time.time() - v['t0']
            lvl = v['rec'].level
            lines = [u'● 录音中 %d 秒' % int(secs), u'松开 Y 结束']
            hint, color = u'', (240, 110, 110)
            bar = int((box.width - 40) * min(1.0, lvl * 8))
            pygame.draw.rect(self.scr, (60, 64, 80), (box.x + 20, box.bottom - 30, box.width - 40, 10))
            if bar > 0:
                pygame.draw.rect(self.scr, (240, 110, 110), (box.x + 20, box.bottom - 30, bar, 10))
        elif stage == 'asr':
            lines = [u'识别中…'] + ([] if time.time() - v['t0'] < 1 else [u'%d 秒' % int(time.time() - v['t0'])])
            hint = u'B 取消'
        elif stage == 'confirm':
            lines = wrap(self.f, v['text'], box.width - 16, u'', u'')[:6]
            hint = u'A 发送   Y 重录   B 取消'
        elif stage == 'sending':
            lines = [u'发送中…']
        elif stage == 'error':
            lines = wrap(self.f, v['text'], box.width - 16, u'', u'')[:6]
            hint, color = u'Y 重录   B 关闭', (240, 160, 120)
        y = box.y + 10
        for ln in lines:
            self.scr.blit(self.f.render(ln, True, color), (box.x + 8, y))
            y += 20
        if hint:
            self.scr.blit(self.f_small.render(hint, True, (150, 200, 255)), (box.x + 8, box.bottom - 20))

    def draw_viewer(self):
        """全屏看图：图片按比例缩进 320×216，底部一行说明。"""
        v, imgs = self.viewer, self.detail['imgs']
        ref = imgs[v['i']][1]
        self.scr.fill((0, 0, 0))
        if v.get('surf') is not None:
            s = v['surf']
            self.scr.blit(s, ((W - s.get_width()) // 2, (H - 24 - s.get_height()) // 2))
        else:
            msg = v.get('msg') or u'读取中…'
            for n, ln in enumerate(wrap(self.f, msg, W - 16, u'', u'')[:4]):
                self.scr.blit(self.f.render(ln, True, (235, 240, 250)), (8, 90 + n * 20))
        pygame.draw.rect(self.scr, (20, 22, 30), (0, H - 24, W, 24))
        cap = u'%d/%d  %s×%s  %s' % (v['i'] + 1, len(imgs), ref.get('width'), ref.get('height'),
                                    ref.get('name') or u'')
        hint = u'左右切换  B 返回'
        room = W - 18 - self.f_small.size(hint)[0]
        self.scr.blit(self.f_small.render(clip(self.f_small, cap, room), True, (235, 240, 250)), (6, H - 19))
        self.scr.blit(self.f_small.render(hint, True, (150, 200, 255)),
                      (W - self.f_small.size(hint)[0] - 6, H - 19))

    def draw(self):
        if self.ask and self.ask['prompts']:
            self.draw_ask()
            if self.voice:
                self.draw_voice()
        elif self.detail and self.viewer:
            self.draw_viewer()
        elif self.detail:
            self.draw_detail()
            if self.voice:
                self.draw_voice()
        else:
            self.draw_list()
            if self.picker:
                self.draw_picker()
        pygame.display.flip()

    # ---------- 数据
    def refresh(self):
        keep = self.items[self.sel]['id'] if 0 <= self.sel < len(self.items) else None
        self.status = u'读取中…'
        self.status_until = time.time() + 30
        self.draw()
        try:
            self.items = list_sessions()
        except AuthError as e:
            self.items = []
            self.status = e.args[0]
            self.status_until = time.time() + 30
            return
        except Exception as e:
            self.items = []
            self.status = u'连不上：%s' % str(e)[:20]
            self.status_until = time.time() + 10
            return
        ids = [it['id'] for it in self.items]
        if keep in ids:
            self.sel = ids.index(keep)                 # 列表按时间重排后仍停在原来那个会话
        if self.sel >= len(self.items):
            self.sel = max(0, len(self.items) - 1)
        self.top = max(0, min(self.top, self.sel), self.sel - VISIBLE + 1)
        self.status = u'%d 个会话' % len(self.items)
        self.status_until = time.time() + 3

    def back_to_list(self):
        self.detail = None
        self.wait = None
        self.refresh()

    def refresh_detail(self):
        """会话页 Start：重读消息并滚到最新。新会话还没消息时保留占位提示。"""
        d = self.detail
        old_title, is_new, old_lines = d['title'], d.get('new'), d['lines']
        if not self.load_detail(d['sid'], old_title, to_bottom=True):
            return
        if is_new:
            self.detail['new'] = True
            if not self.detail['count']:
                self.detail['lines'] = old_lines

    def open_session(self):
        if not self.items:
            return
        it = self.items[self.sel]
        self.wait = None
        self.load_detail(it['id'], it.get('title') or '', to_bottom=True)

    def load_detail(self, sid, title, to_bottom):
        """读会话消息并排版；to_bottom 时滚到最新一屏。读失败返回 False。"""
        try:
            messages, first_seq, has_more = session_messages(sid)
        except AuthError as e:
            self.status = e.args[0]
            self.status_until = time.time() + 10
            return False
        except Exception as e:
            self.status = u'打不开：%s' % str(e)[:20]
            self.status_until = time.time() + 6
            return False
        self.viewer = None
        lines, imgs = self.layout(messages, has_more)
        scroll = max(0, len(lines) - DETAIL_ROWS) if to_bottom else 0
        self.detail = {'sid': sid, 'title': title, 'lines': lines, 'scroll': scroll, 'imgs': imgs,
                       'count': len(messages), 'msgs': messages,
                       'first_seq': first_seq, 'has_more': has_more,
                       'pending': pending_input(sid)}
        return True

    def layout(self, messages, has_more):
        """消息排成屏幕行；第一行标明上面还有没有更早的消息。
        返回 (行, 图片表)，图片表每项 (所在行号, 图片引用)。"""
        lines = [u'—— 按 L1 加载更早消息 ——' if has_more else u'—— 会话开始 ——']
        imgs = []
        for m in messages:
            text = ' '.join((m.get('text') or '').split())
            if text.startswith(u'<'):
                text = u''        # 跳过 system-reminder 之类的注入
            if m.get('role') == 'note':
                lines.append(text)
                continue
            who = u'你: ' if m.get('role') == 'you' else u'AI: '
            if text:
                lines.extend(wrap(self.f, text, W - 8, who, u'    '))
            for ref in m.get('images') or []:
                label = u'%s图片 %d  %s×%s  %s' % (IMG_MARK, len(imgs) + 1, ref.get('width'),
                                                 ref.get('height'), ref.get('name') or u'')
                imgs.append((len(lines), ref))
                lines.append(clip(self.f, (u'' if text else who) + label, W - 8))
        if len(lines) == 1 and not has_more:
            lines.append(u'（没有可显示的消息）')
        return lines, imgs

    def load_earlier(self):
        """取当前最早一段之前的消息，拼到上面；屏幕停在原来看的位置。"""
        d = self.detail
        if not d or not d.get('has_more') or d.get('first_seq') is None:
            return
        d['loading'] = True
        self.draw()
        older, before, more = [], d['first_seq'], True
        try:
            for _ in range(EARLIER_TRIES):
                older, before, more = session_messages(d['sid'], before=before)
                if older or not more:
                    break
        except Exception as e:
            self.status = u'加载失败：%s' % str(e)[:20]
            self.status_until = time.time() + 6
            return
        finally:
            d['loading'] = False
        if self.detail is not d:
            return
        old_len = len(d['lines'])
        d['msgs'] = older + d['msgs']
        d['first_seq'], d['has_more'] = before, more
        d['count'] = len(d['msgs'])
        d['lines'], d['imgs'] = self.layout(d['msgs'], more)
        d['scroll'] = max(0, d['scroll'] + len(d['lines']) - old_len)

    # ---------- 语音
    def voice_start(self, ask_id=None):
        """ask_id：给待答页这道题录语音回答；None：给当前会话发消息。"""
        if not self.rec_mod:
            return
        if ask_id is None and (not self.detail or self.wait):
            return
        self.voice_ask = ask_id
        self.rec_mod.setup_mixer()
        rec = self.rec_mod.Recorder()
        rec.start()
        self.voice = {'stage': 'rec', 'rec': rec, 't0': time.time()}

    def voice_stop(self):
        v = self.voice
        data = v['rec'].stop()
        if time.time() - v['t0'] < MIN_VOICE_SECS or not data:
            self.voice = None
            return
        self.voice = {'stage': 'asr', 't0': time.time(), 'proc': None}
        self.draw()
        self.rec_mod.save_wav(VOICE_WAV, data)
        self.voice['proc'] = subprocess.Popen([PY3, '-W', 'ignore', ASR_SCRIPT, VOICE_WAV],
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def voice_poll(self):
        """识别子进程结束后转到确认 / 出错。"""
        v = self.voice
        proc = v['proc']
        if proc is None:
            return
        if proc.poll() is None:
            if time.time() - v['t0'] > ASR_TIMEOUT:
                proc.kill()
                proc.wait()
                self.voice = {'stage': 'error', 'text': u'识别超时'}
            return
        out = proc.stdout.read().decode('utf-8', 'replace').strip()
        try:
            res = json.loads(out.splitlines()[-1]) if out else {}
        except ValueError:
            res = {}
        text = (res.get('text') or u'').strip()
        if text:
            self.voice = {'stage': 'confirm', 'text': text}
        else:
            self.voice = {'stage': 'error',
                          'text': res.get('error') or u'没听清，再说一次'}

    def voice_cancel(self):
        v = self.voice
        if v and v['stage'] == 'asr' and v.get('proc') and v['proc'].poll() is None:
            v['proc'].kill()
            v['proc'].wait()
        self.voice = None

    def voice_send(self):
        if self.voice_ask is not None:
            return self.voice_answer()
        text = self.voice['text']
        self.voice = {'stage': 'sending'}
        self.draw()
        try:
            send_prompt(self.detail['sid'], text)
        except Exception as e:
            self.voice = {'stage': 'error', 'text': u'发送失败：%s' % e}
            return
        self.voice = None
        now = time.time()
        self.wait = {'t0': now, 'next': now, 'busy_seen': False}

    def wait_poll(self):
        """发送后定时刷新，会话不再运行（且至少见过一次运行或已过 10 秒）就停。"""
        w = self.wait
        now = time.time()
        if now < w['next']:
            return
        w['next'] = now + POLL_SECS
        d = self.detail
        is_new = d.get('new')
        self.load_detail(d['sid'], d['title'], to_bottom=True)
        if is_new:
            self.detail['new'] = True
        try:
            info = session_info(d['sid'])
            running = bool(info and info['running'])
            if info and is_new and info['title'] != '(untitled)':
                self.detail['title'] = info['title']      # DSH 自动起好标题后换上
                self.detail['new'] = False
        except Exception:
            running = True
        if self.detail.get('pending'):
            w['t0'] = now        # AI 在等你回答：不算超时，答完后继续等它的回复
        w['busy_seen'] = w['busy_seen'] or running
        settled = not running and (w['busy_seen'] or now - w['t0'] > 10)
        if settled or now - w['t0'] > WAIT_MAX_SECS:
            self.load_detail(d['sid'], self.detail['title'], to_bottom=True)
            self.wait = None

    def voice_key(self, k):
        """语音浮层打开时的按键处理。"""
        stage = self.voice['stage']
        if stage == 'asr' and k in (self.b_key, pygame.K_ESCAPE):
            self.voice_cancel()
        elif stage == 'confirm':
            if k in (self.a_key, pygame.K_RETURN):
                self.voice_send()
            elif k == self.y_key:
                self.voice = None
                self.voice_start(self.voice_ask)
            elif k in (self.b_key, pygame.K_ESCAPE):
                self.voice = None
        elif stage == 'error':
            if k == self.y_key:
                self.voice = None
                self.voice_start(self.voice_ask)
            elif k in (self.b_key, pygame.K_ESCAPE):
                self.voice = None

    # ---------- 看图
    def viewer_open(self):
        """从当前屏幕上的第一张图开始看；这一屏没有就找最近的一张。"""
        d = self.detail
        imgs = d.get('imgs') or []
        if not imgs:
            self.status = u'这个会话里没有图片'
            self.status_until = time.time() + 3
            return
        top, bottom = d['scroll'], d['scroll'] + DETAIL_ROWS
        on_screen = [i for i, (ln, _) in enumerate(imgs) if top <= ln < bottom]
        if on_screen:
            i = on_screen[0]
        else:
            i = min(range(len(imgs)), key=lambda j: abs(imgs[j][0] - top))
        self.viewer_show(i)

    def viewer_show(self, i):
        d = self.detail
        sid, ref = d['sid'], d['imgs'][i][1]
        self.viewer = {'i': i, 'surf': self.img_cache.get(ref['attachmentId'])}
        if self.viewer['surf'] is not None:
            return
        self.draw()                       # 先显示“读取中…”
        try:
            raw = read_image(sid, ref)
            ext = {'image/png': 'x.png', 'image/jpeg': 'x.jpg', 'image/gif': 'x.gif',
                   'image/webp': 'x.webp'}.get(ref.get('mediaType'), 'x.png')
            from io import BytesIO
            img = pygame.image.load(BytesIO(raw), ext).convert(32)   # smoothscale 只吃 24/32 位
            iw, ih = img.get_size()
            k = min(float(W) / iw, float(H - 24) / ih, 1.0)
            size = (max(1, int(iw * k)), max(1, int(ih * k)))
            surf = (pygame.transform.smoothscale(img, size) if k < 1.0 else img).convert()
        except AuthError as e:
            self.viewer['msg'] = e.args[0]
            return
        except Exception as e:
            self.viewer['msg'] = u'打不开这张图：%s' % str(e)[:60]
            return
        self.img_cache[ref['attachmentId']] = surf
        if self.viewer and self.viewer['i'] == i:
            self.viewer['surf'] = surf

    def viewer_key(self, k):
        n = len(self.detail['imgs'])
        if k in (self.b_key, self.x_key, pygame.K_ESCAPE):
            d, ln = self.detail, self.detail['imgs'][self.viewer['i']][0]
            if not d['scroll'] <= ln < d['scroll'] + DETAIL_ROWS:   # 回到会话时让这张图那行露出来
                d['scroll'] = max(0, ln - DETAIL_ROWS // 2)
            self.viewer = None
        elif k in (pygame.K_LEFT, pygame.K_UP) and self.viewer['i'] > 0:
            self.viewer_show(self.viewer['i'] - 1)
        elif k in (pygame.K_RIGHT, pygame.K_DOWN) and self.viewer['i'] < n - 1:
            self.viewer_show(self.viewer['i'] + 1)

    # ---------- 新建会话
    def picker_open(self):
        self.status = u'读取工作区…'
        self.status_until = time.time() + 30
        self.draw()
        try:
            items = list_workspaces()
        except Exception as e:
            self.status = u'%s' % e
            self.status_until = time.time() + 6
            return
        self.status_until = 0
        if not items:
            self.status = u'没有工作区'
            self.status_until = time.time() + 4
            return
        self.picker = {'items': items, 'sel': 0, 'top': 0}

    def picker_key(self, k):
        p = self.picker
        if k in (self.b_key, pygame.K_ESCAPE):
            self.picker = None
        elif k in (pygame.K_UP, pygame.K_DOWN):
            p['sel'] = max(0, min(len(p['items']) - 1, p['sel'] + (-1 if k == pygame.K_UP else 1)))
            p['top'] = min(p['top'], p['sel'])
            p['top'] = max(p['top'], p['sel'] - PICK_ROWS + 1)
        elif k in (self.a_key, pygame.K_RETURN):
            self.picker_create()

    def picker_create(self):
        p = self.picker
        it = p['items'][p['sel']]
        p['msg'] = u'创建中…'
        self.draw()
        try:
            sid = create_session(it['workspaceId'])
        except Exception as e:
            p['msg'] = u'创建失败：%s' % str(e)[:24]
            return
        self.picker = None
        self.wait = None
        self.detail = {'sid': sid, 'title': u'%s · %s' % (NEW_TITLE, it['title'] or ws_of(it['path'])),
                       'lines': [u'（新会话，按住 Y 说话）'], 'scroll': 0, 'count': 0, 'new': True}

    def move(self, delta):
        if self.detail:
            if delta < 0 and self.detail['scroll'] == 0 and self.detail.get('has_more'):
                self.load_earlier()
            self.detail['scroll'] = max(0, min(len(self.detail['lines']) - 1,
                                               self.detail['scroll'] + delta))
            return
        if not self.items:
            return
        self.sel = max(0, min(len(self.items) - 1, self.sel + delta))
        if self.sel < self.top:
            self.top = self.sel
        if self.sel >= self.top + VISIBLE:
            self.top = self.sel - VISIBLE + 1

    # ---------- 待答（AI 的提问 / 审批）
    def ask_fetch(self):
        """拉一次待答列表；拉不到返回 None。"""
        try:
            return fetch_prompts()
        except AuthError as e:
            self.status = e.args[0]
        except Exception as e:
            self.status = u'读不到待答：%s' % str(e)[:20]
        self.status_until = time.time() + 6
        return None

    def ask_open(self):
        """有待答就打开待答页，返回是否打开。"""
        prompts = self.ask_fetch()
        if not prompts:
            return False
        self.ask = {'prompts': prompts, 'i': 0, 'sel': 0, 'scroll': 0, 'msg': u'',
                    'next': time.time() + ASK_POLL_SECS}
        return True

    def ask_sync(self, prompts):
        """对齐服务端列表：正在看的那题还在就停在原处，不在了（网页答了）就换下一题。"""
        a = self.ask
        cur = a['prompts'][a['i']]['id'] if a['prompts'] else None
        ids = [p['id'] for p in prompts]
        a['prompts'] = prompts
        if cur in ids:
            a['i'] = ids.index(cur)
            return
        a['i'], a['sel'], a['scroll'] = 0, 0, 0
        if prompts and cur is not None:
            a['msg'] = u'上一题已在网页回答'

    def ask_poll(self):
        a = self.ask
        if time.time() < a['next']:
            return
        a['next'] = time.time() + ASK_POLL_SECS
        prompts = self.ask_fetch()
        if prompts is not None:
            self.ask_sync(prompts)

    def ask_submit(self):
        a = self.ask
        p = a['prompts'][a['i']]
        if not p['options']:
            return
        a['msg'] = u'提交中…'
        self.draw()
        err = self.ask_post(p['id'], choice=p['options'][a['sel']])
        a['msg'] = err or u''
        if not err:
            self.ask_done(p['id'])

    def ask_post(self, pid, choice=None, custom=None):
        """提交一个回答，返回出错提示（成功返回 None）。"""
        try:
            answer_prompt(pid, choice, custom)
        except AuthError as e:
            return e.args[0]
        except HTTPError as e:
            if e.code != 404:             # 404：已经被网页答掉，当作完成
                return u'提交失败：HTTP %d' % e.code
        except Exception as e:
            return u'提交失败：%s' % str(e)[:20]
        return None

    def ask_done(self, pid):
        prompts = self.ask_fetch()
        self.ask_sync([q for q in prompts or [] if q['id'] != pid])

    def voice_answer(self):
        """把确认过的语音文字作为这道题的「其他」回答交上去。"""
        pid, text = self.voice_ask, self.voice['text']
        self.voice = {'stage': 'sending'}
        self.draw()
        err = self.ask_post(pid, custom=text)
        if err:
            self.voice = {'stage': 'error', 'text': err}
            return
        self.voice, self.voice_ask = None, None
        if self.ask:
            self.ask_done(pid)

    def ask_question_lines(self):
        a = self.ask
        p = a['prompts'][a['i']]
        lines = []
        for para in (p.get('question') or u'').split('\n'):
            lines.extend(wrap(self.f, para, W - 12, u'', u'') if para.strip() else [u''])
        return lines

    def ask_rows(self):
        """问题区一屏能放几行（选项放底部）。"""
        n_opts = len(self.ask['prompts'][self.ask['i']]['options'])
        return max(2, (H - 24 - 24 - 8 - n_opts * ASK_OPT_H) // 18)

    def draw_ask(self):
        a = self.ask
        self.scr.fill((12, 14, 20))
        p = a['prompts'][a['i']]
        self.draw_bar(u'DSH 待答', u'%d/%d' % (a['i'] + 1, len(a['prompts'])))
        lines, rows = self.ask_question_lines(), self.ask_rows()
        y = 28
        for ln in lines[a['scroll']:a['scroll'] + rows]:
            self.scr.blit(self.f.render(ln, True, (235, 240, 250)), (6, y))
            y += 18
        y = H - 24 - 4 - len(p['options']) * ASK_OPT_H
        for n, opt in enumerate(p['options']):
            if n == a['sel']:
                pygame.draw.rect(self.scr, (40, 70, 110), (2, y - 1, W - 4, ASK_OPT_H - 2))
            self.scr.blit(self.f.render(clip(self.f, opt, W - 16), True, (235, 240, 250)), (8, y + 2))
            y += ASK_OPT_H
        pygame.draw.rect(self.scr, (20, 22, 30), (0, H - 24, W, 24))
        hint = a['msg'] or self.ask_hint(p, len(lines) > rows)
        self.scr.blit(self.f_small.render(hint, True, (150, 200, 255)), (6, H - 19))

    def ask_hint(self, p, more):
        parts = []
        if p['options']:
            parts.append(u'上下选  A 确定')
        if p.get('voice') and self.rec_mod:
            parts.append(u'按住Y语音答')
        if more:
            parts.append(u'左右翻')
        parts.append(u'B 关闭')
        return u'  '.join(parts)

    def ask_key(self, k):
        """返回 False 表示整个程序该退出（游戏里叫出来、答完或按 B）。"""
        a = self.ask
        p = a['prompts'][a['i']]
        n = len(p['options'])
        if k in (self.b_key, pygame.K_ESCAPE):
            self.ask = None
            return not self.overlay
        if k == self.y_key and p.get('voice'):
            self.voice_start(p['id'])
        elif k in (pygame.K_UP, pygame.K_DOWN) and n:
            a['sel'] = (a['sel'] + (-1 if k == pygame.K_UP else 1)) % n
        elif k in (pygame.K_LEFT, pygame.K_RIGHT):
            last = max(0, len(self.ask_question_lines()) - self.ask_rows())
            step = self.ask_rows() * (-1 if k == pygame.K_LEFT else 1)
            a['scroll'] = max(0, min(last, a['scroll'] + step))
        elif k in (self.a_key, pygame.K_RETURN):
            self.ask_submit()
            if not a['prompts']:
                self.ask = None
                if self.overlay:
                    return False
                self.status, self.status_until = u'都答完了', time.time() + 3
        return True

    # ---------- 主循环
    def run(self):
        wake_screen()
        if not self.ask_open():
            self.refresh()
        running = True
        while running:
            if self.ask and not self.voice:            # 录语音回答时不换题
                self.ask_poll()
                if self.ask and not self.ask['prompts']:     # 全被网页答掉了
                    self.ask = None
                    if self.overlay:
                        break
                    self.refresh()
            if self.voice and self.voice['stage'] == 'asr':
                self.voice_poll()
            if self.wait and self.detail and not self.voice and not self.viewer:
                self.wait_poll()
            self.draw()
            for e in pygame.event.get():
                if e.type == pygame.QUIT:
                    running = False
                elif e.type == pygame.KEYUP:
                    if e.key == self.y_key and self.voice and self.voice['stage'] == 'rec':
                        self.voice_stop()
                elif e.type == pygame.KEYDOWN and self.voice:
                    if self.voice['stage'] != 'rec':
                        self.voice_key(e.key)
                elif e.type == pygame.KEYDOWN and self.ask:
                    running = self.ask_key(e.key)
                    if running and not self.ask and not self.items:
                        self.refresh()             # 开机直接进的待答页，列表还没读过
                elif e.type == pygame.KEYDOWN and self.picker:
                    self.picker_key(e.key)
                elif e.type == pygame.KEYDOWN and self.viewer and self.detail:
                    self.viewer_key(e.key)
                elif e.type == pygame.KEYDOWN:
                    k = e.key
                    if k == self.x_key and self.detail:
                        self.viewer_open()
                    elif k == self.y_key and self.detail:
                        self.voice_start()
                    elif k == self.y_key:
                        self.picker_open()
                    elif k in (self.b_key, pygame.K_ESCAPE):
                        if self.detail:
                            self.back_to_list()
                        else:
                            running = False
                    elif k == pygame.K_RETURN:          # Start
                        if self.detail:
                            self.refresh_detail()
                        elif not self.ask_open():      # 有待答先答，没有就刷新列表
                            self.refresh()
                    elif k == self.a_key:
                        if not self.detail:
                            self.open_session()
                        else:
                            self.detail['scroll'] = 0
                    elif k in (pygame.K_TAB, pygame.K_h) and self.detail:   # L1（Tab；launcher 记作 LK1=h）
                        self.load_earlier()
                    elif k == pygame.K_UP:
                        self.move(-1)
                    elif k == pygame.K_DOWN:
                        self.move(1)
                    elif k == pygame.K_LEFT:
                        self.move(-VISIBLE)
                    elif k == pygame.K_RIGHT:
                        self.move(VISIBLE)
                    elif k == pygame.K_SPACE:           # Select
                        if self.detail:
                            d = self.detail
                            d['scroll'] = max(0, len(d['lines']) - DETAIL_ROWS)
                        else:
                            self.refresh()
                    elif k == pygame.K_ESCAPE:
                        running = False
            time.sleep(0.05)
        pygame.quit()


def check():
    """命令行自检：只打印数量与前几个标题，不输出 cookie。"""
    try:
        items = list_sessions()
    except AuthError as e:
        print('AUTH: ' + e.args[0].encode('utf-8'))
        return 2
    print('OK count=%d via %s' % (len(items), BASE_URL))
    print('prompts=%d' % len(fetch_prompts()))
    for it in items[:3]:
        print('  %s | %s | %s' % (it['title'][:24].encode('utf-8'), it['ws'].encode('utf-8'),
                                  'running' if it['running'] else age(it['updatedAt'])))
    if items:
        msgs = session_messages(items[0]['id'], 6)[0]
        print('detail[0] messages=%d' % len(msgs))
        for m in msgs[-2:]:
            print('  %s: %s' % (m['role'], ' '.join(m['text'].split())[:40].encode('utf-8')))
    for it in items[:30]:                  # 找一张图验证 session/attachment
        refs = [r for m in session_messages(it['id'], 200)[0] for r in m.get('images') or []]
        if refs:
            raw = read_image(it['id'], refs[0])
            print((u'image: %s %s %dx%d got %d bytes (expect %d)' % (
                it['title'][:20], refs[0].get('mediaType'), refs[0].get('width'),
                refs[0].get('height'), len(raw), refs[0].get('bytes'))).encode('utf-8'))
            break
    else:
        print('image: none in recent sessions')
    return 0


if __name__ == '__main__':
    if '--check' in sys.argv:
        sys.exit(check())
    import pygame
    App(overlay='--overlay' in sys.argv).run()
