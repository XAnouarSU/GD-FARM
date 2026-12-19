#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GUILD FARM XANOUAR — one file installer + launcher.

Works on:
  * Windows 10/11 (cmd, PowerShell)
  * Linux (Debian/Ubuntu/Arch/Fedora)
  * Termux (Android, no root)
  * proot-distro Ubuntu / Debian inside Termux

What it does, in order:
  1. Finds the best Python available (>= 3.9). It never downloads a Python it
     does not need: if the interpreter running this file is already 3.9+ it is
     used directly.
  2. Looks for requirements.txt next to this file and installs only the
     packages that are actually missing.
  3. Checks DNS reachability for the login endpoints and prints the DNS setup
     steps for the current platform.
  4. Asks for the bot token (or reads it from .env / BOT_TOKEN) and starts the
     Telegram panel.

Usage:
  python run.py                # install + start
  python run.py --install-only # only install dependencies
  python run.py --check        # diagnose environment + DNS, change nothing
  python run.py --dns          # print the DNS guide
"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
REQUIREMENTS = BASE / "requirements.txt"
ENV_FILE = BASE / ".env"
BOT_SCRIPT = BASE / "gf_bot.py"
MIN_PY = (3, 9)

# import name -> pip requirement
PACKAGES = [
    ("httpx", "httpx"),
    ("Crypto", "pycryptodome"),
    ("google_play_scraper", "google-play-scraper"),
    ("protobuf_decoder", "protobuf-decoder"),
    ("google.protobuf", "protobuf"),
    ("requests", "requests"),
    ("aiohttp", "aiohttp"),
]

MIRRORS = [
    "https://pypi.org/simple",
    "https://pypi.tuna.tsinghua.edu.cn/simple",
]

DNS_HOSTS = [
    "dns.google",
    "1dot1dot1dot1.cloudflare-dns.com",
    "dns.cloudflare.com",
    "dns.quad9.net",
]

LOGIN_HOSTS = ["100067.connect.garena.com", "dns.google"]

C_GREEN = "\033[92m"
C_RED = "\033[91m"
C_YELLOW = "\033[93m"
C_CYAN = "\033[96m"
C_END = "\033[0m"


def color(text: str, code: str) -> str:
    if os.name == "nt" and not os.environ.get("WT_SESSION"):
        return text
    return f"{code}{text}{C_END}"


def say(text: str, code: str = C_CYAN) -> None:
    print(color(text, code), flush=True)


def ok(text: str) -> None:
    say(f"[OK]   {text}", C_GREEN)


def warn(text: str) -> None:
    say(f"[WARN] {text}", C_YELLOW)


def fail(text: str) -> None:
    say(f"[FAIL] {text}", C_RED)


def banner() -> None:
    say("=" * 62)
    say("  GUILD FARM XANOUAR — installer / launcher")
    say("=" * 62)


# ─────────────────────────── platform ───────────────────────────

def detect_platform() -> str:
    if os.name == "nt":
        return "windows"
    if "com.termux" in os.environ.get("PREFIX", "") or Path("/data/data/com.termux").exists():
        return "termux"
    if Path("/.dockerenv").exists() or "microsoft" in platform.release().lower():
        return "linux"
    return "linux"


def python_candidates() -> list[str]:
    names = ["python3.13", "python3.12", "python3.11", "python3.10", "python3.9", "python3", "python"]
    if os.name == "nt":
        names = ["py", "python", "python3"] + names
    found = []
    for name in names:
        path = shutil.which(name)
        if path and path not in found:
            found.append(path)
    return found


def version_of(exe: str) -> tuple[int, int, int] | None:
    try:
        out = subprocess.run([exe, "-c", "import sys;print('%d.%d.%d' % sys.version_info[:3])"],
                             capture_output=True, text=True, timeout=20)
        if out.returncode != 0:
            return None
        parts = out.stdout.strip().split(".")
        return tuple(int(p) for p in parts[:3])  # type: ignore[return-value]
    except Exception:
        return None


def pick_python() -> str:
    current = sys.version_info[:3]
    if tuple(current[:2]) >= MIN_PY:
        ok(f"Python {current[0]}.{current[1]}.{current[2]} in use ({sys.executable})")
        return sys.executable
    best, best_ver = None, (0, 0, 0)
    for exe in python_candidates():
        ver = version_of(exe)
        if ver and ver[:2] >= MIN_PY and ver > best_ver:
            best, best_ver = exe, ver
    if best:
        ok(f"Python {best_ver[0]}.{best_ver[1]} selected ({best})")
        return best
    fail("No Python >= 3.9 found.")
    plat = detect_platform()
    if plat == "termux":
        say("Install it with:  pkg update && pkg install python -y")
    elif plat == "windows":
        say("Install it from python.org (check 'Add python.exe to PATH').")
    else:
        say("Install it with:  sudo apt install python3 python3-pip -y")
    raise SystemExit(1)


# ─────────────────────────── deps ───────────────────────────

def missing_packages(python: str) -> list[str]:
    missing = []
    for module, req in PACKAGES:
        code = f"import importlib,sys;sys.exit(0 if importlib.util.find_spec({module!r}) else 1)"
        res = subprocess.run([python, "-c", code], capture_output=True)
        if res.returncode != 0:
            missing.append(req)
    return missing


