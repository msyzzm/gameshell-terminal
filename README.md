# gameshell-terminal

[English](README.en.md) · 中文

把一台 2018 年的 ClockworkPi GameShell（320×240）接成 DSH 的实体终端：
AI 的**每个提问和审批都会同时出现在网页和掌机上，哪边先答，另一边立刻收起**。
掌机来题时响一声提示音；**玩游戏时按 R2 即可暂停游戏、弹出待答页**，答完自动回到游戏。

![提问](docs/images/ask.png)
![桌面](docs/images/desktop.png)

---

## 组成

```
DSH（agent）
  └── 提问/审批应答链 ──┬──► 网页卡片
                        └──► /api/gameshell/poll ◄── 掌机长轮询（任意网络，先答者胜）
                                                        │
                              dsh_hotkey.py（常驻）：新题响铃；R2 → 暂停前台程序
                                                        └──► dsh_sessions.py 待答页 / 会话浏览
```

| 目录 | 内容 |
|---|---|
| `bundle/` | DSH bundle `gameshell-terminal`：把提问和审批挂到 `/api/gameshell/poll`，接收 `/api/gameshell/answer` |
| `device/dsh_hotkey.py` | 掌机常驻服务（python2 + Xlib）：长轮询响铃、R2 全局热键、暂停/恢复游戏，systemd 托管 |
| `device/dsh_sessions.py` | 掌机 pygame 应用：待答页 + DSH 会话浏览（看消息、看图、新建会话、可选语音） |
| `device/dsh_workspaces.py` | 新建会话时列出工作区（python3 + `websocket-client`、`certifi`） |
| `docs/images/` | 截图 |

## 掌机端

依赖（GameShell 原生系统自带大半）：python2 的 `pygame`、`python-xlib`，`xdotool`、`aplay`、文泉驿字体、X11。
新建会话需要 python3（默认路径 `/opt/python3.11/bin/python3.11`）及 `websocket-client`、`certifi`。

```bash
scp -r device/ cpi@<掌机IP>:/home/cpi/dsh-lite/
ssh cpi@<掌机IP> 'sudo cp /home/cpi/dsh-lite/dsh-hotkey.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now dsh-hotkey'
```

还要做两件事：

1. `dsh-hotkey.service` 里的 `DSH_URL` 改成你的 DSH 网站；`dsh_sessions.py`、`dsh_workspaces.py` 里的默认 `BASE_URL` 也改掉（从 launcher 菜单启动时没有这个环境变量）；
2. 把 DSH 的登录 cookie（`dsh_session` 的值）写进 `/home/cpi/.dsh-lite-session`（权限 0600）。

### 按键

| 场景 | 按键 |
|---|---|
| 任何时候（游戏、桌面） | **R2**：暂停前台程序，打开待答页；没有待答时打开会话列表 |
| 待答页 | ↑↓ 选项、**A / Start 确定**、←→ 翻长问题、**B 关闭**（题还留着，网页也能答） |
| 会话列表 | A 打开、Y 新建会话、Start 刷新（有待答先进待答页）、B 退出 |
| 会话页 | ↑↓ 翻、L1 加载更早、Select 跳到最新、X 看图、按住 Y 说话（可选）、B 返回 |

R2 在 X 根窗口上被动抢占，桌面和游戏都收不到。RetroArch 用 `udev` 输入驱动时会绕过 X 直接读键盘，需要在 `retroarch.cfg` 里设 `input_player1_r2 = "nul"`（改之前先退出 RetroArch，它退出时会重写配置）。

## 接入 DSH

把 `bundle/` 装进 profile：

1. `package.json` 的 `dependencies` 加 `"@local/gameshell-terminal": "link:<bundle 绝对路径>"`，`dsh.profile.bundles` 加一条 `@local/gameshell-terminal`；
2. `pnpm install` 后重载插件（或在面板里禁用→启用一次）。

之后 AI 的提问、审批自动同步到掌机，AI 不需要调用任何特别的工具。

## 提问和审批怎么同步

