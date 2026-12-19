# GUILD FARM XANOUAR

Telegram control panel + farm engine for a guild roster of up to **250 accounts**.
Everything is driven from the bot: add the guild, choose the server, load accounts,
launch a join wave, watch real points grow.

```
GUILD FARM XANOUAR
├── run.py                 one-file installer + launcher (Windows / Linux / Termux / proot)
├── gf_bot.py              Telegram panel (English, multi-blockquote messages)
├── gf_engine.py           worker pool, retries, real point sampling
├── gf_guild.py            guild registry, server binding, join strategies
├── gf_store.py            atomic persistence (accounts / guilds / settings / counters)
├── gf_config.py           settings, server presets, DNS hosts
├── app.py                 legacy game engine (login, packets, matches) — patched
├── dashboard_server.py    optional web dashboard used by app.py
├── main.py                legacy standalone variant (kept for reference)
├── message_ids.py         packet id map
├── RbcTeam_pb2.py …       protobuf definitions
├── requirements.txt
└── data/                  created at runtime (never delete while the bot runs)
    ├── accounts.json
    ├── guilds.json
    ├── settings.json
    └── state.json
```

---

## 1. Quick start

### Windows
```bat
py run.py
```
If `py` is not found, install Python 3.11+ from python.org and tick
*Add python.exe to PATH*.

### Linux (Ubuntu / Debian / Arch)
```bash
python3 run.py
```

### Termux (Android, no root)
```bash
pkg update && pkg install python -y
python run.py
```

### proot-distro Ubuntu inside Termux
```bash
proot-distro login ubuntu
apt update && apt install python3 python3-pip -y
python3 run.py
```

`run.py` does four things and nothing else:

1. picks the best Python ≥ 3.9 already installed (it never downloads a Python it
   does not need);
2. installs only the packages that are missing from `requirements.txt`
   (pypi.org first, mirror as fallback);
3. checks DNS reachability for the login endpoints;
4. asks for the bot token once, saves it to `.env`, and starts the panel.

Other modes:

```bash
python run.py --install-only   # dependencies only
python run.py --check          # diagnose python + packages + DNS
python run.py --dns            # print the DNS guide for this platform
```

---

## 2. DNS setup (do this first if logins time out)

Android accepts **hostnames** in Private DNS, not IP addresses.

| Host | Note |
|---|---|
| `dns.google` | Google, DoT, fastest in most regions |
| `1dot1dot1dot1.cloudflare-dns.com` | Cloudflare, stable in Asia |
| `dns.cloudflare.com` | Cloudflare alternate |
| `dns.quad9.net` | Quad9, blocks malicious domains |
| `dns.adguard-dns.com` | AdGuard, blocks ads (may break some CDNs) |

**Android**
1. Settings → Network & internet → **Private DNS**
2. Choose **Private DNS provider hostname**
3. Enter `dns.google`
4. Save, then kill the app from recents and reopen it

**Windows**
1. Settings → Network & Internet → Wi-Fi → Hardware properties
2. DNS server assignment → **Manual** → IPv4 on
3. Preferred `1.1.1.1`, Alternate `8.8.8.8`
4. `ipconfig /flushdns`

**Linux**
```bash
echo 'nameserver 1.1.1.1' | sudo tee /etc/resolv.conf
sudo resolvectl flush-caches     # if systemd-resolved is in use
```

**proot Ubuntu**
```bash
echo 'nameserver 1.1.1.1' > /etc/resolv.conf
```

The same guide is available inside the bot: **/dns**.

---

## 3. Panel walkthrough

### 3.1 Link the guild
`/start` → **Guilds** → **Add guild**

| Step | What you send |
|---|---|
| 1/4 | guild name (as it appears in game) |
| 2/4 | server — pick from the inline list (ID, SG, TH, MY, VN, PH, BD, BR, PK, EG, SA, RU, EU, NA) |
| 3/4 | numeric guild ID |
| 4/5 | join mode — `squad` (recommended) or `packet` (advanced) |
| 5/5 | guild tag, or `-` to skip |

The guild becomes the **active target**. One guild = one server. The engine always
uses the endpoint returned by that account's login response; the server preset
only decides the region used for matchmaking and squad packets.

### 3.2 Load the roster
**Accounts** → **Add accounts**, paste one per line:

```
123456789:password123
987654321:password456
token:eyJhbGciOi...
```

* numeric `UID:PASSWORD` = guest account
* `token:` prefix = access token instead of credentials
* up to 250 lines per paste, duplicates are merged, never duplicated

### 3.3 Join wave
**Guilds** → open the guild → **Join wave** → pick 50 / 100 / 250 / all.

The wave runs inside the worker pool, so only *N* accounts connect at the same
time (`Workers` → 10 / 25 / 50 / 100). Nothing is launched all at once, which is
what keeps the device and the login endpoint alive.

### 3.4 Farm and watch points
Each connected account runs matches. Every `sample_interval` seconds the engine
reads the **real** profile (level, exp, matches) through `GetLoginData` and stores
the delta:

