# X2QQ

**Automatically forward new posts from X (Twitter) to QQ groups or direct messages.**

Runs entirely on your own machine — no Docker, no server. It scrapes through your browser's login cookies, so there is **no X API fee**.

[中文说明](README.md) · [MIT License](LICENSE)

---

## Features

- Polls the X timeline of chosen accounts and pushes only **new posts** (no backfill of history)
- Message format: author + Beijing time + original text + optional translation + original link + images
- **Per-recipient subscriptions**: each recipient (private chat or group) has its own list of accounts
- Video posts are downloaded at the highest quality and sent as a separate message; oversized videos are downscaled, or fall back to a link
- Quoted tweets are rendered as `> Quoted @author: …` with up to 3 images from the quoted post
- Resumable state (`state.db`): restarts, network drops and sleep never cause duplicates or old-post floods
- Silent auto-start on boot; cookie expiry, gallery-dl breakage and rate limits only alert the **test account**, never the groups
- Translation can be toggled on/off at runtime (takes effect on the next poll, no restart)
- **Watchdog**: a scheduled task checks every minute and revives the monitor if it dies
- **QQ commands** (optional): `/status`, `/translate on|off` — requires event reporting from the protocol side

> **You must provide your own translation model**: local Ollama, any OpenAI-compatible endpoint, or LibreTranslate. No model and no API key are bundled.
>
> **No QQ bot framework is bundled.** The "protocol side" means any QQ bot software implementing **OneBot 11** (e.g. SnowLuma, NapCat, LLBot). They are third-party software; follow their own setup instructions.

---

## Requirements

| # | Need | Notes |
|---|---|---|
| 1 | Windows 10/11 + Python 3.10+ | Tick `Add python.exe to PATH` during setup |
| 2 | An OneBot 11 protocol side | SnowLuma / NapCat / LLBot, etc. Log in with a spare QQ account and enable its HTTP server (default `http://127.0.0.1:3000`) |
| 3 | A browser logged into X | To copy `auth_token` and `ct0` |
| 4 | Two QQ accounts | One acts as the bot, one receives messages (or use a group) |

### Getting the X cookies

