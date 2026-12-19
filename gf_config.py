# -*- coding: utf-8 -*-
"""
GUILD FARM XANOUAR — configuration layer.

Every runtime knob lives here so the panel, the engine and the installer
all read the same source of truth. No third party dependency is used to
parse the .env file (Termux / proot environments are frequently missing it).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "GUILD FARM XANOUAR"
APP_TAG = "GFX"
VERSION = "1.0.0"

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
for _d in (DATA_DIR, LOG_DIR):
    try:
        _d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

# ─────────────────────────── env ───────────────────────────


def _load_env() -> None:
    """Minimal .env loader (KEY=VALUE, # comments, optional quotes)."""
    for name in (".env", "gf.env"):
        path = BASE_DIR / name
        if not path.exists():
            continue
        try:
            for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
        except Exception:
            continue


_load_env()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
# Comma separated list of numeric telegram ids allowed to use the panel.
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()
}
# Optional: numeric game account id used as the guild leader / inviter.
OWNER_GAME_ID = os.environ.get("OWNER_GAME_ID", "").strip()

# ─────────────────────── runtime limits ───────────────────────

ROSTER_LIMIT = 250            # hard ceiling for one guild roster
DEFAULT_CONCURRENCY = 25      # simultaneous account workers
MAX_CONCURRENCY = 100         # safety ceiling (device / network bound)
DEFAULT_SAMPLE_INTERVAL = 60  # seconds between real point samples
MIN_SAMPLE_INTERVAL = 20
DEFAULT_RETRY_DELAY = 20      # seconds before retrying a failed login
MAX_RETRY_DELAY = 600
LOG_BUFFER = 300
JOIN_TIMEOUT = 90             # seconds a guild join attempt may take

# ───────────────────────── servers ─────────────────────────
# Region presets used when a guild is created. "host" is optional: when it is
# empty the engine uses the address returned by the login response, which is
# always the correct one for that account.
SERVER_PRESETS = {
    "ID": {"label": "Indonesia", "region": "ID", "host": "", "flag": "ID"},
    "SG": {"label": "Singapore", "region": "SG", "host": "", "flag": "SG"},
    "TH": {"label": "Thailand", "region": "TH", "host": "", "flag": "TH"},
    "MY": {"label": "Malaysia", "region": "MY", "host": "", "flag": "MY"},
    "VN": {"label": "Vietnam", "region": "VN", "host": "", "flag": "VN"},
    "PH": {"label": "Philippines", "region": "PH", "host": "", "flag": "PH"},
    "BD": {"label": "Bangladesh", "region": "BD", "host": "", "flag": "BD"},
    "BR": {"label": "Brazil", "region": "BR", "host": "", "flag": "BR"},
    "PK": {"label": "Pakistan", "region": "PK", "host": "", "flag": "PK"},
    "EG": {"label": "Egypt", "region": "EG", "host": "", "flag": "EG"},
    "SA": {"label": "Saudi Arabia", "region": "SA", "host": "", "flag": "SA"},
    "RU": {"label": "Russia", "region": "RU", "host": "", "flag": "RU"},
    "EU": {"label": "Europe", "region": "EU", "host": "", "flag": "EU"},
    "NA": {"label": "North America", "region": "NA", "host": "", "flag": "NA"},
}

# ─────────────────────────── DNS ───────────────────────────
# Used by the /dns screen and by the installer. These are the hosts the
# mobile clients accept in "Private DNS" (Android 9+), because Android
# requires DNS-over-TLS and rejects bare IPs.
DNS_HOSTS = [
    ("dns.google", "Google — DoT, fastest in most regions"),
    ("1dot1dot1dot1.cloudflare-dns.com", "Cloudflare — privacy, stable in Asia"),
    ("dns.cloudflare.com", "Cloudflare — alternate host"),
    ("dns.quad9.net", "Quad9 — blocks malicious domains"),
    ("doh.opendns.com", "OpenDNS — family filter available"),
    ("dns.adguard-dns.com", "AdGuard — blocks ads (may break some CDNs)"),
]

DNS_STEPS_ANDROID = [
    "Open Settings → Network & internet → Private DNS.",
    "Pick \"Private DNS provider hostname\".",
    "Type one host from the list above, e.g. dns.google",
    "Tap Save, then reopen the game (kill it from recents first).",
]

DNS_STEPS_WINDOWS = [
    "Settings → Network & Internet → Wi-Fi → Hardware properties.",
    "Set DNS server assignment to Manual, IPv4 on.",
    "Preferred: 1.1.1.1   Alternate: 8.8.8.8",
    "Run: ipconfig /flushdns",
]

DNS_STEPS_LINUX = [
    "Edit /etc/resolv.conf (or your NetworkManager profile).",
    "nameserver 1.1.1.1",
    "nameserver 8.8.8.8",
    "Then: resolvectl flush-caches (systemd) or restart the network.",
]

DNS_STEPS_TERMUX = [
    "Termux cannot change the system resolver without root.",
    "Install the Android Private DNS setting instead (steps above).",
    "If you do have root: echo 'nameserver 1.1.1.1' > $PREFIX/etc/resolv.conf",
    "proot Ubuntu: echo 'nameserver 1.1.1.1' > /etc/resolv.conf",
]

# ─────────────────────── engine bridge ───────────────────────
# The legacy engine files live next to this module.
ENGINE_FILE = BASE_DIR / "app.py"
WEB_DASHBOARD_PORT = int(os.environ.get("WEB_PORT", "20333"))
ENABLE_WEB_DASHBOARD = os.environ.get("ENABLE_WEB_DASHBOARD", "0") == "1"

IS_WINDOWS = sys.platform == "win32"
IS_TERMUX = "com.termux" in os.environ.get("PREFIX", "") or os.path.exists("/data/data/com.termux")
IS_PROOT = os.path.exists("/proc/self/status") and "proot" in os.environ.get("PROOT_TMP_DIR", "")
