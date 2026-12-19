# -*- coding: utf-8 -*-
"""
GUILD FARM XANOUAR — guild layer.

The legacy engine only knew about squads (invite / accept / start match). This
module adds the concept the panel actually works with:

  guild  ->  a named target with a server (region + optional host:port), a
             roster of accounts, a target size (250 by default) and a join
             strategy.

Two join strategies are supported:

  squad   Uses the packets that already exist in this codebase
          (create_team / invite_player_in_team / accept_team_invite). The
          account connects, the leader invites, the account auto-accepts.
          Verified path: it is the same flow app.py already runs.

  packet  Advanced. Free Fire's *clan* join opcode is not part of this source,
          so instead of inventing bytes we accept a template captured from the
          user's own client. Placeholders are substituted per account and the
          frame is encrypted with that account's AES key/IV and sent right
          after the socket is up. If no template is configured this mode is
          refused with a clear message instead of silently pretending.

Points are never estimated here. The engine samples the real profile through
GetLoginData (app.refresh_account_profile) and the delta of exp is what the
panel reports as farmed points.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from gf_config import JOIN_TIMEOUT, ROSTER_LIMIT, SERVER_PRESETS
from gf_store import DataStore, _iso

PLACEHOLDERS = ("{uid}", "{guild_id}", "{ts}", "{hex_uid}", "{hex_guild}", "{token}")


class GuildManager:
    def __init__(self, store: DataStore, bus=None):
        self.store = store
        self.bus = bus
        self._pending_packets: Dict[str, Dict[str, Any]] = {}

    # ── CRUD ──
    def create(self, guild_id: str, name: str, server: str, region: str,
               host: str = "", tag: str = "", join_mode: str = "squad",
               join_template: str = "") -> Dict[str, Any]:
        rec = self.store.add_guild(guild_id, name, server, region, host, tag, join_mode, join_template)
        self._log(f"Guild linked: {rec['name']} [{rec['id']}] on {server}")
        return rec

    def remove(self, guild_id: str) -> bool:
        ok = self.store.remove_guild(guild_id)
        if ok:
            self._log(f"Guild removed: {guild_id}")
        return ok

    def list(self) -> List[Dict[str, Any]]:
        return sorted(self.store.guilds().values(), key=lambda g: g.get("created_at", 0))

    def active(self) -> Optional[Dict[str, Any]]:
        return self.store.active_guild()

    def set_active(self, guild_id: str) -> bool:
        if not self.store.get_guild(guild_id):
            return False
        self.store.set_active_guild(guild_id)
        return True

    # ── server presets ──
    @staticmethod
    def server_choices() -> List[Tuple[str, str, str]]:
        """[(code, label, host)] for the wizard."""
        return [(code, cfg["label"], cfg.get("host", "")) for code, cfg in SERVER_PRESETS.items()]

    @staticmethod
    def resolve_server(code: str, custom_host: str = "") -> Dict[str, str]:
        code = (code or "ID").upper()
        preset = SERVER_PRESETS.get(code, {"label": code, "region": code, "host": ""})
        return {
            "server": code,
            "region": preset["region"],
            "host": custom_host or preset.get("host", ""),
        }

    # ── roster ──
    def assign(self, acc_key: str, guild_id: str) -> bool:
        acc = self.store.get_account(acc_key)
        if not acc:
            return False
        guild = self.store.get_guild(guild_id)
        if not guild:
            return False
        self.store.update_account(acc_key, guild_id=str(guild_id), server=guild.get("server", ""))
        return True

    def roster(self, guild_id: str) -> List[Dict[str, Any]]:
        return self.store.roster(guild_id)

    def summary(self, guild_id: str) -> Dict[str, Any]:
        roster = self.roster(guild_id)
        counts: Dict[str, int] = {}
        for acc in roster:
            status = str(acc.get("status", "IDLE"))
            counts[status] = counts.get(status, 0) + 1
        guild = self.store.get_guild(guild_id) or {}
        target = int(guild.get("target", ROSTER_LIMIT) or ROSTER_LIMIT)
        return {
            "guild": guild,
            "total": len(roster),
            "target": target,
            "members": sum(1 for a in roster if a.get("joined_guild")),
            "farming": counts.get("FARMING", 0),
            "connected": counts.get("CONNECTING", 0) + counts.get("FARMING", 0),
            "errors": counts.get("ERROR", 0),
            "idle": counts.get("IDLE", 0) + counts.get("STOPPED", 0),
            "points": sum(int(a.get("points_gained", 0) or 0) for a in roster),
            "slots_left": max(0, target - len(roster)),
        }

    # ── join strategies ──
    def join_mode_of(self, guild: Dict[str, Any]) -> str:
        return str((guild or {}).get("join_mode") or "squad").lower()

    def validate(self, guild: Dict[str, Any]) -> Tuple[bool, str]:
        if not guild:
            return False, "No guild selected. Add one first."
        mode = self.join_mode_of(guild)
        if mode not in ("squad", "packet"):
            return False, f"Unknown join mode: {mode}"
        if mode == "packet" and not (guild.get("join_template") or "").strip():
            return False, ("Packet mode needs a join template. The clan opcode is not part of "
                           "this source, so the panel refuses to invent one.")
        return True, "ok"

    def render_template(self, template: str, acc: Dict[str, Any], guild: Dict[str, Any]) -> Optional[bytes]:
        """Substitute placeholders and return raw bytes, or None when invalid."""
        tpl = (template or "").strip()
        if not tpl:
            return None
        tpl = tpl.replace("0x", "").replace(" ", "").replace("\n", "")
        uid = str(acc.get("game_id") or acc.get("ident") or "0")
        gid = str(guild.get("id") or "0")
        ts = str(int(time.time()))
        token = str(acc.get("token") or "")
        try:
            hex_uid = f"{int(uid):016x}"
        except Exception:
            hex_uid = "0" * 16
        try:
            hex_guild = f"{int(gid):016x}"
        except Exception:
            hex_guild = "0" * 16
        for key, val in (("{uid}", uid), ("{guild_id}", gid), ("{ts}", ts),
                         ("{hex_uid}", hex_uid), ("{hex_guild}", hex_guild), ("{token}", token)):
            tpl = tpl.replace(key, val)
        try:
            return bytes.fromhex(tpl)
        except Exception:
            return None

    def queue_join_packet(self, acc_key: str, guild: Dict[str, Any], acc: Dict[str, Any]) -> bool:
        """Prepare a packet for the next successful connection of this account."""
        payload = self.render_template(guild.get("join_template", ""), acc, guild)
        if payload is None:
            return False
        self._pending_packets[acc_key] = {
            "payload": payload,
            "guild_id": guild.get("id"),
            "created": time.time(),
            "sent": False,
        }
        return True

    def take_pending(self, acc_key: str) -> Optional[Dict[str, Any]]:
        item = self._pending_packets.get(acc_key)
        if not item:
            return None
        if time.time() - item["created"] > JOIN_TIMEOUT * 4:
            self._pending_packets.pop(acc_key, None)
            return None
        return item

    def mark_pending_sent(self, acc_key: str, ok: bool, note: str = "") -> None:
        item = self._pending_packets.get(acc_key)
        if item is not None:
            item["sent"] = ok
            item["note"] = note

    def pending_count(self) -> int:
        return len(self._pending_packets)

    # ── helpers ──
    def _log(self, text: str) -> None:
        if self.bus:
            try:
                self.bus.emit(text, "info")
            except Exception:
                pass
