"""Play time per console, per game and per session.

Counts while a game has focus (game_session.py: console on, klog connected). Home screen, rest, off and klog drops
pause it. A session is one game in one sitting: the same game back within 30 min (PS button, a short rest) continues
it, a different game or 30 min away ends it. Time while HA was down isn't counted (nobody saw it).
Kept in .storage/ps4_goldhen.play_time.<entry> (no recorder or history queries):
  games    {title_id: {name, seconds, sessions, first, last}}  lifetime, per game
  days     {local date: {title_id: seconds}}                    the last 400 days
  sessions [{title_id, name, start, end, seconds, days}]         the last 1000, oldest first; days = {local date:
                                                                 seconds}, so a deleted session comes off each day
  open     the session in progress (or paused < 30 min), else None
Device page: Play time today (feeds HA's long-term statistics) + Current session. Panel tab: ps4_goldhen/play_time (+ /delete_session);
the Content tab's game page reads `title_summary` (games.py).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import partial
import logging
from typing import Any, Callable

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import game_session
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

MERGE_GAP = timedelta(minutes=30)
TICK = timedelta(seconds=60)
MAX_STEP = timedelta(minutes=10)  # most one accrual counts: a clock jump or a stalled HA isn't play
DAYS_KEPT = 400
SESSIONS_KEPT = 1000
PANEL_SESSIONS = 50
GAME_DAYS = 30        # the game page's bar strip
GAME_SESSIONS = 10
_SAVE_DELAY = 10      # s; shorter than TICK, so a save lands between ticks (each call restarts Store's timer)
_STORE_VERSION = 1


def signal_updated(entry_id: str) -> str:
    return f"{DOMAIN}_play_time_updated_{entry_id}"


def _iso(value: datetime) -> str:
    return value.isoformat()


def _dt(value: str) -> datetime:
    return dt_util.parse_datetime(value)  # type: ignore[return-value]


def _panel(session: dict[str, Any]) -> dict[str, Any]:
    """A closed session as the panel lists it (its per-day split stays in the store)."""
    return {**{k: v for k, v in session.items() if k != "days"}, "open": False, "playing": False}


class PlayTimeBook:
    """The stored play time of one console. No HA objects: the tests drive it with their own clock and time zone."""

    def __init__(self, data: dict[str, Any] | None = None,
                 to_local: Callable[[datetime], datetime] | None = None) -> None:
        data = data or {}
        self.games: dict[str, dict[str, Any]] = data.get("games") or {}
        self.days: dict[str, dict[str, float]] = data.get("days") or {}
        self.sessions: list[dict[str, Any]] = data.get("sessions") or []
        self.open: dict[str, Any] | None = data.get("open")
        self.active: str | None = None  # the game counting now (not stored: after a restart it has to be seen again)
        self._to_local = to_local or dt_util.as_local

    def to_store(self) -> dict[str, Any]:
        return {"games": self.games, "days": self.days, "sessions": self.sessions, "open": self.open}

    def local_day(self, when: datetime) -> date:
        return self._to_local(when).date()

    # ── what game_session reports ──────────────────────────────────────────────

    def start(self, title_id: str, name: str | None, now: datetime) -> bool:
        """A game took focus. Returns True if a session was closed (a different game, or back after > 30 min)."""
        self.accrue(now)
        closed = False
        o = self.open
        if o is not None and (o["title_id"] != title_id or now - _dt(o["last"]) > MERGE_GAP):
            closed = self._close()
            o = None
        if o is None:
            self.open = {"title_id": title_id, "name": name, "start": _iso(now), "last": _iso(now), "seconds": 0.0}
        else:
            o["last"] = _iso(now)  # same sitting: the time away isn't counted
            o["name"] = name or o.get("name")
        game = self.games.setdefault(
            title_id, {"name": name, "seconds": 0.0, "sessions": 0, "first": _iso(now), "last": _iso(now)})
        game["name"] = name or game.get("name")
        self.active = title_id
        return closed

    def stop(self, now: datetime) -> None:
        """The game left focus: counted up to now, the session stays open for 30 min."""
        self.accrue(now)
        self.active = None

    def accrue(self, now: datetime) -> bool:
        o = self.open
        if self.active is None or o is None or o["title_id"] != self.active:
            return False
        last = _dt(o["last"])
        if now <= last:
            return False
        end = last + min(now - last, MAX_STEP)
        self._add(self.active, last, end)
        o["seconds"] = round(o["seconds"] + (end - last).total_seconds(), 1)
        o["last"] = _iso(now)
        self.games[self.active]["last"] = _iso(now)
        return True

    def expire(self, now: datetime) -> bool:
        """Close a paused session once 30 min have passed. True if one was closed."""
        o = self.open
        if o is None or self.active == o["title_id"] or now - _dt(o["last"]) <= MERGE_GAP:
            return False
        return self._close()

    def delete_session(self, title_id: str, start: str) -> str:
        """Take one session off the books (the panel's delete): its time comes off the game's total and each day it
        counted on. The session is found by game + start time. Returns "deleted", "playing" (the game on screen now:
        its session is still counting) or "unknown"."""
        o = self.open
        if o is not None and o["title_id"] == title_id and o["start"] == start:
            if self.active == title_id:
                return "playing"
            self.open = None
            self._subtract(o)
            self._fix_last(title_id)
            return "deleted"
        for i, s in enumerate(self.sessions):
            if s["title_id"] == title_id and s["start"] == start:
                del self.sessions[i]
                game = self.games.get(title_id)
                if game is not None:
                    game["sessions"] = max(0, game["sessions"] - 1)
                self._subtract(s)
                self._fix_last(title_id)
                return "deleted"
        return "unknown"

    def prune(self, now: datetime) -> None:
        oldest = (self.local_day(now) - timedelta(days=DAYS_KEPT - 1)).isoformat()
        for day in [d for d in self.days if d < oldest]:
            del self.days[day]

    # ── reading ────────────────────────────────────────────────────────────────

    def today_seconds(self, now: datetime) -> float:
        return sum(self.days.get(self.local_day(now).isoformat(), {}).values())

    def session_seconds(self) -> float:
        return self.open["seconds"] if self.open else 0.0

    def last_days_seconds(self, now: datetime, n_days: int) -> float:
        """The last n local days, today included (7 = today + the 6 days before)."""
        first = (self.local_day(now) - timedelta(days=n_days - 1)).isoformat()
        return round(sum(sum(per_game.values()) for day, per_game in self.days.items() if day >= first), 1)

    def summary(self, now: datetime) -> dict[str, Any]:
        today = self.local_day(now)

        def since(n_days: int) -> str:
            return (today - timedelta(days=n_days - 1)).isoformat()

        def total(first_day: str, title_id: str | None = None) -> float:
            return round(sum(
                secs for day, per_game in self.days.items() if day >= first_day
                for tid, secs in per_game.items() if title_id in (None, tid)), 1)

        o = self.open
        games = []
        for tid, g in self.games.items():
            sessions = g["sessions"] + (1 if o and o["title_id"] == tid and o["seconds"] > 0 else 0)
            if g["seconds"] <= 0 and not sessions:
                continue
            games.append({"title_id": tid, **g, "sessions": sessions, "week": total(since(7), tid)})
        games.sort(key=lambda g: g["last"], reverse=True)
        recent = [_panel(s) for s in reversed(self.sessions[-PANEL_SESSIONS:])]
        if o and o["seconds"] > 0:
            recent.insert(0, {"title_id": o["title_id"], "name": o.get("name"), "start": o["start"],
                              "end": o["last"], "seconds": o["seconds"], "open": True,
                              "playing": self.active == o["title_id"]})
        firsts = [g["first"] for g in games]
        return {
            "today": total(since(1)), "week": total(since(7)), "month": total(since(30)),
            "total": round(sum(g["seconds"] for g in self.games.values()), 1),
            "since": min(firsts) if firsts else None,
            "games": games,
            "sessions": recent[:PANEL_SESSIONS],
        }

    def title_summary(self, title_id: str, now: datetime) -> dict[str, Any]:
        """One game for the panel's game page: lifetime + 7 / 30 days, the last GAME_DAYS days (oldest first, 0 for
        a day without play) and its newest GAME_SESSIONS sessions (the open one first)."""
        today = self.local_day(now)
        days = [(today - timedelta(days=n)).isoformat() for n in range(GAME_DAYS - 1, -1, -1)]
        per_day = [{"day": day, "seconds": self.days.get(day, {}).get(title_id, 0.0)} for day in days]
        g = self.games.get(title_id) or {}
        o = self.open if self.open and self.open["title_id"] == title_id and self.open["seconds"] > 0 else None
        recent = [_panel(s) for s in reversed(self.sessions) if s["title_id"] == title_id]
        if o:
            recent.insert(0, {"title_id": title_id, "name": o.get("name"), "start": o["start"], "end": o["last"],
                              "seconds": o["seconds"], "open": True, "playing": self.active == title_id})
        return {
            "seconds": g.get("seconds", 0.0), "sessions": g.get("sessions", 0) + (1 if o else 0),
            "first": g.get("first"), "last": g.get("last"),
            "week": round(sum(d["seconds"] for d in per_day[-7:]), 1),
            "month": round(sum(d["seconds"] for d in per_day), 1),
            "days": per_day, "recent": recent[:GAME_SESSIONS],
        }

    # ── internals ──────────────────────────────────────────────────────────────

    def _add(self, title_id: str, start: datetime, end: datetime) -> None:
        """Count [start, end) for the game, split at local midnight into the per-day totals."""
        self.games[title_id]["seconds"] = round(self.games[title_id]["seconds"] + (end - start).total_seconds(), 1)
        while start < end:
            local = self._to_local(start)
            midnight = datetime.combine(local.date() + timedelta(days=1), time(0), tzinfo=local.tzinfo)
            part_end = min(end, midnight)
            day, secs = local.date().isoformat(), (part_end - start).total_seconds()
            per_game = self.days.setdefault(day, {})
            per_game[title_id] = round(per_game.get(title_id, 0.0) + secs, 1)
            if self.open is not None and self.open["title_id"] == title_id:
                o_days = self.open.setdefault("days", {})
                o_days[day] = round(o_days.get(day, 0.0) + secs, 1)
            start = part_end

    def _session_days(self, s: dict[str, Any]) -> dict[str, float]:
        """Where a session's seconds were counted, per local day. Sessions record it; any part they don't (kept
        before days were recorded) is spread over the local days by how much of [start, end] fell on each."""
        days = {day: secs for day, secs in (s.get("days") or {}).items() if secs > 0}
        rest = s["seconds"] - sum(days.values())
        if rest <= 0.05:
            return days
        start, end = _dt(s["start"]), _dt(s["end"])
        spans: dict[str, float] = {}
        while start < end:
            local = self._to_local(start)
            midnight = datetime.combine(local.date() + timedelta(days=1), time(0), tzinfo=local.tzinfo)
            part_end = min(end, midnight)
            spans[local.date().isoformat()] = (part_end - start).total_seconds()
            start = part_end
        wall = sum(spans.values())
        if not wall:
            spans, wall = {self._to_local(_dt(s["start"])).date().isoformat(): 1.0}, 1.0
        for day, span in spans.items():
            days[day] = days.get(day, 0.0) + rest * span / wall
        return days

    def _subtract(self, s: dict[str, Any]) -> None:
        tid = s["title_id"]
        for day, secs in self._session_days(s).items():
            per_game = self.days.get(day)
            if not per_game or tid not in per_game:
                continue
            left = round(per_game[tid] - secs, 1)
            if left > 0:
                per_game[tid] = left
            else:
                del per_game[tid]
                if not per_game:
                    del self.days[day]
        game = self.games.get(tid)
        if game is not None:
            game["seconds"] = max(0.0, round(game["seconds"] - s["seconds"], 1))

    def _fix_last(self, title_id: str) -> None:
        """Last played = the game's newest session left; a game with no time and no session left is dropped."""
        game = self.games.get(title_id)
        if game is None:
            return
        ends = [s["end"] for s in self.sessions if s["title_id"] == title_id]
        if self.open is not None and self.open["title_id"] == title_id:
            ends.append(self.open["last"])
        if ends:
            game["last"] = max(ends, key=_dt)
        elif game["seconds"] <= 0 and game["sessions"] <= 0:
            del self.games[title_id]

    def _close(self) -> bool:
        o, self.open = self.open, None
        if o is None:
            return False
        if self.active == o["title_id"]:
            self.active = None
        if o["seconds"] <= 0:
            return False
        self.sessions.append({"title_id": o["title_id"], "name": o.get("name"), "start": o["start"],
                              "end": o["last"], "seconds": o["seconds"], "days": o.get("days") or {}})
        del self.sessions[:-SESSIONS_KEPT]
        self.games[o["title_id"]]["sessions"] += 1
        return True


