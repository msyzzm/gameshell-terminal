# gameshell-terminal

English · [中文](README.md)

Turns a 2018 ClockworkPi GameShell (320×240) into a physical terminal for DSH:
**every question and approval the agent raises shows up on the web UI and on the handheld at once —
whichever side answers first wins, and the other one is dismissed immediately**.
The handheld plays an alert tone when a prompt arrives; **while playing a game, press R2 to pause it
and open the prompt page**, and the game resumes once you answer.

![question](docs/images/ask.png)
![desktop](docs/images/desktop.png)

---

## Components

```
DSH (agent)
  └── question/approval responder chain ──┬──► web UI card
                                          └──► /api/gameshell/poll ◄── handheld long-poll (any network, first answer wins)
                                                                          │
                                         dsh_hotkey.py (daemon): alert on new prompts; R2 → pause foreground app
                                                                          └──► dsh_sessions.py prompt page / session browser
```

| Path | Contents |
|---|---|
| `bundle/` | DSH bundle `gameshell-terminal`: publishes questions and approvals at `/api/gameshell/poll` and takes answers at `/api/gameshell/answer` |
| `device/dsh_hotkey.py` | Handheld daemon (python2 + Xlib): long-poll alert, global R2 hotkey, pause/resume the game; run by systemd |
| `device/dsh_sessions.py` | Handheld pygame app: prompt page + DSH session browser (messages, images, new session, optional voice) |
| `device/dsh_workspaces.py` | Lists workspaces when creating a session (python3 + `websocket-client`, `certifi`) |
| `docs/images/` | Screenshots |

## Handheld side

Dependencies (mostly preinstalled on the stock GameShell OS): python2 `pygame` and `python-xlib`, `xdotool`, `aplay`, the WenQuanYi font, X11.
Creating sessions also needs python3 (default path `/opt/python3.11/bin/python3.11`) with `websocket-client` and `certifi`.

```bash
scp -r device/ cpi@<handheld-ip>:/home/cpi/dsh-lite/
ssh cpi@<handheld-ip> 'sudo cp /home/cpi/dsh-lite/dsh-hotkey.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now dsh-hotkey'
```

Then:

1. Set `DSH_URL` in `dsh-hotkey.service` to your DSH site, and change the default `BASE_URL` in `dsh_sessions.py` and `dsh_workspaces.py` too (the launcher menu does not pass that environment variable);
2. Write your DSH login cookie (the value of `dsh_session`) to `/home/cpi/.dsh-lite-session` (mode 0600).

### Buttons

| Where | Buttons |
|---|---|
| Anywhere (game, desktop) | **R2**: pause the foreground app and open the prompt page; with nothing pending it opens the session list |
| Prompt page | ↑↓ choose, **A / Start confirm**, ←→ page a long question, **B close** (the prompt stays and can still be answered on the web) |
| Session list | A open, Y new session, Start refresh (opens pending prompts first), B quit |
| Session page | ↑↓ scroll, L1 load earlier, Select jump to latest, X view images, hold Y to talk (optional), B back |

R2 is taken with a passive grab on the X root window, so neither the desktop nor games see it. RetroArch with the `udev` input driver reads the keyboard directly and bypasses X: set `input_player1_r2 = "nul"` in `retroarch.cfg` (quit RetroArch first — it rewrites the config on exit).

## Hooking into DSH

Install `bundle/` into your profile:

1. Add `"@local/gameshell-terminal": "link:<absolute bundle path>"` to `dependencies` in `package.json`, and `@local/gameshell-terminal` to `dsh.profile.bundles`;
2. `pnpm install`, then reload plugins (or disable → enable once in the panel).

From then on the agent's questions and approvals are mirrored to the handheld automatically (no special tool call needed).

## How question and approval mirroring works

The bundle hooks `user-questions/request` and `approval/request` with `prepend: true`, at the front of both responder chains. Each request is put on the handheld's pending list and also passed on with `next()` to the web UI.

The handheld is the client: `dsh_hotkey.py` long-polls `GET /api/gameshell/poll?since=<version>` (held up to 25 s when nothing changed) only to play the alert; the prompt page fetches the list immediately with `since=-1` and answers with `POST /api/gameshell/answer {id, choice}`. Both endpoints sit behind the normal DSH login. The connection goes handheld → site, so it works at home and away.

- **On the handheld**: a question shows its text and options, and you can also hold Y to answer by voice (the recognised text goes back as the "Other" answer, so free-text and over-limit questions work too); an approval shows "允许一次 / 拒绝" (allow once / reject). Multi-select questions only point you to the web.
- **Handheld answers first**: the `signal` of the request handed to the web is swapped for the bundle's own and `abort()`ed; the web wait settles with `ASK_ABORTED` and the card is dismissed.
  `userQuestions/answer` can't be called from outside: it only works for questions already `continued`, and approvals can't be answered remotely at all.
- **Web answers first**: within 3 s the prompt page notices and moves to the next prompt; when it was opened from a game and nothing is left, it exits and the game resumes.
- **No web client online** but the handheld is: wait for the handheld only.

## Known limitations

- 320×240 screen: one question per screen, at most 6 options; long text pages with ←→.
- A new prompt plays the alert once, with no repeats; the handheld never hands a prompt to the web on its own.
- R2 is given up: games that use R2 (PS1, N64…) lose that button. Change `HOTKEY` in `dsh_hotkey.py` to pick another key.
- Pausing sends `SIGSTOP` to the foreground window's process; a process left paused by a crashed daemon is resumed on the next start (tracked in `/tmp/dsh-hotkey.paused`).
- Once the paired cookie expires the handheld stops receiving prompts (the log says "cookie 失效"); write a new cookie.
- The alert `device/alert.wav` is a 1.5 s arpeggio (C5-E5-G5 + C5) played through the ALSA default device: with PulseAudio running it picks the output (e.g. a connected Bluetooth headset), which is why the unit sets `XDG_RUNTIME_DIR=/run/user/1000`.
- Voice input (hold Y on a session page) depends on a recorder module and speech-recognition script that are not in this repo; without them it is hidden.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Screen is black when a prompt arrives | X screensaver blanked it. The daemon runs `xset s off -dpms` at start, and restarts along with X |
| R2 does nothing | `journalctl -u dsh-hotkey`: look for `ready: hotkey keycode …`; without X the service retries every 5 s |
| Pressing R2 also does something in the game | The game reads evdev directly (e.g. RetroArch `udev` driver); unbind that key in the game's config |
| Handheld gets no questions / approvals | `journalctl -u dsh-hotkey`: `poll auth` = cookie missing or expired; `poll failed` = cannot reach `DSH_URL` |
| Game comes back as a 1×1 window or a loading image | Fullscreen SDL2 apps minimize on focus loss. Launch games with `SDL_VIDEO_MINIMIZE_ON_FOCUS_LOSS=0`; the daemon also resizes the window back to 320×240 |

## Layout

```
bundle/                    DSH bundle (package.json / cordis.patch.yml / index.js / locale / docs)
device/dsh_hotkey.py       handheld daemon: alert + R2 hotkey
device/dsh-hotkey.service  systemd unit
device/dsh_sessions.py     prompt page + session browser
device/dsh_workspaces.py   workspace list for new sessions
device/alert.wav           alert tone
docs/images/               screenshots
```

## License

MIT, see [LICENSE](LICENSE).