1. Log in at [x.com](https://x.com)
2. Press `F12` → **Application** → **Cookies** → `https://x.com`
3. Copy the values of **`auth_token`** and **`ct0`**

> These cookies are your login session. Changing your password, logging out, or clearing browser data invalidates them. Using a spare X account is recommended.

---

## Quick start

### Option 1: manual (three steps)

Put the folder in an **ASCII-only path** (e.g. `D:\X2QQBot`) and double-click in order:

```text
1) 1_安装依赖.bat    install httpx + gallery-dl
2) 2_配置向导.bat    interactive config wizard -> config.json
3) 3_试运行.bat      run in foreground once to verify scraping
```

Once it works, double-click `4_设置开机自启.bat` to enable auto-start.
Stop with `停止监控.bat`; remove auto-start with `5_取消开机自启.bat`.

> The repository does not include `config.json` (it holds your cookies and is ignored by `.gitignore`).
> Copy `config.example.json` to `config.json`, or let the wizard create it.

### Option 2: let an AI agent do it

Paste the whole block below into a terminal-capable AI agent (Claude Code, Codex, Cursor, DeepSeek Harness, …):

```text
Set up X2QQ on this machine — a self-hosted Python service that forwards new X (Twitter) posts to QQ groups / direct messages.

Code location: <replace with the folder you extracted, e.g. D:\X2QQBot>
Requirements: Windows 10/11 + Python 3.10+; x.com must be reachable (use a local proxy if needed)

Work through these steps in order, report briefly after each one, and diagnose errors before continuing:

1. python -m pip install -r requirements.txt
2. copy config.example.json config.json
3. Ask me for the following and write them only into the local config.json (never print them in chat):
   - X auth_token and ct0 (log in at x.com -> F12 -> Application -> Cookies -> https://x.com)
   - the protocol side (OneBot 11, e.g. SnowLuma / NapCat): HTTP URL and access token
   - the QQ number / group number that should receive the posts
   - local proxy URL, if x.com is not directly reachable
4. Run python healthcheck.py --check-x and fix whatever it reports
   (cookie 401 / protocol-side 401 / proxy unreachable)
5. When everything is green: wscript start_boot.vbs
6. Finally tell me: how to verify it is running (last line of monitor.log), how to stop it
   (停止监控.bat), and how to add accounts (edit "targets" in config.json, then restart)

Constraints: do not commit config.json / state.db / monitor.log; back up config before editing
(to _backup/); do not modify any .py files.
```

---

## Per-recipient subscriptions

`targets` in `config.json` is an array; each element is **one recipient plus the accounts it subscribes to**:

| Field | Meaning |
|---|---|
| `type` | `private` (direct message) or `group` |
| `id` | QQ number or group number |
| `usernames` | X accounts to follow (without `@`) |
| `exclude_retweets` / `exclude_replies` | Optional, overrides the defaults for this recipient |
| `note` / `test_only` | Optional note and "test account" flag |

Example (4 recipients, 3 accounts):

```json
"targets": [
  {
    "type": "private",
    "id": 123456789,
    "note": "my main account (test account)",
    "test_only": true,
    "usernames": ["OpenAI"]
  },
  {
    "type": "private",
    "id": 987654321,
    "usernames": ["OpenAI", "elonmusk"]
  },
  {
    "type": "group",
    "id": 100000001,
    "usernames": ["OpenAI"]
  },
  {
    "type": "group",
    "id": 100000002,
    "note": "ACG group: everything",
    "usernames": ["OpenAI", "elonmusk", "NASA"]
  }
]
```

- `OpenAI` reaches 4 recipients, `elonmusk` reaches 2, `NASA` only the last group
- Scraping is **deduplicated per account**: adding recipients increases deliveries, not requests
- Changing `targets` requires a restart; new recipients must be added as bot friends / group members first

---

## Files

| File | Purpose |
|---|---|
| `1_安装依赖.bat` … `5_取消开机自启.bat`, `停止监控.bat` | One-click scripts (install / wizard / test / auto-start) |
| `x_to_qq_monitor.py` | Main program: scraping, filtering, translation, dedup, delivery |
| `x_cookie_source.py` | Cookie scraping layer (drives gallery-dl, normalizes fields) |
| `translator.py` | Translation adapter (Ollama / OpenAI-compatible / LibreTranslate) |
| `healthcheck.py` | Deployment check (`--check-x` actually fetches one account) |
| `x_cookie_check.py` | Cookie-only check |
| `test_push.py` | Test push to the test account only (`--dry-run` prints without sending) |
| `translate_toggle.py` | Translation hot switch (`on` / `off` / `status`) |
| `config.example.json` | Config template (`config.json` is generated by the wizard or copied manually) |
| `start_boot.vbs` / `start_hidden.vbs` | Boot launcher / silent launcher |
| `create_autostart.ps1` | Used by scripts 4/5 to add or remove the startup entry |
| `watchdog.py` | Watchdog: checks the monitor process and restarts it if dead (run every minute by a scheduled task) |
| `command_server.py` | QQ command service: receives OneBot event reports, handles `/status` and `/translate` |
| `6_安装看门狗.bat` / `7_卸载看门狗.bat` | Install / remove the per-minute watchdog task |

Generated at runtime: `monitor.log` (rotated at 5 MB), `state.db` (baselines and delivery ledger), `boot.log`.

---

## How it works

```
Browser cookies (auth_token + ct0)
        ↓
gallery-dl — keeps the X web queryId and x-client-transaction-id up to date
        ↓  originals-only timeline (retweets/replies excluded by design)
x_cookie_source.py — normalizes into the same shape as X API v2
        ↓
x_to_qq_monitor.py — filtering / translation / dedup / delivery
        ↓  OneBot 11 HTTP
protocol side (e.g. SnowLuma) → QQ
```

- **Why gallery-dl**: X's web API needs a dynamic `transaction-id` and its queryId changes with every frontend release. gallery-dl tracks both, so `pip install -U gallery-dl` keeps it alive without reimplementing the reverse engineering.
- **Request volume**: 2 requests per account per poll (resolve numeric id + fetch timeline). Measured timeline quota is about **250 requests / 15 min**; 5 accounts at a 60 s interval use roughly 30%. Fetching runs **4 in parallel** (`collect_concurrency`), so 11 accounts take about 8 s per round — with a 60 s poll interval that drifts ±15% (`poll_jitter_ratio`), end-to-end latency averages ~35 s.
- **Rate limits and self-healing**: HTTP 429 triggers exponential backoff; a real gallery-dl breakage (404) first checks whether the proxy is reachable, then upgrades the package and restarts once — only if the version actually changed.

---

### Coexisting with other Ollama projects

If the same `sakura` model is also used by another project (e.g. local simultaneous interpretation),
unloading at the end of a round can kick it out from under them — their next request has to reload (2–3 s).
So before unloading we check `expires_at` in `/api/ps`: if the remaining lifetime is clearly longer than
our own `keep_alive` (+60 s), another client has just used the model with a longer keep-alive, and
**we skip unloading for that round**.

```json
"translate": {
  "respect_other_clients": true
}
```

> Set it to `false` to restore "always unload" — suitable when VRAM is tight and nothing else shares the model.

---

## Testing and operations

```powershell
python healthcheck.py --check-x      # full check (fetches a real account)
python x_cookie_check.py --dump 2     # cookie-only check, prints latest posts
python test_push.py --dry-run         # build messages but only print them
python test_push.py                   # send to the "test account" only
python translate_toggle.py off        # disable translation (hot, next poll)
python translate_toggle.py status     # show translation switch
```

The "test account" is the recipient marked `"test_only": true` — typically the bot owner's own QQ account. Test pushes and failure alerts only go there.

---

## Watchdog (auto-restart)

If the monitor process dies (proxy hiccup, dependency upgrade, etc.), the watchdog revives it within a minute.

```text
Install: 6_安装看门狗.bat   registers the scheduled task "X2QQ Watchdog", runs every minute
Remove:  7_卸载看门狗.bat
Log:     watchdog.log (only records "found dead → restarted"; silent when healthy)
```

- The watchdog is a **one-shot script** invoked by the scheduler every minute — it does not stay resident, so it cannot become a single point of failure
- When the command service is enabled, `command_server.py` is watched too
- Trigger manually: `schtasks /Run /TN "X2QQ Watchdog"`

## QQ commands (optional)

Once configured, you can send commands to the bot from QQ (only the accounts in `command.admins` are answered):

| Command | Effect |
|---|---|
| `/状态` | Is the monitor running, pending count, translation switch, subscription count |
| `/翻译 开` | enable translation (next poll) |
| `/翻译 关` | disable translation |
| `/帮助` | list commands |

**Setup**:

1. Fill in the admin QQ number in `config.json`:

```json
"command": {
  "enable": true,
  "host": "127.0.0.1",
  "port": 3010,
  "admins": [123456789],
  "reply_group": false,
  "allow_group_commands": false
}
```

2. Start the command service: `pythonw command_server.py` (or let the watchdog pick it up)
3. In your OneBot 11 protocol side, add an **HTTP report / HTTP client** pointing to `http://127.0.0.1:3010/event`
   (SnowLuma: WebUI → OneBot config → HTTP clients/report → add)
4. Send `/状态` to the bot in a direct message to verify

> - **Only QQ numbers in `admins` are answered** (normally the bot owner's own account, i.e. the test account); everyone else is silently ignored
> - **Group messages are ignored entirely by default** (`allow_group_commands: false`), so nobody in a large group can change the config; set it to true only if you really want group commands
> - With `reply_group: false`, group commands are answered in a private message
> - The command service binds to `127.0.0.1` only — never expose it on `0.0.0.0`

---

## FAQ

**Cookie expired / 403 while scraping?** Log in to x.com again and copy fresh `auth_token` and `ct0`; make sure the proxy can reach x.com.

**404 / gallery-dl error in the log?** Tell the two apart: `unable to connect to X (proxy or network)` means the proxy is down; a real `404: Not Found` means gallery-dl is outdated — the service upgrades it automatically and restarts once if the version changed.

**Port 3000 of the protocol side is unreachable?** The protocol side is not running, or its OneBot HTTP server is disabled.

**A post has no translation?** Run `python translate_toggle.py status` first. If enabled, check the log: `translation request failed` (model/service issue), `year mismatch in translation` (falls back to the original text after retries), or `translation looks repetitive/truncated` (quality guard rejected it).

**Why do video posts arrive as two messages?** OneBot protocol sides generally require the `video` segment to be the only segment in a message, so the text comes first and the video follows.

**Nothing started after boot?** Check `boot.log`; if it is empty, the startup entry was not created — run `4_设置开机自启.bat` again.

---

## Security and compliance

- `config.json` contains your X cookies (equivalent to your account) and the protocol-side token — **never share or commit it**
- `state.db` and `monitor.log` contain usage history; clean them before sharing
- Use a spare QQ account as the bot; never expose the protocol-side HTTP API on `0.0.0.0` without a token
- Scraping X content must comply with X's Terms of Service; this project is for personal notifications only, not bulk scraping or commercial redistribution

---

## License

[MIT](LICENSE) © 2026 Sactions
