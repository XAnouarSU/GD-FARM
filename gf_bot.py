# -*- coding: utf-8 -*-
"""
GUILD FARM XANOUAR — Telegram control panel.

Design rules
  * English only, professional tone.
  * Every message is a header plus several <blockquote> sections inside ONE
    message (not one big quote): ENGINE / GUILD / ROSTER / POINTS / ACTION.
  * No fake numbers: everything shown is read from the store or the engine.
  * Accounts never autostart. The panel says so explicitly.
  * Long operations (login waves, 250 accounts) run as background tasks so the
    polling loop never blocks.

Run:  python gf_bot.py
"""
from __future__ import annotations

import asyncio
import html
import time
import traceback
from typing import Any, Dict, List, Optional, Tuple

import httpx

from gf_config import (
    ADMIN_IDS,
    APP_NAME,
    BOT_TOKEN,
    DNS_HOSTS,
    DNS_STEPS_ANDROID,
    DNS_STEPS_TERMUX,
    DNS_STEPS_WINDOWS,
    MAX_CONCURRENCY,
    ROSTER_LIMIT,
    SERVER_PRESETS,
    VERSION,
)
from gf_engine import EventBus, FarmEngine
from gf_guild import GuildManager
from gf_store import DataStore

API = "https://api.telegram.org/bot{token}/{method}"
PAGE_SIZE = 8


# ─────────────────────────── helpers ───────────────────────────

def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def q(body: str) -> str:
    """One blockquote section (several of these live in a single message)."""
    return f"<blockquote>{body}</blockquote>"


def blk(title: str, body: str) -> str:
    """Title line + body, ready to be wrapped by q()."""
    return f"<b>{title}</b>\n{body}"