# ── HA glue ────────────────────────────────────────────────────────────────────

@dataclass
class _Runtime:
    entry: ConfigEntry
    store: Store
    book: PlayTimeBook
    day: date


def runtime(hass: HomeAssistant, entry_id: str) -> _Runtime | None:
    data = hass.data.get(DOMAIN, {}).get(entry_id)
    return data.get("play_time") if isinstance(data, dict) else None


def _store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, _STORE_VERSION, f"{DOMAIN}.play_time.{entry_id}")


async def async_setup(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Before game_session.async_setup, so the first game_started finds the book."""
    store = _store(hass, entry.entry_id)
    book = PlayTimeBook(await store.async_load())
    now = dt_util.utcnow()
    rt = _Runtime(entry, store, book, book.local_day(now))
    hass.data[DOMAIN][entry.entry_id]["play_time"] = rt
    if book.expire(now):  # HA was down past the 30 min
        _changed(hass, rt, soon=True)
    book.prune(now)
    entry_id = entry.entry_id
    entry.async_on_unload(async_dispatcher_connect(
        hass, game_session.signal_game_started(entry_id), partial(_on_started, hass, rt)))
    entry.async_on_unload(async_dispatcher_connect(
        hass, game_session.signal_game_left(entry_id), partial(_on_left, hass, rt)))
    entry.async_on_unload(async_track_time_interval(hass, partial(_on_tick, hass, rt), TICK))
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, partial(_on_stop, hass, rt)))
    _register_once(hass)


async def async_unload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Options save / reload: count up to now and write it before the next setup reads the store."""
    rt = runtime(hass, entry.entry_id)
    if rt is not None:
        rt.book.accrue(dt_util.utcnow())
        await rt.store.async_save(rt.book.to_store())


async def async_remove(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Entry deleted: its play time goes with it."""
    await _store(hass, entry.entry_id).async_remove()


@callback
def _changed(hass: HomeAssistant, rt: _Runtime, soon: bool = False) -> None:
    rt.store.async_delay_save(rt.book.to_store, 1 if soon else _SAVE_DELAY)
    async_dispatcher_send(hass, signal_updated(rt.entry.entry_id))


@callback
def _on_started(hass: HomeAssistant, rt: _Runtime, payload: dict[str, Any]) -> None:
    closed = rt.book.start(payload["title_id"], payload.get("name"), payload["started"])
    _changed(hass, rt, soon=closed)


@callback
def _on_left(hass: HomeAssistant, rt: _Runtime, payload: dict[str, Any]) -> None:
    if payload.get("background"):  # a game that was already paused: no time to add
        return
    rt.book.stop(payload["ended"])
    _changed(hass, rt)


@callback
def _on_tick(hass: HomeAssistant, rt: _Runtime, now: datetime) -> None:
    counted = rt.book.accrue(now)
    closed = rt.book.expire(now)
    day = rt.book.local_day(now)
    new_day = day != rt.day
    if new_day:  # Play time today goes back to 0
        rt.day = day
        rt.book.prune(now)
    if counted or closed or new_day:
        _changed(hass, rt, soon=closed)


@callback
def _on_stop(hass: HomeAssistant, rt: _Runtime, _event) -> None:
    """HA stopping: count up to now; Store writes pending saves at the final write."""
    if rt.book.accrue(dt_util.utcnow()):
        rt.store.async_delay_save(rt.book.to_store, 0)


# ── Panel API (admin only, like the panel) ─────────────────────────────────────

@websocket_api.websocket_command({vol.Required("type"): "ps4_goldhen/play_time", vol.Required("entry_id"): str})
@websocket_api.require_admin
@websocket_api.async_response
async def _ws_play_time(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    rt = runtime(hass, msg["entry_id"])
    if rt is None:
        connection.send_error(msg["id"], "play_time_error", "Unknown PS4")
        return
    now = dt_util.utcnow()
    rt.book.accrue(now)
    connection.send_result(msg["id"], rt.book.summary(now))


@websocket_api.websocket_command({
    vol.Required("type"): "ps4_goldhen/play_time/delete_session", vol.Required("entry_id"): str,
    vol.Required("title_id"): str, vol.Required("start"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def _ws_delete_session(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    rt = runtime(hass, msg["entry_id"])
    if rt is None:
        connection.send_error(msg["id"], "play_time_error", "Unknown PS4")
        return
    now = dt_util.utcnow()
    rt.book.accrue(now)
    result = rt.book.delete_session(msg["title_id"], msg["start"])
    if result == "playing":
        connection.send_error(msg["id"], "play_time_error", "That game is on screen now: its session is still counting")
        return
    if result == "unknown":
        connection.send_error(msg["id"], "play_time_error", "That session isn't in HA's play time any more")
        return
    _changed(hass, rt, soon=True)
    connection.send_result(msg["id"], rt.book.summary(now))


def _register_once(hass: HomeAssistant) -> None:
    flag = f"{DOMAIN}_play_time_registered"
    if not hass.data.get(flag):
        websocket_api.async_register_command(hass, _ws_play_time)
        websocket_api.async_register_command(hass, _ws_delete_session)
        hass.data[flag] = True
