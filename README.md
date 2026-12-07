# gameshell-terminal

把一台 2018 年的 ClockworkPi GameShell（320×240）接成 AI 的实体终端：
屏幕上显示文字、推通知、弹问题、读实体按键；配合一个 DSH 插件，还能让**网页和掌机同时问同一个问题，哪边先答，另一边立刻收起**。

![提问](docs/images/ask.png)
![桌面](docs/images/desktop.png)

---

## 组成

```
DSH（agent）
  │  MCP over HTTP (POST /mcp)
  ├──────────────► 掌机 clockpi_face :8765 ──► 320×240 X 全屏窗口 + 蜂鸣
  │
  └── dual_ask ──┬──► 网页提问卡片
                 └──► 掌机提问卡片（同一个问题，先答者胜）
```

| 目录 | 内容 |
|---|---|
| `device/` | 掌机端服务 `clockpi_face.py`：零第三方依赖的 MCP 服务（标准库 `http.server` + Pillow 渲染 + evdev 读按键），systemd 托管 |
| `bundle/` | DSH bundle：一次装两行——`gameshell-mcp`（MCP client）与 `gameshell-terminal`（`dual_ask` 工具） |
| `docs/images/` | 截图 |

## 掌机端

依赖（GameShell 原生系统自带大半）：`python3`、`python3-pil`、文泉驿字体、`feh`、X11。

```bash
scp -r device/ cpi@<掌机IP>:/home/cpi/clockpi-face/
ssh cpi@<掌机IP> 'sudo cp /home/cpi/clockpi-face/clockpi-face.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now clockpi-face'
```

服务监听 `0.0.0.0:8765`，端点 `POST /mcp`（streamable-http，JSON-RPC）。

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

之后会多出两样东西：`mcp__gameshell__*` 的一组工具，和 `dual_ask`。

也可以用环境变量覆盖默认端点：`GAMESHELL_MCP_URL=http://192.168.1.50:8765/mcp`。

## dual_ask 是怎么收掉的

`dual_ask(question, options, timeout)` 同时向两边发起，`Promise.race` 取先到的那个。

- **掌机先答**：给 `askTimed` 传的是**自己的** `AbortController.signal`，掌机一答就 `abort()`，网页那条等待以 `ASK_ABORTED` 结算，卡片随之消失。
  之所以不能直接调 `userQuestions.answer()`：它只对已进入 `continued`（即等待已返回 `pending`）的调用生效，活动等待期间必然返回 `false`。
- **网页先答**：调掌机的 `hide`。它不抢交互锁，直接打断等待、把 pending 任务标成取消，再关窗退回桌面。

## 已知限制

- 屏幕 320×240：一屏一个问题，选项最多 6 个，长文本会自动折行但放不下太多。
- 掌机等待回答时会**独占键盘**，此时不能在上述玩游戏。
- 掌机离线不影响 DSH 启动（`failOnStartupError: false`），提问自动退化为只在网页进行。
- 提醒音是运行时合成的 1.5 秒三音阶（C5-E5-G5 + C5），改 `ALERT_NOTES` 即可换音型；**改音型要同时改 `ALERT_FILE` 的文件名**，否则设备上缓存的 WAV 不会重建。

## 排查

| 现象 | 原因与做法 |
|---|---|
| 屏幕全黑，但 MCP 调用都成功 | 先看 `/sys/class/backlight/*/brightness` 是不是 0（X 屏保熄灯）。服务里已用 `xset s off -dpms` 关闭，并在每次绘制时唤醒背光；非 root 用户需要 udev 放开 brightness 写权限 |
| 界面更新慢半拍 | `feh` 是轮询重读 PNG，`--reload 1` 会滞后近 1 秒，改成 `0.25` |
| 掌机答完，网页卡片不消失 | 检查 `askTimed` 是否传了自建的 `AbortController.signal`（传 `exec.signal` 不会触发） |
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

---

### English summary

A ClockworkPi GameShell (320×240) turned into a physical terminal for an AI agent:
an MCP server on the device (text, notifications, questions, hardware keys) plus a DSH bundle
that asks the same question on the web UI and on the handheld — whichever side answers first
wins and the other one is dismissed automatically. No cloud account, no subscription.
MIT licensed.