def fmt_int(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except Exception:
        return "0"


def fmt_dur(seconds: Any) -> str:
    seconds = max(0, int(seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def bar(done: Any, total: Any, width: int = 12) -> str:
    total = max(1, int(total or 1))
    filled = int(round(width * min(1.0, max(0, int(done or 0)) / total)))
    return "█" * filled + "░" * (width - filled)


def icon(status: Any) -> str:
    return {
        "FARMING": "●", "CONNECTING": "◐", "QUEUED": "◔",
        "ERROR": "✕", "STOPPED": "○", "PAUSED": "❚❚", "IDLE": "○",
    }.get(str(status or "").upper(), "○")


def kb(rows: List[List[Tuple[str, str]]]) -> Dict[str, Any]:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


# ─────────────────────────── telegram ───────────────────────────

class Telegram:
    def __init__(self, token: str):
        if not token:
            raise SystemExit("BOT_TOKEN is missing. Put it in .env or the environment.")
        self.token = token
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0))

    async def call(self, method: str, **params) -> Dict[str, Any]:
        url = API.format(token=self.token, method=method)
        try:
            res = await self.client.post(url, json=params)
            data = res.json()
        except Exception as exc:
            return {"ok": False, "description": f"network: {exc}"}
        if not data.get("ok"):
            desc = str(data.get("description", "unknown"))
            if "message is not modified" in desc:
                return {"ok": True, "result": {}}
            return {"ok": False, "description": desc}
        return data

    async def send(self, chat_id: int, text: str, keyboard: Optional[Dict] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if keyboard:
            params["reply_markup"] = keyboard
        return await self.call("sendMessage", **params)

    async def edit(self, chat_id: int, message_id: int, text: str,
                   keyboard: Optional[Dict] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if keyboard:
            params["reply_markup"] = keyboard
        return await self.call("editMessageText", **params)

    async def answer(self, callback_id: str, text: str = "", alert: bool = False) -> None:
        await self.call("answerCallbackQuery", callback_query_id=callback_id,
                        text=text[:200], show_alert=alert)

    async def updates(self, offset: int, timeout: int = 30) -> List[Dict[str, Any]]:
        res = await self.call("getUpdates", offset=offset, timeout=timeout,
                              allowed_updates=["message", "callback_query"])
        return res.get("result", []) if res.get("ok") else []

    async def set_commands(self) -> None:
        await self.call("setMyCommands", commands=[
            {"command": "start", "description": "Open the control panel"},
            {"command": "menu", "description": "Main menu"},
            {"command": "guilds", "description": "Guilds and servers"},
            {"command": "accounts", "description": "Roster accounts"},
            {"command": "workers", "description": "Worker pool"},
            {"command": "stats", "description": "Live statistics"},
            {"command": "logs", "description": "Engine log"},
            {"command": "dns", "description": "DNS setup steps"},
            {"command": "help", "description": "How it works"},
        ])

    async def close(self) -> None:
        await self.client.aclose()


# ─────────────────────────── panel ───────────────────────────

class Panel:
    def __init__(self, store: DataStore, engine: FarmEngine, guilds: GuildManager,
                 bus: EventBus, tg: Telegram):
        self.store = store
        self.engine = engine
        self.guilds = guilds
        self.bus = bus
        self.tg = tg
        self.wizard: Dict[int, Dict[str, Any]] = {}
        self._bg: set = set()

    # ── utilities ──
    def allowed(self, chat_id: int) -> bool:
        return not ADMIN_IDS or chat_id in ADMIN_IDS

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def handle(self, update: Dict[str, Any]) -> None:
        try:
            if "callback_query" in update:
                await self.on_callback(update["callback_query"])
            elif "message" in update:
                await self.on_message(update["message"])
        except Exception:
            self.bus.emit(f"Panel error: {traceback.format_exc(limit=1).strip()}", "error")

    async def on_message(self, msg: Dict[str, Any]) -> None:
        chat_id = int(msg["chat"]["id"])
        text = (msg.get("text") or "").strip()
        if not self.allowed(chat_id):
            await self.tg.send(chat_id, q("This console is private.\nAsk the owner for access."))
            return

        if chat_id in self.wizard and text and not text.startswith("/"):
            if await self.wizard_input(chat_id, text):
                return

        if text.startswith("/"):
            cmd = text.split()[0].lower().lstrip("/").split("@")[0]
            handler = {
                "start": self.screen_home,
                "menu": self.screen_home,
                "guilds": self.screen_guilds,
                "accounts": self.screen_accounts,
                "workers": self.screen_workers,
                "stats": self.screen_stats,
                "logs": self.screen_logs,
                "dns": self.screen_dns,
                "help": self.screen_help,
                "id": self.screen_id,
                "startall": self.cmd_startall,
                "stopall": self.cmd_stopall,
            }.get(cmd)
            if handler:
                await handler(chat_id)
                return
            await self.tg.send(chat_id, q("Unknown command.\nUse /menu to open the panel."))
            return

        await self.screen_home(chat_id)

    async def on_callback(self, cb: Dict[str, Any]) -> None:
        chat_id = int(cb["message"]["chat"]["id"])
        message_id = int(cb["message"]["message_id"])
        data = str(cb.get("data") or "")
        cb_id = cb.get("id", "")
        if not self.allowed(chat_id):
            await self.tg.answer(cb_id, "Private console.", alert=True)
            return
        await self.tg.answer(cb_id)
        await self.route(chat_id, message_id, data)

    async def route(self, chat_id: int, message_id: int, data: str) -> None:
        parts = data.split(":")
        head = parts[0]
        arg = parts[1] if len(parts) > 1 else ""

        if head == "home":
            await self.screen_home(chat_id, message_id)
        elif head == "guilds":
            await self.screen_guilds(chat_id, message_id)
        elif head == "gnew":
            await self.start_guild_wizard(chat_id, message_id)
        elif head == "gserver":
            await self.pick_server(chat_id, message_id, arg)
        elif head == "gmode":
            await self.pick_join_mode(chat_id, message_id, arg)
        elif head == "gview":
            await self.screen_guild(chat_id, message_id, arg)
        elif head == "gact":
            self.guilds.set_active(arg)
            await self.screen_guild(chat_id, message_id, arg)
        elif head == "gdel":
            self.guilds.remove(arg)
            await self.screen_guilds(chat_id, message_id)
        elif head == "gjoin":
            await self.screen_join_wave(chat_id, message_id, arg)
        elif head == "gwave":
            guild_id, count = arg, (parts[2] if len(parts) > 2 else "all")
            limit = None if count == "all" else int(count)
            self.spawn(self._run_wave(chat_id, guild_id, limit))
            await self.screen_guild(chat_id, message_id, guild_id)
        elif head == "acc":
            await self.screen_accounts(chat_id, message_id, int(arg) if arg else 0)
        elif head == "accadd":
            await self.start_account_wizard(chat_id, message_id)
        elif head == "accview":
            await self.screen_account(chat_id, message_id, arg)
        elif head == "acctog":
            acc = self.store.get_account(arg) or {}
            self.engine.set_enabled(arg, not acc.get("enabled", True))
            await self.screen_account(chat_id, message_id, arg)
        elif head == "accstart":
            self.spawn(self.engine.start_account(arg))
            await self.screen_account(chat_id, message_id, arg)
        elif head == "accstop":
            self.spawn(self.engine.stop_account(arg))
            await self.screen_account(chat_id, message_id, arg)
        elif head == "accdel":
            self.spawn(self._delete_account(arg))
            await self.screen_accounts(chat_id, message_id)
        elif head == "workers":
            await self.screen_workers(chat_id, message_id)
        elif head == "wstart":
            self.spawn(self._start_all(chat_id))
            await self.screen_workers(chat_id, message_id)
        elif head == "wstop":
            self.spawn(self._stop_all(chat_id))
            await self.screen_workers(chat_id, message_id)
        elif head == "wconc":
            self.engine.set_concurrency(int(arg))
            await self.screen_workers(chat_id, message_id)
        elif head == "stats":
            await self.screen_stats(chat_id, message_id)
        elif head == "logs":
            await self.screen_logs(chat_id, message_id)
        elif head == "servers":
            await self.screen_servers(chat_id, message_id)
        elif head == "dns":
            await self.screen_dns(chat_id, message_id)
        elif head == "settings":
            await self.screen_settings(chat_id, message_id)
        elif head == "help":
            await self.screen_help(chat_id, message_id)
        elif head == "noop":
            return

    # ── background jobs ──
    async def _delete_account(self, key: str) -> None:
        await self.engine.stop_account(key, "removed")
        self.store.remove_account(key)

    async def _stop_all(self, chat_id: int) -> None:
        n = await self.engine.stop_all("panel")
        await self.tg.send(chat_id, q(f"Stopped <b>{n}</b> worker(s)."))

    async def _start_all(self, chat_id: int) -> None:
        keys = [a["key"] for a in self.store.accounts().values() if a.get("enabled", True)]
        if not keys:
            await self.tg.send(chat_id, q("Roster is empty.\nAdd accounts first."))
            return
        await self.tg.send(chat_id, q(
            f"Starting <b>{len(keys)}</b> worker(s)…\nPool: {self.engine.concurrency} at a time."))
        started = await self.engine.start_many(keys)
        await self.tg.send(chat_id, q(f"Started <b>{started}</b> worker(s)."))

    async def _run_wave(self, chat_id: int, guild_id: str, limit: Optional[int]) -> None:
        guild = self.store.get_guild(guild_id) or {}
        count = limit or len(self.store.roster(guild_id))
        await self.tg.send(chat_id, q(
            f"<b>JOIN WAVE</b>\n"
            f"Guild: {esc(guild.get('name', guild_id))}\n"
            f"Accounts: {count}\n"
            f"Server: {esc(guild.get('server', '-'))}\n"
            f"Mode: {esc(guild.get('join_mode', 'squad'))}\n\nLaunching…"))
        started = await self.engine.start_guild(guild_id, limit)
        self.bus.emit(f"Join wave finished — {started} account(s) queued", "success")

    # ── shared blocks ──
    def engine_block(self) -> str:
        snap = self.engine.snapshot()
        state = "RUNNING" if snap["running"] else "IDLE"
        guild = snap.get("guild") or {}
        return (
            f"<b>ENGINE</b>\n"
            f"State: <b>{state}</b> · Workers: <b>{snap['workers']}</b>/<b>{snap['concurrency']}</b>\n"
            f"Uptime: {fmt_dur(snap['uptime'])}\n"
            f"Accounts: {snap['accounts']} · Target: {esc(guild.get('name', '—'))}"
        )

    def guild_block(self) -> str:
        guild = self.store.active_guild()
        if not guild:
            return "<b>GUILD</b>\nNo guild linked yet."
        s = self.guilds.summary(guild["id"])
        return (
            f"<b>GUILD</b>\n"
            f"{esc(guild.get('name'))} · [{esc(guild.get('tag') or '—')}]\n"
            f"Server: {esc(guild.get('server'))} · Mode: {esc(guild.get('join_mode'))}\n"
            f"Roster {s['total']}/{s['target']} {bar(s['total'], s['target'])}\n"
            f"Farming: {s['farming']} · Verified: {s['members']}"
        )

    def points_block(self) -> str:
        return (
            f"<b>POINTS — SERVER VERIFIED</b>\n"
            f"Total farmed: <b>{fmt_int(self.store.total_points())}</b>\n"
            f"Source: live profile sampling (exp delta)\n"
            f"Sample interval: {self.engine.sample_interval}s"
        )

    # ── screens ──
    async def screen_home(self, chat_id: int, message_id: Optional[int] = None) -> None:
        text = (
            f"<b>{APP_NAME}</b>\n"
            f"<i>v{VERSION} · guild automation console</i>\n\n"
            f"{q(self.engine_block())}\n"
            f"{q(self.guild_block())}\n"
            f"{q(self.points_block())}\n"
            f"{q('<b>POLICY</b>\nAccounts stay IDLE after every restart. Nothing runs until you press Start.')}"
        )
        keyboard = kb([
            [("Guilds", "guilds"), ("Accounts", "acc:0")],
            [("Workers", "workers"), ("Statistics", "stats")],
            [("Logs", "logs"), ("Servers", "servers")],
            [("DNS Setup", "dns"), ("Settings", "settings")],
            [("How it works", "help")],
        ])
        await self._send_or_edit(chat_id, message_id, text, keyboard)

    async def screen_guilds(self, chat_id: int, message_id: Optional[int] = None) -> None:
        items = self.guilds.list()
        active = self.store.active_guild_id()
        if items:
            lines = []
            for g in items[:10]:
                s = self.guilds.summary(g["id"])
                mark = "▸" if g["id"] == active else "·"
                lines.append(
                    f"{mark} <b>{esc(g.get('name'))}</b> [{esc(g.get('id'))}]\n"
                    f"   {esc(g.get('server'))} · {s['total']}/{s['target']} · {s['farming']} farming"
                )
            body = "\n".join(lines)
        else:
            body = "No guild linked.\nPress <b>Add guild</b> to create one."
        text = (
            f"<b>GUILDS</b>\n\n"
            f"{q(body)}\n\n"
            f"{q('<b>STEPS</b>\n1. Add guild\n2. Pick server\n3. Guild ID\n4. Join wave')}"
        )
        rows: List[List[Tuple[str, str]]] = [[("Add guild", "gnew")]]
        for g in items[:6]:
            rows.append([(str(g.get("name", g["id"]))[:28], f"gview:{g['id']}")])
        rows.append([("Back", "home")])
        await self._send_or_edit(chat_id, message_id, text, kb(rows))

    async def screen_guild(self, chat_id: int, message_id: Optional[int], guild_id: str) -> None:
        guild = self.store.get_guild(guild_id)
        if not guild:
            await self.screen_guilds(chat_id, message_id)
            return
        s = self.guilds.summary(guild_id)
        active = self.store.active_guild_id() == guild_id
        identity = (
            f"<b>IDENTITY</b>\n"
            f"ID: <code>{esc(guild.get('id'))}</code>\n"
            f"Tag: {esc(guild.get('tag') or '—')}\n"
            f"Active: {'YES' if active else 'NO'}"
        )
        server = (
            f"<b>SERVER</b>\n"
            f"Region: {esc(guild.get('server'))}\n"
            f"Host: {esc(guild.get('host') or 'auto (from login response)')}\n"
            f"Join mode: {esc(guild.get('join_mode'))}"
        )
        roster = (
            f"<b>ROSTER</b>\n"
            f"Members {s['total']}/{s['target']} {bar(s['total'], s['target'])}\n"
            f"Farming: {s['farming']} · Verified: {s['members']} · Errors: {s['errors']}"
        )
        points = f"<b>POINTS</b>\nFarmed: <b>{fmt_int(s['points'])}</b>"
        text = (
            f"<b>{esc(guild.get('name'))}</b>\n"
            f"<i>guild console</i>\n\n"
            f"{q(identity)}\n{q(server)}\n{q(roster)}\n{q(points)}"
        )
        rows = [
            [("Join wave", f"gjoin:{guild_id}")],
            [("Accounts", "acc:0"), ("Active ✓" if active else "Activate", f"gact:{guild_id}")],
            [("Remove", f"gdel:{guild_id}"), ("Back", "guilds")],
        ]
        await self._send_or_edit(chat_id, message_id, text, kb(rows))

    async def screen_join_wave(self, chat_id: int, message_id: Optional[int], guild_id: str) -> None:
        guild = self.store.get_guild(guild_id) or {}
        ok, note = self.guilds.validate(guild)
        s = self.guilds.summary(guild_id)
        if not ok:
            body = f"<b>NOT READY</b>\n{esc(note)}"
        else:
            body = (
                f"<b>READY</b>\n"
                f"Roster: {s['total']}/{s['target']}\n"
                f"Server: {esc(guild.get('server'))}\n"
                f"Mode: {esc(guild.get('join_mode'))}"
            )
        text = (
            f"<b>JOIN WAVE</b>\n<i>{esc(guild.get('name', guild_id))}</i>\n\n"
            f"{q(body)}\n\n"
            f"{q('<b>HOW MANY</b>\nPick a batch. Workers start inside the pool, never all at once.')}"
        )
        rows = [
            [("50", f"gwave:{guild_id}:50"), ("100", f"gwave:{guild_id}:100")],
            [("250", f"gwave:{guild_id}:250"), ("All enabled", f"gwave:{guild_id}:all")],
            [("Back", f"gview:{guild_id}")],
        ]
        await self._send_or_edit(chat_id, message_id, text, kb(rows))

    async def screen_accounts(self, chat_id: int, message_id: Optional[int], page: int = 0) -> None:
        accounts = list(self.store.accounts().values())
        total = len(accounts)
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        chunk = accounts[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        if chunk:
            lines = []
            for acc in chunk:
                lines.append(
                    f"{icon(acc.get('status'))} <b>{esc(acc.get('nickname') or acc.get('ident'))}</b>\n"
                    f"   {esc(acc.get('status'))} · lvl {acc.get('level', 0)} · "
                    f"+{fmt_int(acc.get('points_gained', 0))} pts"
                )
            body = "\n".join(lines)
        else:
            body = "No accounts yet.\nPress <b>Add accounts</b> and paste UID:PASSWORD lines."
        enabled = sum(1 for a in accounts if a.get("enabled", True))
        farming = sum(1 for a in accounts if a.get("status") == "FARMING")
        meta = (
            f"<b>PAGE</b> {page + 1}/{pages}\n"
            f"Enabled: {enabled} · Farming: {farming} · Limit: {ROSTER_LIMIT}"
        )
        text = f"<b>ROSTER</b> · {total}\n\n{q(body)}\n\n{q(meta)}"
        rows: List[List[Tuple[str, str]]] = [[("Add accounts", "accadd")]]
        nav: List[Tuple[str, str]] = []
        if page > 0:
            nav.append(("◀ Prev", f"acc:{page - 1}"))
        if page < pages - 1:
            nav.append(("Next ▶", f"acc:{page + 1}"))
        if nav:
            rows.append(nav)
        for acc in chunk[:4]:
            label = str(acc.get("nickname") or acc.get("ident"))[:26]
            rows.append([(f"{icon(acc.get('status'))} {label}", f"accview:{acc['key']}")])
        rows.append([("Back", "home")])
        await self._send_or_edit(chat_id, message_id, text, kb(rows))

    async def screen_account(self, chat_id: int, message_id: Optional[int], key: str) -> None:
        acc = self.store.get_account(key)
        if not acc:
            await self.screen_accounts(chat_id, message_id)
            return
        running = self.engine.is_running(key)
        state = (
            f"<b>STATE</b>\n"
            f"Status: <b>{esc(acc.get('status'))}</b> · Worker: {'RUNNING' if running else 'STOPPED'}\n"
            f"Enabled: {'YES' if acc.get('enabled', True) else 'NO'}\n"
            f"Nickname: {esc(acc.get('nickname') or '—')}"
        )
        game = (
            f"<b>GAME</b>\n"
            f"Game ID: <code>{esc(acc.get('game_id') or '—')}</code>\n"
            f"Level: {acc.get('level', 0)}\n"
            f"Matches: {acc.get('matches', 0)}"
        )
        points = (
            f"<b>POINTS</b>\n"
            f"Farmed: <b>{fmt_int(acc.get('points_gained', 0))}</b>\n"
            f"Baseline: {fmt_int(acc.get('points_start', 0))} · Now: {fmt_int(acc.get('points_now', 0))}"
        )
        text = (
            f"<b>ACCOUNT</b>\n<code>{esc(acc.get('ident'))}</code>\n\n"
            f"{q(state)}\n{q(game)}\n{q(points)}"
        )
        if acc.get("last_error"):
            text += "\n" + q(blk('LAST ERROR', esc(acc.get('last_error'))))
        rows = [
            [("Start", f"accstart:{key}"), ("Stop", f"accstop:{key}")],
            [("Disable" if acc.get("enabled", True) else "Enable", f"acctog:{key}")],
            [("Delete", f"accdel:{key}"), ("Back", "acc:0")],
        ]
        await self._send_or_edit(chat_id, message_id, text, kb(rows))

    async def screen_workers(self, chat_id: int, message_id: Optional[int] = None) -> None:
        snap = self.engine.snapshot()
        detail = " · ".join(f"{k} {v}" for k, v in sorted(snap["statuses"].items())) or "no accounts"
        text = (
            f"<b>WORKER POOL</b>\n\n"
            f"{q(self.engine_block())}\n"
            f"{q(blk('BREAKDOWN', esc(detail)))}\n"
            f"{q('<b>CONCURRENCY</b>\nHow many accounts connect at the same time. Higher is faster but heavier on the device and the network.')}"
        )
        rows = [
            [("Start all", "wstart"), ("Stop all", "wstop")],
            [("10", "wconc:10"), ("25", "wconc:25"), ("50", "wconc:50")],
            [(str(MAX_CONCURRENCY), f"wconc:{MAX_CONCURRENCY}")],
            [("Refresh", "workers"), ("Back", "home")],
        ]
        await self._send_or_edit(chat_id, message_id, text, kb(rows))

    async def screen_stats(self, chat_id: int, message_id: Optional[int] = None) -> None:
        accounts = list(self.store.accounts().values())
        matches = sum(int(a.get("matches", 0) or 0) for a in accounts)
        best = sorted(accounts, key=lambda a: int(a.get("points_gained", 0) or 0), reverse=True)[:5]
        top = "\n".join(
            f"{i + 1}. {esc(a.get('nickname') or a.get('ident'))} — {fmt_int(a.get('points_gained', 0))}"
            for i, a in enumerate(best)
        ) or "No data yet."
        totals = (
            f"<b>TOTALS</b>\n"
            f"Accounts: {len(accounts)}\n"
            f"Matches played: {fmt_int(matches)}\n"
            f"Workers live: {self.engine.snapshot()['workers']}"
        )
        text = (
            f"<b>STATISTICS</b>\n\n"
            f"{q(self.points_block())}\n"
            f"{q(totals)}\n"
            f"{q(blk('TOP FARMERS', top))}\n"
            f"{q('<b>NOTE</b>\nPoints come from real profile reads (exp delta), never estimated.')}"
        )
        await self._send_or_edit(chat_id, message_id, text,
                                 kb([[("Refresh", "stats")], [("Back", "home")]]))

    async def screen_logs(self, chat_id: int, message_id: Optional[int] = None) -> None:
        events = self.bus.tail(14)
        body = "\n".join(f"{e['clock']} · {e['text']}" for e in events) if events else "No events yet."
        text = (
            f"<b>ENGINE LOG</b>\n\n"
            f"{q(body)}\n\n"
            f"{q('<b>LEVELS</b>\nsuccess · info · warning · error')}"
        )
        await self._send_or_edit(chat_id, message_id, text,
                                 kb([[("Refresh", "logs")], [("Back", "home")]]))

    async def screen_servers(self, chat_id: int, message_id: Optional[int] = None) -> None:
        lines = [f"<code>{esc(code)}</code> · {esc(cfg['label'])} · region {esc(cfg['region'])}"
                 for code, cfg in SERVER_PRESETS.items()]
        text = (
            f"<b>SERVERS</b>\n\n"
            f"{q(chr(10).join(lines))}\n\n"
            f"{q('<b>RULE</b>\nA guild is bound to one server. The engine always uses the address returned by the login response for that account; the host field only overrides it when you fill it.')}"
        )
        await self._send_or_edit(chat_id, message_id, text,
                                 kb([[("Add guild", "gnew")], [("Back", "home")]]))

    async def screen_dns(self, chat_id: int, message_id: Optional[int] = None) -> None:
        hosts = "\n".join(f"<code>{esc(h)}</code> — {esc(note)}" for h, note in DNS_HOSTS)
        android = "\n".join(f"{i + 1}. {esc(s)}" for i, s in enumerate(DNS_STEPS_ANDROID))
        other = "\n".join(f"· {esc(s)}" for s in (DNS_STEPS_WINDOWS[:2] + DNS_STEPS_TERMUX[:2]))
        text = (
            f"<b>DNS SETUP</b>\n\n"
            f"{q(blk('HOSTS', hosts))}\n"
            f"{q(blk('ANDROID — PRIVATE DNS', android))}\n"
            f"{q(blk('WINDOWS / TERMUX', other))}\n"
            f"{q('<b>WHY</b>\nA stable resolver keeps the login and matchmaking endpoints reachable. If logins time out, change the DNS host before anything else.')}"
        )
        await self._send_or_edit(chat_id, message_id, text,
                                 kb([[("Back", "home")]]))

    async def screen_settings(self, chat_id: int, message_id: Optional[int] = None) -> None:
        snap = self.engine.snapshot()
        runtime = (
            f"<b>RUNTIME</b>\n"
            f"Concurrency: {snap['concurrency']}\n"
            f"Sample interval: {self.engine.sample_interval}s\n"
            f"Roster limit: {ROSTER_LIMIT}"
        )
        text = (
            f"<b>SETTINGS</b>\n\n"
            f"{q(runtime)}\n"
            f"{q('<b>AUTOSTART</b>\nDisabled by design. After any restart every account is IDLE until you press Start.')}\n"
            f"{q('<b>STORAGE</b>\ndata/accounts.json · data/guilds.json · data/settings.json (atomic write + .bak)')}"
        )
        await self._send_or_edit(chat_id, message_id, text,
                                 kb([[("Workers", "workers")], [("Back", "home")]]))

    async def screen_help(self, chat_id: int, message_id: Optional[int] = None) -> None:
        text = (
            f"<b>{APP_NAME} — HOW IT WORKS</b>\n\n"
            f"{q('<b>1 · GUILD</b>\nAdd a guild, pick the server (region), then the guild ID. That becomes the active target.')}\n"
            f"{q('<b>2 · ROSTER</b>\nAdd accounts as UID:PASSWORD or guest tokens. Up to 250 per guild. Nothing starts automatically.')}\n"
            f"{q('<b>3 · JOIN WAVE</b>\nPick a batch. Accounts log in for real, then follow the join strategy of the guild: squad auto-accept, or a captured join frame in packet mode.')}\n"
            f"{q('<b>4 · FARM</b>\nEach connected account runs matches. Points are read from the live profile, never invented.')}\n"
            f"{q('<b>5 · DNS</b>\nIf logins time out, fix DNS first: /dns.')}"
        )
        await self._send_or_edit(chat_id, message_id, text, kb([[("Back", "home")]]))

    async def screen_id(self, chat_id: int) -> None:
        await self.tg.send(chat_id, q(
            f"<b>YOUR TELEGRAM ID</b>\n<code>{chat_id}</code>\nPut it in ADMIN_IDS to lock the panel."))

    # ── wizards ──
    async def start_guild_wizard(self, chat_id: int, message_id: int) -> None:
        self.wizard[chat_id] = {"step": "guild_name", "data": {}}
        text = (
            f"<b>NEW GUILD · 1/4</b>\n\n"
            f"{q('<b>NAME</b>\nSend the guild name as it appears in game.\nExample: <code>XANOUAR ARMY</code>')}"
        )
        await self._send_or_edit(chat_id, message_id, text, kb([[("Cancel", "guilds")]]))

    async def pick_server(self, chat_id: int, message_id: int, code: str) -> None:
        state = self.wizard.setdefault(chat_id, {"step": "guild_id", "data": {}})
        state["data"]["server"] = code
        state["step"] = "guild_id"
        preset = SERVER_PRESETS.get(code, {"label": code, "region": code})
        text = (
            f"<b>NEW GUILD · 3/4</b>\n\n"
            f"{q(blk('SERVER LOCKED', esc(preset['label']) + ' · region ' + esc(preset['region'])))}\n"
            f"{q('<b>GUILD ID</b>\nSend the numeric guild ID.\nExample: <code>30512345</code>')}"
        )
        await self._send_or_edit(chat_id, message_id, text, kb([[("Cancel", "guilds")]]))

    async def pick_join_mode(self, chat_id: int, message_id: int, mode: str) -> None:
        state = self.wizard.setdefault(chat_id, {"step": "guild_tag", "data": {}})
        state["data"]["join_mode"] = mode
        state["step"] = "guild_tag"
        text = (
            f"<b>NEW GUILD · 5/5</b>\n\n"
            f"{q(blk('JOIN MODE', esc(mode)))}\n"
            f"{q('<b>TAG (optional)</b>\nSend the guild tag, or <code>-</code> to skip.')}"
        )
        await self._send_or_edit(chat_id, message_id, text, kb([[("Cancel", "guilds")]]))

    async def start_account_wizard(self, chat_id: int, message_id: int) -> None:
        self.wizard[chat_id] = {"step": "accounts", "data": {}}
        text = (
            f"<b>ADD ACCOUNTS</b>\n\n"
            f"{q('<b>FORMAT</b>\nOne account per line:\n<code>UID:PASSWORD</code>\n\nGuest token:\n<code>token:THE_TOKEN</code>')}\n"
            f"{q('<b>LIMIT</b>\nUp to 250 lines per paste. Duplicates are merged, never duplicated.')}"
        )
        await self._send_or_edit(chat_id, message_id, text, kb([[("Cancel", "acc:0")]]))

    async def wizard_input(self, chat_id: int, text: str) -> bool:
        state = self.wizard.get(chat_id)
        if not state:
            return False
        step = state.get("step")
        data = state.setdefault("data", {})
        text = text.strip()
        if text.lower() in ("cancel", "/cancel"):
            self.wizard.pop(chat_id, None)
            await self.screen_home(chat_id)
            return True

        if step == "guild_name":
            data["name"] = text[:48] or "Guild"
            state["step"] = "guild_server"
            rows = [[(cfg["label"][:18], f"gserver:{code}")]
                    for code, cfg in list(SERVER_PRESETS.items())[:8]]
            rows.append([("Cancel", "guilds")])
            await self.tg.send(chat_id, (
                f"<b>NEW GUILD · 2/4</b>\n\n"
                f"{q(blk('NAME', esc(data['name'])))}\n"
                f"{q('<b>SERVER</b>\nPick the region where the guild lives. This decides which endpoint the accounts use.')}"
            ), kb(rows))
            return True

        if step == "guild_id":
            if not text.isdigit():
                await self.tg.send(chat_id, q("Guild ID must be numeric. Try again or /cancel."))
                return True
            data["guild_id"] = text
            state["step"] = "guild_mode"
            await self.tg.send(chat_id, (
                f"<b>NEW GUILD · 4/5</b>\n\n"
                f"{q(blk('ID', '<code>' + esc(data['guild_id']) + '</code>'))}\n"
                f"{q('<b>JOIN MODE</b>\n<b>squad</b> — uses the invite/accept packets already in this engine (verified path).\n<b>packet</b> — advanced: your own captured join frame.')}"
            ), kb([[("squad (recommended)", "gmode:squad")],
                   [("packet (advanced)", "gmode:packet")],
                   [("Cancel", "guilds")]]))
            return True

        if step == "guild_tag":
            data["tag"] = "" if text in ("-", "—") else text[:8]
            server = data.get("server", "ID")
            preset = SERVER_PRESETS.get(server, {})
            guild = self.guilds.create(
                guild_id=data.get("guild_id", ""),
                name=data.get("name", "Guild"),
                server=server,
                region=preset.get("region", server),
                host=preset.get("host", ""),
                tag=data.get("tag", ""),
                join_mode=data.get("join_mode", "squad"),
            )
            self.wizard.pop(chat_id, None)
            body = (
                f"<b>{esc(guild.get('name'))}</b>\n"
                f"ID: <code>{esc(guild.get('id'))}</code>\n"
                f"Server: {esc(guild.get('server'))}\n"
                f"Mode: {esc(guild.get('join_mode'))}"
            )
            await self.tg.send(chat_id, (
                f"<b>GUILD LINKED</b>\n\n{q(body)}\n\n"
                f"{q('<b>NEXT</b>\nAdd accounts, then press Join wave.')}"
            ), kb([[("Open guild", f"gview:{guild['id']}")], [("Add accounts", "accadd")]]))
            return True

        if step == "accounts":
            added, skipped = self._bulk_add(text)
            self.wizard.pop(chat_id, None)
            body = (
                f"<b>ADDED</b> {added}\n"
                f"<b>SKIPPED</b> {skipped}\n"
                f"<b>TOTAL</b> {self.store.count_accounts()}/{ROSTER_LIMIT}"
            )
            await self.tg.send(chat_id, (
                f"<b>ROSTER UPDATED</b>\n\n{q(body)}\n\n"
                f"{q('<b>REMINDER</b>\nNothing starts automatically. Open Workers and press Start.')}"
            ), kb([[("Open roster", "acc:0")], [("Workers", "workers")]]))
            return True

        return False

    def _bulk_add(self, text: str) -> Tuple[int, int]:
        added = 0
        skipped = 0
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.lower().startswith("token:"):
                token = line.split(":", 1)[1].strip()
                if token:
                    self.store.add_account("token", token)
                    added += 1
                else:
                    skipped += 1
                continue
            if ":" in line:
                ident, _, pwd = line.partition(":")
                ident, pwd = ident.strip(), pwd.strip()
            else:
                ident, pwd = line, ""
            if ident.isdigit() and pwd:
                self.store.add_account("uid", ident, pwd)
                added += 1
            else:
                skipped += 1
        return added, skipped

    # ── commands ──
    async def cmd_startall(self, chat_id: int) -> None:
        await self._start_all(chat_id)

    async def cmd_stopall(self, chat_id: int) -> None:
        n = await self.engine.stop_all("command")
        await self.tg.send(chat_id, q(f"Stopped <b>{n}</b> worker(s)."))

    # ── transport ──
    async def _send_or_edit(self, chat_id: int, message_id: Optional[int],
                            text: str, keyboard: Optional[Dict]) -> None:
        if message_id:
            res = await self.tg.edit(chat_id, message_id, text, keyboard)
            if not res.get("ok"):
                await self.tg.send(chat_id, text, keyboard)
        else:
            await self.tg.send(chat_id, text, keyboard)


# ─────────────────────────── main ───────────────────────────

async def run() -> None:
    store = DataStore()
    bus = EventBus()
    guilds = GuildManager(store, bus)
    engine = FarmEngine(store, guilds, bus)
    tg = Telegram(BOT_TOKEN)
    panel = Panel(store, engine, guilds, bus, tg)

    engine.boot()
    await tg.set_commands()
    me = await tg.call("getMe")
    if not me.get("ok"):
        raise SystemExit(f"Telegram rejected the token: {me.get('description')}")
    username = (me.get("result") or {}).get("username", "?")
    print(f"[{APP_NAME}] bot online as @{username}")
    print(f"[{APP_NAME}] roster={store.count_accounts()} guild={bool(store.active_guild())}")

    offset = 0
    while True:
        try:
            updates = await tg.updates(offset, timeout=30)
            for upd in updates:
                offset = max(offset, int(upd.get("update_id", 0)) + 1)
                await panel.handle(upd)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[poll] {exc}")
            await asyncio.sleep(3)


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