```
points_gained = current_exp - baseline_exp
```

`Statistics` shows the total and the top farmers. No number in the panel is
generated locally — if the server does not answer, the account goes to `ERROR`
with the real message.

### 3.5 Start / stop
* `Workers → Start all` / `Stop all`
* per account: `Accounts → open → Start / Stop / Enable / Disable / Delete`
* commands: `/startall`, `/stopall`

**Autostart is disabled on purpose.** After any restart, every account is `IDLE`
until you press Start. This is the behaviour requested for the panel and it is
written in the home screen so it is never a surprise.

---

## 4. Join strategies (read this before expecting 250 guild members)

| Mode | What it does | Status |
|---|---|---|
| `squad` | Uses the packets that exist in this source: `create_team`, `invite_player_in_team`, `accept_team_invite`, `ready_for_game`. Account connects, leader invites, account auto-accepts. | **Verified** — it is the flow `app.py` already runs |
| `packet` | Sends your own captured **clan join** frame right after the socket is up. Placeholders: `{uid}`, `{guild_id}`, `{ts}`, `{hex_uid}`, `{hex_guild}`, `{token}`. | **Needs your template** |

Why: Free Fire's *clan* (guild) join opcode is **not** part of this source. The
engine knows squads, not clans. Rather than inventing bytes and shipping a button
that silently fails, `packet` mode accepts a hex template captured from your own
client:

```
08 01 12 08 {hex_uid} 1a 08 {hex_guild}
```

The panel substitutes the placeholders, encrypts the frame with that account's
AES key/IV and writes it on the live socket. If the template is empty, the panel
refuses the mode with a clear message instead of pretending.

A squad holds 4–6 players; a guild holds 250. So:
* **250 accounts farming points → works today** (roster + pool + real sampling).
* **250 accounts inside the clan → needs the clan join template**, because that
  opcode is not in this codebase.

---

## 5. Configuration

`.env` (created by `run.py`):

```ini
BOT_TOKEN=123456:ABC...
ADMIN_IDS=8249591917          # comma separated; empty = anyone can open the panel
OWNER_GAME_ID=                # optional guild leader / inviter id
TEAM_MODE=0                   # 0 = solo farming (recommended for big rosters)
AUTOSTART_ACCOUNTS=0          # keep 0
```

Runtime knobs live in `data/settings.json` and are edited from **Settings** /
**Workers**:

| Key | Default | Meaning |
|---|---|---|
| `concurrency` | 25 | simultaneous account workers (max 100) |
| `sample_interval` | 60 | seconds between real point samples (min 20) |

---

## 6. Data, backup, reset

* every write is atomic (`tmp → fsync → replace`) and keeps a `.bak`
* a corrupt `accounts.json` is restored from `.bak` automatically
* backup = copy the `data/` folder
* full reset = stop the bot, delete `data/`, start again

Accounts imported from a legacy `accounts.json` (the old `[{uid,password}]`
format) are added **disabled** — enable them from the panel when you want them.

---

## 7. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Bot does not answer at all | wrong token, or two copies of the bot running (Telegram returns `409 Conflict`). Kill the other instance. |
| `getUpdates` conflict | a webhook is still set. Open `https://api.telegram.org/bot<TOKEN>/deleteWebhook` once. |
| All logins time out | fix DNS first (`/dns`), then retry. |
| `Engine not loadable` | `pip install -r requirements.txt` (or `python run.py --install-only`). |
| Account goes `ERROR` right after login | the game rejected the credentials; the panel shows the real reason in the account screen. |
| `packet` mode refuses to start | no join template configured — see section 4. |
| Points stay at 0 | the profile sampler cannot read `GetLoginData` for that account; check the log screen. |

---

## 8. Notes and limits

* One device = one uplink. 250 accounts are *orchestrated*, not magically given
  250 network paths; keep the concurrency realistic for the machine running it.
* The legacy web dashboard (`dashboard_server.py`) is optional and only starts
  when `ENABLE_WEB_DASHBOARD=1`; the Telegram panel is the primary interface.
* Guest accounts are rate limited by the game. Waves spread the logins; a mass
  instant login will be rejected by the server, not by this code.
* Rotate the bot token if this folder is ever pushed to a public repository.

---

## 9. What changed versus the uploaded source

| Problem in the old project | Fix |
|---|---|
| No Telegram bot at all | full panel in `gf_bot.py` |
| Accounts disappeared after a restart | `gf_store.py` — atomic writes, `.bak` recovery, migration |
| Accounts auto-started on every boot | autostart removed; everything loads as `IDLE` |
| Account state lived only in RAM | persisted per account (status, points, errors, guild) |
| 4-player squad logic used as if it were a guild | guild registry + roster + wave, squad kept as one join strategy |
| No concurrency control | worker pool with a real semaphore |
| Points were guessed | real profile sampling, exp delta |
| No server selection | server presets bound to each guild |
| Panels scattered across files | one panel, one state store, one entry point |
