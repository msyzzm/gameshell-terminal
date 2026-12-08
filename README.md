# gameshell-terminal

[English](README.en.md) · 中文

把一台 2018 年的 ClockworkPi GameShell（320×240）接成 AI 的实体终端：
屏幕上显示文字、推通知、弹问题、读实体按键；配合一个 DSH 插件，AI 的**每个提问和审批都会同时出现在网页和掌机上，哪边先答，另一边立刻收起**。

![提问](docs/images/ask.png)
![桌面](docs/images/desktop.png)

---

## 组成

```
DSH（agent）
  │  MCP over HTTP (POST /mcp，局域网)
  ├──────────────► 掌机 clockpi_face :8765 ──► 320×240 X 全屏窗口 + 提示音
  │
  └── 提问/审批应答链 ──┬──► 网页卡片
                        └──► /api/gameshell/poll ◄── 掌机长轮询（任意网络，先答者胜）
```

| 目录 | 内容 |
|---|---|
| `device/` | 掌机端服务 `clockpi_face.py`：零第三方依赖的 MCP 服务（标准库 `http.server` + Pillow 渲染 + evdev 读按键），systemd 托管 |
| `bundle/` | DSH bundle：一次装两行——`gameshell-mcp`（MCP client）与 `gameshell-terminal`（提问与审批镜像） |
| `docs/images/` | 截图 |

## 掌机端

依赖（GameShell 原生系统自带大半）：`python3`、`python3-pil`、文泉驿字体、`feh`、X11。

```bash
scp -r device/ cpi@<掌机IP>:/home/cpi/clockpi-face/
ssh cpi@<掌机IP> 'sudo cp /home/cpi/clockpi-face/clockpi-face.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now clockpi-face'
```

服务监听 `0.0.0.0:8765`，端点 `POST /mcp`（streamable-http，JSON-RPC）。

要在掌机上接收提问和审批，再做两件事（不做也不影响 MCP 工具）：

1. 在 `clockpi-face.service` 里取消注释 `Environment=DSH_URL=https://你的DSH网站`（或放进 systemd drop-in）；
2. 把 DSH 的登录 cookie（`dsh_session` 的值）写进 `/home/cpi/.dsh-lite-session`。

### 工具

| 工具 | 作用 |
|---|---|
| `show(text, title)` | 显示一段文字（自动折行），返回 `ok` |
| `notify(text, beep)` | 通知（带时间戳），可播放提示音 |
| `ask(question, options, timeout)` | 弹问题与选项，**立即返回** `task_id`，用 `answer` 取结果 |
| `wait_button(timeout)` | 等下一次按键，返回键名 |
| `answer(task_id, wait_seconds≤25)` | 取 `ask`/`wait_button` 的结果；`pending` 表示还在等 |
| `cancel(task_id)` | 取消等待中的任务 |
| `status()` | IP、电量、内存、运行时长、是否忙 |
| `hide()` | 关窗口、释放键盘，回到原来的桌面 |

按键：↑↓ 移动、**A / Start 确认**、**B 取消**、**Menu 返回桌面**。

## 接入 DSH

把 `bundle/` 装进 profile（它是自带 `cordis.patch.yml` 的 bundle，一次装两行）：

1. `bundle/cordis.patch.yml` 里的 `url` 改成你的掌机地址；
2. `package.json` 的 `dependencies` 加 `"@local/gameshell-terminal": "link:<bundle 绝对路径>"`，`dsh.profile.bundles` 加一条 `@local/gameshell-terminal`；
3. `pnpm install` 后重载插件（或在面板里禁用→启用一次）。

之后会多出两样东西：`mcp__gameshell__*` 的一组工具；以及 AI 的提问、审批自动同步到掌机（AI 不需要调用任何特别的工具）。

也可以用环境变量覆盖默认端点：`GAMESHELL_MCP_URL=http://192.168.1.50:8765/mcp`。

