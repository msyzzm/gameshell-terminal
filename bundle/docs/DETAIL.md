# 掌机终端

一个 bundle 同时装两样东西，装上就可用，不用分别装：

1. **gameshell MCP 服务器**（`mcp__gameshell__*`）：`show` 显示文字、`notify` 通知并响铃、`ask` 弹选项、`wait_button` 等按键、`status` 查状态、`hide` 收窗、`answer`/`cancel` 取结果。
2. **`dual_ask` 工具**：同一个问题与选项同时出现在 DSH 网页和掌机屏幕上，哪边先回答，另一边自动收起。

设备与端点：`<掌机IP>:8765/mcp`（改 `cordis.patch.yml` 里的 url，或用 `GAMESHELL_MCP_URL`、`gameshell_url` 覆盖）。设备端服务是 `clockpi-face`，屏幕上是一个 320×240 的 X 全屏窗口。

## 用法

```
dual_ask(question, options, timeout)   # 双端提问
mcp__gameshell__notify(text, beep)     # 单向通知 / 提醒音
mcp__gameshell__show(text, title)      # 只显示一段文字
```

掌机操作：上下方向键移动，A 或 Start 确认，B 取消，Menu 返回桌面。问题出现时会播放约 1.5 秒的提示音（三音阶 + 收尾）。

## 返回值

`{ answer, selected, custom, source, cancelled, pending, webClosed }`

- `source`：`web` 或 `gameshell`，标明哪一边回答的。
- `cancelled`：掌机上按了 B。
- `pending`：两边都超时仍未回答。
- `webClosed`：掌机先答时，网页卡片是否被撤销（`true` = 我们的 abort 生效，那条等待以 `ASK_ABORTED` 结算）。

## 为什么掌机先答也能收掉网页卡片

网页卡片由 `askTimed` 那条 Remote 等待驱动，而 DSH 没有「撤回问题」的接口：`userQuestions.answer` 只对已进入 `continued`（请求已返回 pending）的调用生效，活动等待期间必然返回 `false`。所以掌机答完时，唯一能让卡片消失的办法是**撤掉我们自己的等待**——给 `askTimed` 传一个本地 `AbortController.signal`，掌机一答就 `abort()`。

反过来（网页先答）走的是 `mcp__gameshell__hide`：它不抢交互锁，直接打断等待、取消 pending 任务并关窗，掌机随即退回桌面。

## 已知限制

- 掌机端一次只显示一个问题，选项最多 6 个（320×240 硬件限制）。
- 掌机不可达时自动退化为只在网页提问（MCP 行带 `failOnStartupError: false`，设备离线不影响 DSH 启动）。
- 掌机等待期间会独占键盘，此时不能在该设备上玩游戏。
- 本插件里的 MCP 行由 bundle 自带，**不出现在 CC Switch 的 MCP 列表里**；要在 CC Switch 里管理它，就得把这条 MCP 拆出去单独交给 CC Switch（那样 DSH 插件列表里只剩 `dual_ask`）。

