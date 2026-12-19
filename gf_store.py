# -*- coding: utf-8 -*-
"""
GUILD FARM XANOUAR — persistent storage.

Why this exists: the legacy project kept the account list in memory only and
wrote `accounts.json` in an unsafe way (truncate + write, no lock). That is why
accounts vanished after a restart and why a crash in the middle of a write
produced an unreadable file.

This module gives every piece of state:
  * an atomic write (tmp -> fsync -> os.replace)
  * a .bak copy that is restored automatically when the main file is corrupt
  * a process wide re-entrant lock so two coroutines never interleave a write
  * a schema version for forward compatible migrations
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from gf_config import DATA_DIR

SCHEMA_VERSION = 3
LOCK = threading.RLock()


def _now() -> float:
    return time.time()


def _iso(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts or _now()))


class JsonFile:
    """A tiny, crash safe JSON document."""

    def __init__(self, path: Path, default: Any):
        self.path = Path(path)
        self.bak = self.path.with_suffix(self.path.suffix + ".bak")
        self.default = default
        self._cache: Optional[Any] = None

    # ── read ──
    def load(self) -> Any:
        with LOCK:
            if self._cache is not None:
                return self._cache
            data = self._read(self.path)
            if data is None:
                data = self._read(self.bak)
            if data is None:
                data = json.loads(json.dumps(self.default))
            self._cache = data
            return data

    @staticmethod
    def _read(path: Path) -> Any:
        try:
            if not path.exists() or path.stat().st_size == 0:
                return None
            with path.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return None

    # ── write ──
    def save(self, data: Any) -> None:
        with LOCK:
            self._cache = data
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            payload = json.dumps(data, indent=2, ensure_ascii=False)
            try:
                with tmp.open("w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
                # keep a backup that is identical to the last good state
                try:
                    bak_tmp = self.bak.with_suffix(self.bak.suffix + ".tmp")
                    with bak_tmp.open("w", encoding="utf-8") as bh:
                        bh.write(payload)
                        bh.flush()
                        os.fsync(bh.fileno())
                    os.replace(bak_tmp, self.bak)
                except Exception:
                    pass
            except Exception:
                try:
                    self.path.write_text(payload, encoding="utf-8")
                except Exception:
                    pass
                try:
                    if tmp.exists():
                        tmp.unlink()
                except Exception:
                    pass

    def mutate(self, fn):
        """Read-modify-write under one lock."""
        with LOCK:
            data = self.load()
            result = fn(data)
            self.save(data)
            return result


# ─────────────────────────── models ───────────────────────────

def account_key(kind: str, ident: str) -> str:
    ident = str(ident).strip()
    if kind == "token":
        return "tok_" + ident[:24]
    return "uid_" + ident


def new_account(kind: str, ident: str, password: str = "", label: str = "") -> Dict[str, Any]:
    key = account_key(kind, ident)
    return {
        "key": key,
        "kind": kind,               # uid | token
        "ident": str(ident).strip(),
        "password": password or "",
        "label": label or "",
        "enabled": True,            # allowed to run (engine never autostarts)
        "guild_id": "",
        "server": "",
        "status": "IDLE",           # IDLE CONNECTING FARMING PAUSED ERROR STOPPED
        "joined_guild": False,
        "game_id": "",
        "nickname": "",
        "level": 0,
        "points_start": None,       # real exp at first successful sample
        "points_now": 0,
        "points_gained": 0,
        "matches": 0,
        "last_error": "",
        "added_at": _now(),
        "last_seen": 0,
        "last_join_at": 0,
    }


class DataStore:
    """Everything the panel needs to survive a restart."""

    def __init__(self, data_dir: Path = DATA_DIR):
        self.dir = Path(data_dir)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        self.accounts_file = JsonFile(self.dir / "accounts.json", {"version": SCHEMA_VERSION, "accounts": {}})
        self.guilds_file = JsonFile(self.dir / "guilds.json", {"version": SCHEMA_VERSION, "guilds": {}, "active": ""})
        self.settings_file = JsonFile(self.dir / "settings.json", {"version": SCHEMA_VERSION, "values": {}})
        self.state_file = JsonFile(self.dir / "state.json", {"version": SCHEMA_VERSION, "counters": {}})
        self._migrate()

    # ── migration ──
    def _migrate(self) -> None:
        data = self.accounts_file.load()
        if not isinstance(data, dict):
            data = {"version": SCHEMA_VERSION, "accounts": {}}
            self.accounts_file.save(data)
        if "accounts" not in data:
            data["accounts"] = {}
            self.accounts_file.save(data)

    def import_legacy(self, legacy_path: Path) -> int:
        """Import a legacy accounts.json ([{uid,password}] or [{token}])."""
        try:
            old = json.loads(Path(legacy_path).read_text(encoding="utf-8") or "[]")
        except Exception:
            return 0
        if not isinstance(old, list):
            return 0
        added = 0
        for item in old:
            if not isinstance(item, dict):
                continue
            if item.get("uid") and item.get("password"):
                self.add_account("uid", item["uid"], item["password"], import_only=True)
                added += 1
            elif item.get("token"):
                self.add_account("token", item["token"], import_only=True)
                added += 1
        return added

    # ── accounts ──
    def accounts(self) -> Dict[str, Dict[str, Any]]:
        return self.accounts_file.load().setdefault("accounts", {})

    def get_account(self, key: str) -> Optional[Dict[str, Any]]:
        return self.accounts().get(key)

    def add_account(self, kind: str, ident: str, password: str = "", label: str = "",
                    import_only: bool = False) -> Dict[str, Any]:
        def _do(data):
            store = data.setdefault("accounts", {})
            key = account_key(kind, ident)
            if key in store:
                rec = store[key]
                if password and password != rec.get("password"):
                    rec["password"] = password
                if label:
                    rec["label"] = label
                return rec
            rec = new_account(kind, ident, password, label)
            if import_only:
                rec["enabled"] = False
            store[key] = rec
            return rec

        return self.accounts_file.mutate(_do)

    def update_account(self, key: str, **fields) -> Optional[Dict[str, Any]]:
        def _do(data):
            rec = data.setdefault("accounts", {}).get(key)
            if not rec:
                return None
            rec.update(fields)
            return rec

        return self.accounts_file.mutate(_do)

    def remove_account(self, key: str) -> bool:
        def _do(data):
            store = data.setdefault("accounts", {})
            return store.pop(key, None) is not None

        return bool(self.accounts_file.mutate(_do))

    def count_accounts(self) -> int:
        return len(self.accounts())

    def roster(self, guild_id: str = "") -> List[Dict[str, Any]]:
        items = list(self.accounts().values())
        if guild_id:
            items = [a for a in items if a.get("guild_id") == guild_id]
        return sorted(items, key=lambda a: a.get("added_at", 0))

    # ── guilds ──
    def guilds(self) -> Dict[str, Dict[str, Any]]:
        return self.guilds_file.load().setdefault("guilds", {})

    def get_guild(self, guild_id: str) -> Optional[Dict[str, Any]]:
        return self.guilds().get(str(guild_id))

    def add_guild(self, guild_id: str, name: str, server: str, region: str,
                  host: str = "", tag: str = "", join_mode: str = "squad",
                  join_template: str = "") -> Dict[str, Any]:
        def _do(data):
            store = data.setdefault("guilds", {})
            gid = str(guild_id).strip()
            rec = store.get(gid, {})
            rec.update({
                "id": gid,
                "name": name or f"Guild {gid}",
                "tag": tag or "",
                "server": server,
                "region": region,
                "host": host or "",
                "join_mode": join_mode or "squad",
                "join_template": join_template or "",
                "target": rec.get("target", 250),
                "created_at": rec.get("created_at", _now()),
                "updated_at": _now(),
            })
            store[gid] = rec
            data["active"] = gid
            return rec

        return self.guilds_file.mutate(_do)

    def remove_guild(self, guild_id: str) -> bool:
        def _do(data):
            store = data.setdefault("guilds", {})
            ok = store.pop(str(guild_id), None) is not None
            if data.get("active") == str(guild_id):
                data["active"] = next(iter(store), "")
            return ok

        return bool(self.guilds_file.mutate(_do))

    def active_guild_id(self) -> str:
        return str(self.guilds_file.load().get("active", "") or "")

    def set_active_guild(self, guild_id: str) -> None:
        def _do(data):
            data["active"] = str(guild_id)

        self.guilds_file.mutate(_do)

    def active_guild(self) -> Optional[Dict[str, Any]]:
        gid = self.active_guild_id()
        return self.get_guild(gid) if gid else None

    # ── settings ──
    def settings(self) -> Dict[str, Any]:
        return self.settings_file.load().setdefault("values", {})

    def get(self, key: str, default: Any = None) -> Any:
        return self.settings().get(key, default)

    def set(self, key: str, value: Any) -> None:
        def _do(data):
            data.setdefault("values", {})[key] = value

        self.settings_file.mutate(_do)

    # ── counters ──
    def counters(self) -> Dict[str, Any]:
        return self.state_file.load().setdefault("counters", {})

    def bump(self, key: str, amount: int = 1) -> int:
        def _do(data):
            c = data.setdefault("counters", {})
            c[key] = int(c.get(key, 0)) + amount
            return c[key]

        return int(self.state_file.mutate(_do))

    def total_points(self) -> int:
        return sum(int(a.get("points_gained", 0) or 0) for a in self.accounts().values())
