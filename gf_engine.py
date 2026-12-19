# -*- coding: utf-8 -*-
"""
GUILD FARM XANOUAR — farm engine.

Responsibilities
  * own the lifecycle of every account worker (login -> connect -> farm)
  * enforce the concurrency limit so a 250 seat roster does not open 250
    sockets at the same instant
  * sample the REAL profile (level / exp) through the engine's GetLoginData
    call and turn the delta into "points farmed"
  * never autostart anything after a restart: the roster is loaded as IDLE and
    only a manual Start (panel or /startall) puts accounts back to work

Nothing here invents game data. If the engine cannot reach the server the
account goes to ERROR with the real reason, and the panel shows it.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional

from gf_config import (
    DEFAULT_CONCURRENCY,
    DEFAULT_RETRY_DELAY,
    DEFAULT_SAMPLE_INTERVAL,
    LOG_BUFFER,
    MAX_CONCURRENCY,
    MAX_RETRY_DELAY,
    MIN_SAMPLE_INTERVAL,
)
from gf_store import DataStore, _iso

# ─────────────────────────── events ───────────────────────────


class EventBus:
    def __init__(self, size: int = LOG_BUFFER):
        self.events: Deque[Dict[str, Any]] = deque(maxlen=size)
        self._subs: List[Callable[[Dict[str, Any]], None]] = []

    def subscribe(self, fn: Callable[[Dict[str, Any]], None]) -> None:
        self._subs.append(fn)

    def emit(self, text: str, level: str = "info", acc: str = "") -> None:
        ev = {"t": time.time(), "clock": time.strftime("%H:%M:%S"), "level": level,
              "text": str(text)[:400], "acc": acc}
        self.events.append(ev)
        for fn in list(self._subs):
            try:
                fn(ev)
            except Exception:
                pass

    def tail(self, n: int = 12, level: Optional[str] = None) -> List[Dict[str, Any]]:
        items = list(self.events)
        if level:
            items = [e for e in items if e["level"] == level]
        return items[-n:]


# ─────────────────────────── engine ───────────────────────────

class EngineUnavailable(RuntimeError):
    pass


class FarmEngine:
    def __init__(self, store: DataStore, guilds, bus: EventBus):
        self.store = store
        self.guilds = guilds
        self.bus = bus
        self.app = None                     # legacy engine module (lazy)
        self._tasks: Dict[str, asyncio.Task] = {}
        self._samplers: Dict[str, asyncio.Task] = {}
        self._stop_flags: Dict[str, asyncio.Event] = {}
        self._sem: Optional[asyncio.Semaphore] = None
        self._running = False
        self.started_at = 0.0
        self._last_error = ""
        self._hook_registered = False

    # ── engine bridge ──
    def load_engine(self):
        if self.app is not None:
            return self.app
        try:
            import app as legacy  # noqa: WPS433 (deliberate lazy import)
        except Exception as exc:  # pragma: no cover - depends on host deps
            self._last_error = f"{type(exc).__name__}: {exc}"
            raise EngineUnavailable(self._last_error)
        self.app = legacy
        self._register_hook()
        return legacy

    def _register_hook(self) -> None:
        """Ask the legacy engine to call us once a socket is live (packet mode)."""
        if self._hook_registered or self.app is None:
            return
        hook = getattr(self.app, "register_post_connect_hook", None)
        if hook is None:
            self.bus.emit("Engine hook unavailable — packet join mode disabled", "warning")
            return
        try:
            hook(self._on_post_connect)
            self._hook_registered = True
        except Exception as exc:
            self.bus.emit(f"Hook registration failed: {exc}", "warning")

    async def _on_post_connect(self, uid: str, writer, key, iv, account_data) -> None:
        """Send a queued guild join frame, if any, for this account."""
        uid = str(uid)
        key_name = f"uid_{uid}"
        pending = self.guilds.take_pending(key_name)
        if not pending:
            # token based accounts are keyed by game id after login
            for acc in self.store.accounts().values():
                if str(acc.get("game_id")) == uid:
                    pending = self.guilds.take_pending(acc["key"])
                    key_name = acc["key"]
                    if pending:
                        break
        if not pending:
            return
        try:
            writer.write(pending["payload"])
            await writer.drain()
            self.guilds.mark_pending_sent(key_name, True)
            self.store.update_account(key_name, joined_guild=True, last_join_at=time.time(),
                                      status="FARMING")
            self.bus.emit(f"Guild join frame sent ({len(pending['payload'])}B)", "success", uid)
        except Exception as exc:
            self.guilds.mark_pending_sent(key_name, False, str(exc))
            self.bus.emit(f"Guild join frame failed: {exc}", "error", uid)

    # ── settings ──
    @property
    def concurrency(self) -> int:
        val = int(self.store.get("concurrency", DEFAULT_CONCURRENCY) or DEFAULT_CONCURRENCY)
        return max(1, min(MAX_CONCURRENCY, val))

    @property
    def sample_interval(self) -> int:
        val = int(self.store.get("sample_interval", DEFAULT_SAMPLE_INTERVAL) or DEFAULT_SAMPLE_INTERVAL)
        return max(MIN_SAMPLE_INTERVAL, val)

    def set_concurrency(self, value: int) -> int:
        value = max(1, min(MAX_CONCURRENCY, int(value)))
        self.store.set("concurrency", value)
        if self._sem is not None:
            self._sem = asyncio.Semaphore(value)
        return value

    # ── boot ──
    def boot(self) -> Dict[str, Any]:
        """Load persisted state. Deliberately starts NOTHING."""
        accounts = self.store.accounts()
        for acc in accounts.values():
            acc["status"] = "IDLE"
            acc["last_error"] = ""
        self._save_all(accounts)
        guild = self.store.active_guild()
        self.bus.emit(
            f"Engine ready — {len(accounts)} account(s) loaded, all IDLE (manual start only)",
            "info",
        )
        if guild:
            self.bus.emit(f"Active guild: {guild.get('name')} [{guild.get('id')}]", "info")
        return self.snapshot()

    def _save_all(self, accounts: Dict[str, Dict[str, Any]]) -> None:
        # the JsonFile cache is shared, so a single mutate persists everything
        self.store.accounts_file.mutate(lambda data: data.setdefault("accounts", accounts))

    # ── lifecycle ──
    async def start_account(self, key: str, force: bool = False) -> bool:
        acc = self.store.get_account(key)
        if not acc:
            return False
        if not acc.get("enabled", True) and not force:
            self.bus.emit("Account is disabled — enable it first", "warning", acc.get("ident"))
            return False
        if key in self._tasks and not self._tasks[key].done():
            return True
        try:
            self.load_engine()
        except EngineUnavailable as exc:
            self.store.update_account(key, status="ERROR", last_error=f"engine: {exc}")
            self.bus.emit(f"Engine not loadable: {exc}", "error")
            return False
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.concurrency)
        self._running = True
        self.started_at = self.started_at or time.time()
        stop_flag = asyncio.Event()
        self._stop_flags[key] = stop_flag
        self.store.update_account(key, status="QUEUED", last_error="")
        task = asyncio.create_task(self._worker(key, stop_flag), name=f"gfx:{key}")
        self._tasks[key] = task
        self.bus.emit(f"Queued {acc.get('ident')} ({self.concurrency} slot pool)", "info")
        return True

    async def start_many(self, keys: List[str]) -> int:
        started = 0
        for key in keys:
            if await self.start_account(key):
                started += 1
        return started

    async def start_guild(self, guild_id: str, limit: Optional[int] = None) -> int:
        keys = [a["key"] for a in self.store.roster(guild_id) if a.get("enabled", True)]
        if limit:
            keys = keys[: int(limit)]
        if not keys:
            self.bus.emit("Nothing to start — roster is empty or all disabled", "warning")
            return 0
        self.bus.emit(f"Start wave: {len(keys)} account(s)", "info")
        return await self.start_many(keys)

    async def stop_account(self, key: str, reason: str = "manual stop") -> bool:
        flag = self._stop_flags.get(key)
        if flag:
            flag.set()
        task = self._tasks.get(key)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        sampler = self._samplers.pop(key, None)
        if sampler and not sampler.done():
            sampler.cancel()
        self._tasks.pop(key, None)
        self.store.update_account(key, status="STOPPED")
        self.bus.emit(f"Stopped ({reason})", "info", (self.store.get_account(key) or {}).get("ident", ""))
        return True

    async def stop_all(self, reason: str = "stop all") -> int:
        keys = list(self._tasks.keys())
        for key in keys:
            await self.stop_account(key, reason)
        self._running = False
        self.bus.emit(f"All workers stopped ({len(keys)})", "warning")
        return len(keys)

    async def restart_all(self) -> int:
        await self.stop_all("restart")
        keys = [a["key"] for a in self.store.accounts().values() if a.get("enabled", True)]
        return await self.start_many(keys)

    def set_enabled(self, key: str, enabled: bool) -> bool:
        if not self.store.get_account(key):
            return False
        self.store.update_account(key, enabled=bool(enabled))
        return True

    # ── worker ──
    async def _worker(self, key: str, stop_flag: asyncio.Event) -> None:
        attempt = 0
        acc = self.store.get_account(key) or {}
        ident = acc.get("ident", key)
        assert self._sem is not None
        while not stop_flag.is_set():
            attempt += 1
            try:
                async with self._sem:
                    if stop_flag.is_set():
                        break
                    self.store.update_account(key, status="CONNECTING")
                    self.bus.emit(f"Login attempt #{attempt}", "info", ident)
                    ad = await self._login(acc)
                    if not ad:
                        raise RuntimeError("login rejected by the game server")
                    game_id = str(ad.get("account_id") or "")
                    level = int(ad.get("level") or 0)
                    nick = str(ad.get("nickname") or "")
                    acc_now = self.store.get_account(key) or {}
                    baseline = acc_now.get("points_start")
                    if baseline is None:
                        live = int((self.app.bot_state.accounts.get(game_id) or {}).get("current_exp") or 0)
                        baseline = live if live > 0 else None
                    self.store.update_account(
                        key, status="FARMING", game_id=game_id, nickname=nick, level=level,
                        last_error="", last_seen=time.time(), points_start=baseline,
                    )
                    self.bus.emit(f"Online as {nick or game_id} (lvl {level})", "success", ident)
                    self._start_sampler(key, ad)
                    await self._maybe_guild_join(key, ad)
                    # blocks until the connection dies or the worker is stopped
                    await self.app.run_account_worker(ad, ident)
                    self.bus.emit("Connection ended, reconnecting", "warning", ident)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"
                self.store.update_account(key, status="ERROR", last_error=msg)
                self.bus.emit(f"Error — {msg}", "error", ident)
            finally:
                sampler = self._samplers.pop(key, None)
                if sampler and not sampler.done():
                    sampler.cancel()
            if stop_flag.is_set():
                break
            delay = min(MAX_RETRY_DELAY, DEFAULT_RETRY_DELAY * min(attempt, 8))
            self.bus.emit(f"Retry in {delay}s", "warning", ident)
            try:
                await asyncio.wait_for(stop_flag.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _login(self, acc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        assert self.app is not None
        if acc.get("kind") == "token":
            return await self.app.process_account_token(acc.get("ident", ""))
        return await self.app.process_account_uid_pass(acc.get("ident", ""), acc.get("password", ""))

    async def _maybe_guild_join(self, key: str, ad: Dict[str, Any]) -> None:
        guild = self.store.active_guild()
        acc = self.store.get_account(key) or {}
        if not guild:
            return
        ok, note = self.guilds.validate(guild)
        if not ok:
            self.bus.emit(f"Guild join skipped: {note}", "warning", acc.get("ident"))
            return
        if self.guilds.join_mode_of(guild) == "packet":
            if self.guilds.queue_join_packet(key, guild, {**acc, **ad}):
                self.bus.emit("Guild join frame queued", "info", acc.get("ident"))
            else:
                self.bus.emit("Guild join template is not valid hex", "error", acc.get("ident"))
        else:
            # squad mode: the engine auto-accepts invites while connected
            self.bus.emit("Squad mode — auto-accept armed", "info", acc.get("ident"))

    # ── real point sampling ──
    def _start_sampler(self, key: str, ad: Dict[str, Any]) -> None:
        old = self._samplers.get(key)
        if old and not old.done():
            old.cancel()
        self._samplers[key] = asyncio.create_task(self._sampler(key, ad), name=f"gfx-sample:{key}")

    async def _sampler(self, key: str, ad: Dict[str, Any]) -> None:
        assert self.app is not None
        game_id = str(ad.get("account_id") or "")
        while True:
            try:
                # baseline must be captured BEFORE the refresh, otherwise the
                # first sample would swallow the points earned since login
                before = int((self.app.bot_state.accounts.get(game_id) or {}).get("current_exp") or 0)
                await self.app.refresh_account_profile(ad)
                state = self.app.bot_state.accounts.get(game_id) or {}
                exp_now = int(state.get("current_exp") or 0)
                level = int(state.get("level") or 0)
                matches = int(state.get("matches_played") or 0)
                acc = self.store.get_account(key) or {}
                start = acc.get("points_start")
                if start is None:
                    start = before if before > 0 else exp_now
                gained = max(0, exp_now - int(start or 0))
                self.store.update_account(
                    key,
                    points_start=start,
                    points_now=exp_now,
                    points_gained=gained,
                    level=level or acc.get("level", 0),
                    matches=matches,
                    nickname=state.get("nickname") or acc.get("nickname", ""),
                    last_seen=time.time(),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.bus.emit(f"Point sample failed: {exc}", "warning")
            await asyncio.sleep(self.sample_interval)

    # ── snapshot for the panel ──
    def snapshot(self) -> Dict[str, Any]:
        accounts = self.store.accounts()
        statuses: Dict[str, int] = {}
        for acc in accounts.values():
            statuses[str(acc.get("status", "IDLE"))] = statuses.get(str(acc.get("status", "IDLE")), 0) + 1
        guild = self.store.active_guild()
        return {
            "running": self._running,
            "workers": sum(1 for t in self._tasks.values() if not t.done()),
            "accounts": len(accounts),
            "statuses": statuses,
            "points": self.store.total_points(),
            "concurrency": self.concurrency,
            "uptime": int(time.time() - self.started_at) if self.started_at else 0,
            "guild": guild,
            "engine_error": self._last_error,
        }

    def is_running(self, key: str) -> bool:
        task = self._tasks.get(key)
        return bool(task and not task.done())

    async def shutdown(self) -> None:
        await self.stop_all("shutdown")
