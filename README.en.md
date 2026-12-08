# gameshell-terminal

English · [中文](README.md)

Turns a 2018 ClockworkPi GameShell (320×240) into a physical terminal for an AI agent:
it shows text, pushes notifications, asks questions and reads the hardware buttons. Paired with a
DSH bundle, **every question and approval the agent raises shows up on the web UI and on the handheld
at once — whichever side answers first wins, and the other one is dismissed immediately**.

![question](docs/images/ask.png)
![desktop](docs/images/desktop.png)

---

## What's inside

```
DSH (agent)
  │  MCP over HTTP (POST /mcp, LAN)
  ├──────────────► handheld clockpi_face :8765 ──► 320×240 X window + alert tone
  │
  └── question/approval answerers ──┬──► web card
                                    └──► /api/gameshell/poll ◄── handheld long-poll (any network, first answer wins)
```

| Directory | Contents |
|---|---|
| `device/` | `clockpi_face.py`, the handheld-side service: an MCP server with no third-party dependencies (stdlib `http.server` + Pillow rendering + evdev key reading), run by systemd |
| `bundle/` | The DSH bundle: one install adds two rows — `gameshell-mcp` (MCP client) and `gameshell-terminal` (question and approval mirroring) |
| `docs/images/` | Screenshots |

## Handheld side

Dependencies (mostly preinstalled on the stock GameShell firmware): `python3`, `python3-pil`,
a CJK font (WenQuanYi), `feh`, X11.

```bash
scp -r device/ cpi@<handheld-ip>:/home/cpi/clockpi-face/
ssh cpi@<handheld-ip> 'sudo cp /home/cpi/clockpi-face/clockpi-face.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now clockpi-face'
```

The service listens on `0.0.0.0:8765`, endpoint `POST /mcp` (streamable-http, JSON-RPC).

To receive questions and approvals on the handheld, also do this (the MCP tools work without it):

1. Uncomment `Environment=DSH_URL=https://your-dsh-site` in `clockpi-face.service` (or put it in a systemd drop-in);
2. Write your DSH login cookie (the `dsh_session` value) to `/home/cpi/.dsh-lite-session`.

### Tools

| Tool | Purpose |
|---|---|
| `show(text, title)` | Render a block of text (auto-wrapped), returns `ok` |
| `notify(text, beep)` | Timestamped notification, optionally with the alert tone |
| `ask(question, options, timeout)` | Show a question with options, **returns immediately** with a `task_id`; poll it with `answer` |
| `wait_button(timeout)` | Wait for the next key press, returns the key name |
| `answer(task_id, wait_seconds≤25)` | Fetch the result of `ask`/`wait_button`; `pending` means still waiting |
| `cancel(task_id)` | Cancel a pending task |
| `status()` | IP, battery, memory, uptime, busy flag |
| `hide()` | Close the window, release the keyboard, return to the desktop |

Keys: ↑↓ to move, **A / Start to confirm**, **B to cancel**, **Menu to return to the desktop**.

## Wiring it into DSH

Install `bundle/` into a profile (it ships its own `cordis.patch.yml`, so one install adds both rows):

1. Set `url` in `bundle/cordis.patch.yml` to your handheld's address;
2. Add `"@local/gameshell-terminal": "link:<absolute path to bundle>"` to `dependencies` and
   `@local/gameshell-terminal` to `dsh.profile.bundles` in the profile's `package.json`;
3. Run `pnpm install`, then reload the plugin (or toggle it off/on once in the panel).

You end up with a set of `mcp__gameshell__*` tools, and the agent's questions and approvals are mirrored to the handheld automatically (no special tool call needed).

The default endpoint can also be overridden with an environment variable:
`GAMESHELL_MCP_URL=http://192.168.1.50:8765/mcp`.

## How questions and approvals are mirrored

The plugin sits at the front (`prepend: true`) of the `user-questions/request` and `approval/request`
answerer chains. Each request is queued for the handheld while `next()` forwards it to the web UI.

The handheld is the client: it long-polls `GET /api/gameshell/poll?since=<version>` (held for up to 25 s
when nothing changes) and posts its choice to `POST /api/gameshell/answer {id, choice}`, both behind the
normal DSH login. The connection goes handheld → site, so it works from any network.

- **On the handheld** — questions get an extra "answer on web" option; approvals offer allow once /
  reject / decide on web. Multi-select, free-text or oversized questions only ring and point to the web.
  Unanswered prompts re-pop with the tone every 5 minutes, up to 6 times.
- **Handheld answers first** — the request handed to the web gets the plugin's own `signal`, which is
  aborted; the web wait settles with `ASK_ABORTED` and the card disappears. Answering from outside via
  `userQuestions/answer` does not work: it only applies to questions already `continued`, and approvals
  cannot be answered remotely at all.
- **Web answers first** — the handheld task is cancelled and the window returns to the desktop.
- **No web client online** but the handheld is — only the handheld is waited on.

## Known limitations

- 320×240: one question at a time, at most 6 options; long text wraps but there is not much room.
- The handheld holds the keyboard exclusively while it waits for an answer, so you cannot play games on it at that moment.
- A missing handheld does not block DSH startup (`failOnStartupError: false`); questions degrade to web-only, and unanswered ones still reach the handheld once it comes back.
- The `mcp__gameshell__*` tools (show / notify …) are pushed from the DSH host to port 8765 and only work on the LAN; question/approval mirroring does not have this limit.
- When the login cookie expires the handheld stops receiving prompts (the log says the cookie is invalid); write a fresh cookie.
- The alert tone uses the ALSA default device; when PulseAudio runs on the handheld it picks the output (e.g. a connected Bluetooth headset). The service must be able to reach cpi's PulseAudio — add `Environment=XDG_RUNTIME_DIR=/run/user/1000` in a drop-in.
- The alert tone is a 1.5 s three-note chime (C5–E5–G5 + C5) synthesised at runtime. Changing `ALERT_NOTES`
  also requires changing the `ALERT_FILE` name, otherwise the cached WAV on the device is never rebuilt.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Screen is black but every MCP call succeeds | Check `/sys/class/backlight/*/brightness` first — it is often `0` because the X screensaver blanked the panel. The service disables that with `xset s off -dpms` and re-wakes the backlight on every draw; a non-root user needs udev to allow writing `brightness` |
| UI updates lag by about a second | `feh` polls the PNG; `--reload 1` adds up to 1 s of latency, use `0.25` |
| Handheld gets no questions / approvals | Check `journalctl -u clockpi-face`: "未配对" = cookie file missing; "cookie 失效" = cookie expired, write a new one; `remote poll failed` = the handheld cannot reach `DSH_URL` |
| Captured frames have wrong colours | In the `xwd` header `red_mask=0xFF0000` with `byte_order=0`, so pixels are stored as **[B,G,R,X]**; read the three planes and interleave them |
| Service runs but nothing is on screen | The service waits until the desktop X session is ready; verify `DISPLAY=:0` and `XAUTHORITY` are accessible |

## Layout

```
bundle/                 DSH bundle (package.json / cordis.patch.yml / index.js / locale / docs)
device/clockpi_face.py  handheld MCP service
device/test_face.py     9 unit tests (python3 -m unittest -v test_face)
docs/images/            screenshots
```

## License

MIT — see [LICENSE](LICENSE).