def install(python: str, requirements: Path) -> None:
    missing = missing_packages(python)
    if not missing:
        ok("All dependencies are already installed.")
        return
    say(f"Missing: {', '.join(missing)}")
    if requirements.exists():
        args = [python, "-m", "pip", "install", "-r", str(requirements)]
    else:
        args = [python, "-m", "pip", "install", *missing]
    for mirror in MIRRORS:
        say(f"Installing from {mirror} …")
        res = subprocess.run(args + ["--disable-pip-version-check", "-i", mirror, "--break-system-packages"], capture_output=True, text=True)
        if res.returncode == 0:
            ok("Dependencies installed.")
            return
        warn("That index failed, trying the next one.")
    # last attempt without a custom index (corporate proxies / offline mirrors)
    res = subprocess.run(args + ["--disable-pip-version-check", "--break-system-packages"], capture_output=True, text=True)
    if res.returncode == 0:
        ok("Dependencies installed.")
        return
    fail("pip could not install the requirements.")
    print((res.stdout or "")[-1200:])
    print((res.stderr or "")[-1200:])
    raise SystemExit(2)


# ─────────────────────────── dns ───────────────────────────

def dns_check() -> bool:
    say("Checking DNS resolution …")
    good = 0
    for host in LOGIN_HOSTS:
        start = time.time()
        try:
            socket.getaddrinfo(host, 443)
            ms = int((time.time() - start) * 1000)
            ok(f"{host} → {ms} ms")
            good += 1
        except Exception as exc:
            warn(f"{host} → {type(exc).__name__}")
    return good > 0


def dns_guide() -> None:
    plat = detect_platform()
    say("\nDNS HOSTS (Android Private DNS accepts hostnames, not IPs):")
    for host in DNS_HOSTS:
        print(f"   • {host}")
    if plat in ("termux",):
        say("\nTERMUX (Android):")
        print("   1. Settings → Network & internet → Private DNS")
        print("   2. Choose 'Private DNS provider hostname'")
        print("   3. Enter: dns.google")
        print("   4. Save, then kill and reopen the app")
        print("   (without root Termux cannot change the system resolver)")
    elif plat == "windows":
        say("\nWINDOWS:")
        print("   1. Settings → Network & Internet → Wi-Fi → Hardware properties")
        print("   2. DNS server assignment → Manual → IPv4 on")
        print("   3. Preferred: 1.1.1.1   Alternate: 8.8.8.8")
        print("   4. ipconfig /flushdns")
    else:
        say("\nLINUX / PROOT UBUNTU:")
        print("   echo 'nameserver 1.1.1.1' | sudo tee /etc/resolv.conf")
        print("   sudo resolvectl flush-caches   # if systemd-resolved is used")
        print("   proot: echo 'nameserver 1.1.1.1' > /etc/resolv.conf")


# ─────────────────────────── token ───────────────────────────

def load_env_file() -> dict:
    values = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def save_env(values: dict) -> None:
    lines = ["# GUILD FARM XANOUAR — local configuration"]
    for key, val in values.items():
        lines.append(f"{key}={val}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(ENV_FILE, 0o600)
    except Exception:
        pass


def ensure_token() -> str:
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        token = load_env_file().get("BOT_TOKEN", "").strip()
    if token:
        ok("Bot token loaded.")
        return token
    say("\nNo BOT_TOKEN found.")
    say("Create a bot with @BotFather, copy the token, then paste it here.")
    try:
        token = input("BOT_TOKEN: ").strip()
    except (EOFError, KeyboardInterrupt):
        token = ""
    if not token:
        fail("A token is required. Put BOT_TOKEN=... in .env and run again.")
        raise SystemExit(3)
    values = load_env_file()
    values["BOT_TOKEN"] = token
    admin = values.get("ADMIN_IDS", "")
    if not admin:
        try:
            admin = input("Your numeric Telegram id (optional, /id inside the bot): ").strip()
        except (EOFError, KeyboardInterrupt):
            admin = ""
        if admin:
            values["ADMIN_IDS"] = admin
    save_env(values)
    ok(f"Saved to {ENV_FILE.name}")
    return token


# ─────────────────────────── main ───────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--install-only", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--dns", action="store_true")
    args = parser.parse_args()

    banner()
    say(f"Platform: {detect_platform()} · {platform.platform()}")
    python = pick_python()

    if args.dns:
        dns_guide()
        return

    if args.check:
        missing = missing_packages(python)
        if missing:
            warn(f"Missing packages: {', '.join(missing)}")
        else:
            ok("Dependencies present.")
        dns_check()
        dns_guide()
        return

    install(python, REQUIREMENTS)
    if args.install_only:
        ok("Install finished.")
        return

    dns_check()
    token = ensure_token()
    if not BOT_SCRIPT.exists():
        fail(f"{BOT_SCRIPT.name} is missing next to this installer.")
        raise SystemExit(4)

    say("\nStarting the control panel …")
    env = dict(os.environ)
    env["BOT_TOKEN"] = token
    try:
        subprocess.run([python, str(BOT_SCRIPT)], cwd=str(BASE), env=env)
    except KeyboardInterrupt:
        say("\nStopped.")


if __name__ == "__main__":
    main()