插件以 `prepend: true` 挂在 `user-questions/request` 和 `approval/request` 两条应答链最前面：收到请求后一边放进给掌机的待答列表，一边 `next()` 交给网页。

掌机是客户端：`dsh_hotkey.py` 长轮询 `GET /api/gameshell/poll?since=<版本>`（无变化时挂起 25 秒），只用来响铃；待答页用 `since=-1` 立即取列表，作答后 `POST /api/gameshell/answer {id, choice}`。两个地址都走 DSH 正常登录。连接方向是掌机 → 网站，所以掌机在家在外都能收到。

- **掌机上**：提问显示问题和选项，也可以按住 Y 用语音作答（识别出的文字作为「其他」回答，自由填写和选项超限的题也能答）；审批显示「允许一次 / 拒绝」。多选题只提示到网页作答。
- **掌机先答**：把交给网页那份请求的 `signal` 换成插件自己的信号并 `abort()`，网页等待以 `ASK_ABORTED` 结算，卡片收起。
  不能从外部调 `userQuestions/answer`：它只对已进入 `continued` 的问题生效，审批则完全不能远程回答。
- **网页先答**：待答页 3 秒内发现题没了，自动换下一题；从游戏里叫出的待答页没题了就退出，恢复游戏。
- **没有网页在线**而掌机在线：只等掌机。

## 已知限制

- 屏幕 320×240：一屏一个问题，选项最多 6 个，长文本用 ←→ 翻页。
- 新题只响一次提示音，不会重复提醒；掌机不会自己把题转给网页。
- R2 被让出：PS1、N64 等用到 R2 的游戏会少一个键。可改 `dsh_hotkey.py` 的 `HOTKEY` 换键。
- 暂停用 `SIGSTOP` 暂停前台窗口的进程；服务异常退出时留下的暂停进程，下次启动会先恢复（记录在 `/tmp/dsh-hotkey.paused`）。
- 配对 cookie 过期后掌机收不到题（日志出现「cookie 失效」），重新写入 cookie 即可。
- 提示音 `device/alert.wav` 是 1.5 秒三音阶（C5-E5-G5 + C5），走 ALSA 默认设备：掌机上跑着 PulseAudio 时由它决定出口（例如连着蓝牙耳机就走耳机），所以服务里设了 `XDG_RUNTIME_DIR=/run/user/1000`。
- 语音输入（会话页按住 Y）依赖不在本仓库里的录音模块和语音识别脚本，缺了就自动隐藏。

## 排查

| 现象 | 原因与做法 |
|---|---|
| 来题时屏幕是黑的 | X 屏保熄屏。服务启动时会执行 `xset s off -dpms`；X 重启后服务会随之重启再执行一次 |
| 按 R2 没反应 | `journalctl -u dsh-hotkey`：看是否有 `ready: hotkey keycode …`；X 没起来时服务会每 5 秒重试 |
| 按 R2 时游戏里也有动作 | 游戏直接读 evdev（如 RetroArch `udev` 驱动），在游戏配置里把这个键设为空 |
| 掌机收不到提问 / 审批 | `journalctl -u dsh-hotkey`：`poll auth` = cookie 缺失或失效；`poll failed` = 连不上 `DSH_URL` |
| 回到游戏后画面变成 1×1 或 loading 图 | SDL2 全屏程序失去焦点会最小化。启动游戏的环境里设 `SDL_VIDEO_MINIMIZE_ON_FOCUS_LOSS=0`；服务恢复时也会把窗口改回 320×240 |

## 目录

```
bundle/                    DSH bundle（package.json / cordis.patch.yml / index.js / locale / docs）
device/dsh_hotkey.py       掌机常驻服务：响铃 + R2 热键
device/dsh-hotkey.service  systemd 单元
device/dsh_sessions.py     待答页 + 会话浏览
device/dsh_workspaces.py   新建会话用的工作区列表
device/alert.wav           提示音
docs/images/               截图
```

## License

MIT，见 [LICENSE](LICENSE)。