## 提问和审批怎么同步

插件以 `prepend: true` 挂在 `user-questions/request` 和 `approval/request` 两条应答链最前面：收到请求后一边放进给掌机的待答列表，一边 `next()` 交给网页。

掌机是客户端：长轮询 `GET /api/gameshell/poll?since=<版本>`（无变化时挂起 25 秒），作答后 `POST /api/gameshell/answer {id, choice}`。两个地址都走 DSH 正常登录。连接方向是掌机 → 网站，所以掌机在家在外都能收到。

- **掌机上**：提问显示问题和选项，末尾多一项「去网页回答」；审批显示「允许一次 / 拒绝 / 去网页决定」。多选、自由填写、选项超限的题只响铃提醒，到网页作答。5 分钟没人答会重新弹出并响铃，最多 6 次。
- **掌机先答**：把交给网页那份请求的 `signal` 换成插件自己的信号并 `abort()`，网页等待以 `ASK_ABORTED` 结算，卡片收起。
  不能从外部调 `userQuestions/answer`：它只对已进入 `continued` 的问题生效，审批则完全不能远程回答。
- **网页先答**：取消掌机上的任务并关窗退回桌面。
- **没有网页在线**而掌机在线：只等掌机。

## 已知限制

- 屏幕 320×240：一屏一个问题，选项最多 6 个，长文本会自动折行但放不下太多。
- 掌机等待回答时会**独占键盘**，此时不能在上述玩游戏。
- 掌机离线不影响 DSH 启动（`failOnStartupError: false`），提问自动退化为只在网页进行；掌机之后上线仍会收到还没答的题。
- `mcp__gameshell__*` 工具（show / notify 等）由 DSH 主机推到掌机 8765 端口，只在局域网内有效；提问/审批镜像不受此限。
- 配对 cookie 过期后掌机收不到题（日志出现「cookie 失效」），重新写入 cookie 即可。
- 提示音走 ALSA 默认设备：掌机上跑着 PulseAudio 时由它决定出口（例如连着蓝牙耳机就走耳机）。服务需能连上 cpi 的 PulseAudio，可在 drop-in 里加 `Environment=XDG_RUNTIME_DIR=/run/user/1000`。
- 提醒音是运行时合成的 1.5 秒三音阶（C5-E5-G5 + C5），改 `ALERT_NOTES` 即可换音型；**改音型要同时改 `ALERT_FILE` 的文件名**，否则设备上缓存的 WAV 不会重建。

## 排查

| 现象 | 原因与做法 |
|---|---|
| 屏幕全黑，但 MCP 调用都成功 | 先看 `/sys/class/backlight/*/brightness` 是不是 0（X 屏保熄灯）。服务里已用 `xset s off -dpms` 关闭，并在每次绘制时唤醒背光；非 root 用户需要 udev 放开 brightness 写权限 |
| 界面更新慢半拍 | `feh` 是轮询重读 PNG，`--reload 1` 会滞后近 1 秒，改成 `0.25` |
| 掌机收不到提问 / 审批 | 看 `journalctl -u clockpi-face`：「未配对」= 缺 cookie 文件；「cookie 失效」= 重新写 cookie；`remote poll failed` = 掌机连不上 `DSH_URL` |
| 录屏颜色不对 | `xwd` 头里 `red_mask=0xFF0000` 且 `byte_order=0`，像素内存序是 **[B,G,R,X]**，要按平面取再交织 |
| 服务起来了但没画面 | 桌面 X 未就绪时服务会等；确认 `DISPLAY=:0` 与 `XAUTHORITY` 可访问 |

## 目录

```
bundle/                 DSH bundle（package.json / cordis.patch.yml / index.js / locale / docs）
device/clockpi_face.py  掌机端 MCP 服务
device/test_face.py     9 项单元测试（python3 -m unittest -v test_face）
docs/images/            截图
```

## License

MIT，见 [LICENSE](LICENSE)。
