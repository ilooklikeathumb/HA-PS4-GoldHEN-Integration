"""Console power state (on / rest / off) from SceSystemStateMgr klog lines.

Lines below are verbatim from a console's klog (PS4 Pro, FW 11.00, GoldHEN 2.4b18.12).
"""
import ast
from collections import deque
import logging
from pathlib import Path
import re
from typing import Any, Callable
import unittest

ROOT = Path(__file__).resolve().parents[1]
INIT = ROOT / "custom_components/ps4_goldhen/__init__.py"
CONST = ROOT / "custom_components/ps4_goldhen/const.py"


def load_state_machine():
    """Exec const.py, the module-level regexes/constants and KlogStateMachine from __init__.py — no HA needed."""
    ns: dict[str, Any] = {"re": re, "deque": deque, "Any": Any, "Callable": Callable,
                          "_LOGGER": logging.getLogger("klog-power-test")}
    exec(compile(CONST.read_text(), str(CONST), "exec"), ns)
    keep = []
    for node in ast.parse(INIT.read_text()).body:
        if isinstance(node, ast.Assign) and all(
            isinstance(t, ast.Name)
            and t.id.startswith(("_KLOG_", "_SYSTEM_STATE", "_REST_", "_FROZEN_", "_HOME_SCREEN", "_TITLE_ID"))
            for t in node.targets
        ):
            keep.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name == "_is_real_game_title_id":
            keep.append(node)
        elif isinstance(node, ast.ClassDef) and node.name == "KlogStateMachine":
            keep.append(node)
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(INIT), "exec"), ns)
    return ns


NS = load_state_machine()
KlogStateMachine = NS["KlogStateMachine"]
GRACE = NS["_REST_HEARTBEAT_GRACE"]

WAKE = [
    "<118>[SceSystemStateMgr] Wake Up Request",
    "<118>[SceSystemStateMgr] Trigger Code: REMOTE_PLAY",
    "<118>[SceSystemStateMgr] State Change: WORKING",
]
GAME_FOCUS = "<118>[SL] AppFocusChanged [NPXS20001] -> [CUSA90007]"
ENTER_REST = [
    "<118>[SceSystemStateMgr] Enter Standby Mode Request from ShellUI",
    "<118>[SceSystemStateMgr] Keeping MAIN_ON_STANDBY (BGFT 1, SaveData 27, Update 0, BgDailyChecker 0, EventService 0, PatchChecker 0, vshUpdate 0, appInstaller 0)",
    "<118>[SceSystemStateMgr] USB Charge: on (no timeout)",
    "<118>[SceSystemStateMgr] State Change: MAIN_ON_STANDBY",
    "<118>[SceSystemStateMgr] Trigger Code: MISC",
]
SHELLUI_RELAUNCH_IN_REST = "<118>[SL] AppFocusChanged [NPXS20001] -> [NPXS20001]"
KEEPING = "<118>[SceSystemStateMgr] Keeping MAIN_ON_STANDBY (BGFT 1, SaveData 0, Update 0, BgDailyChecker 0, EventService 0, PatchChecker 0, vshUpdate 0, appInstaller 0)"
IDLE = "<118>[SceSystemStateMgr] No user input for 60 seconds"
DEEP_REST = "<118>[SceSystemStateMgr] State Change: SUSPEND_ON_GOING"
POWER_MODE = "<118>[SceSystemStateMgr] Power Mode Change: NAVIGATION"
SHUTDOWN = "<118>[SceSystemStateMgr] State Change: SHUTDOWN_ON_GOING"
# rest from a game, in the console's order: the power-mode line comes in the same second as the state change, the
# first heartbeat ~13 s later
REST_FROM_GAME = [
    "<118>[SceSystemStateMgr] No user input for 180 seconds",
    "<118>[SceSystemStateMgr] Enter Standby Mode Request from ShellUI",
    "<118>[SceSystemStateMgr] State Change: MAIN_ON_STANDBY",
    "<118>[SceSystemStateMgr] Trigger Code: MISC",
    "<118>[SceSystemStateMgr] Power Mode Change: NAVIGATION",
    "<118>[SL] AppFocusChanged [CUSA90007] -> [invalid_title]",
    "<118>[SceLncService] Num. of logged-in users is 1",
    "<118>[SL] AppFocusChanged [invalid_title] -> [NPXS20001]",
    "<118>[SceSystemStateMgr] Keeping MAIN_ON_STANDBY (BGFT 0, SaveData 8, Update 0, BgDailyChecker 0, EventService 0, PatchChecker 0, vshUpdate 0, appInstaller 0)",
    "<118>[SceSystemStateMgr] State Change: SUSPEND_ON_GOING",
]


def feed(sm, lines):
    for line in lines:
        sm.ingest(line)


class PowerStateTests(unittest.TestCase):
    def setUp(self):
        self.sm = KlogStateMachine()
        self.sm.klog_connected = True
        self.sm.on_klog_connected(0.0)

    def test_wake_then_game_then_rest_clears_game(self):
        feed(self.sm, WAKE + [GAME_FOCUS])
        self.assertEqual(self.sm.power_state, "on")
        self.assertEqual(self.sm.power_trigger, "REMOTE_PLAY")
        self.assertEqual(self.sm.current_title_id, "CUSA90007")
        feed(self.sm, ENTER_REST)
        snap = self.sm.snapshot()
        self.assertEqual(snap["power_state"], "rest")
        self.assertIsNone(snap["title_id"])
        self.assertEqual(snap["power_trigger"], "MISC")

    def test_shellui_relaunch_in_rest_does_not_flip_to_on(self):
        feed(self.sm, ENTER_REST + [SHELLUI_RELAUNCH_IN_REST, IDLE, KEEPING])
        self.assertEqual(self.sm.power_state, "rest")
        self.assertIsNone(self.sm.current_title_id)

    def test_idle_timer_is_not_a_power_signal(self):
        feed(self.sm, WAKE + [IDLE])
        self.assertEqual(self.sm.power_state, "on")
        feed(self.sm, ENTER_REST + [IDLE])
        self.assertEqual(self.sm.power_state, "rest")

    def test_deep_rest_stays_rest_after_klog_drops(self):
        feed(self.sm, ENTER_REST + [DEEP_REST])
        self.sm.klog_connected = False  # socket reset by the PS4 ~40 s later
        self.assertFalse(self.sm.tick(1000.0))
        self.assertEqual(self.sm.power_state, "rest")

    def test_keeping_line_alone_means_rest(self):  # HA (re)connects mid-rest
        self.assertTrue(self.sm.ingest(KEEPING))
        self.assertEqual(self.sm.power_state, "rest")
        self.assertFalse(self.sm.ingest(KEEPING))  # repeat every 60 s: no change event

    def test_power_mode_change_means_on(self):  # HA joins a running console
        self.assertTrue(self.sm.ingest(POWER_MODE))
        self.assertEqual(self.sm.power_state, "on")

    def test_rest_from_a_game_stays_rest(self):
        feed(self.sm, WAKE + [GAME_FOCUS])
        rest_at = REST_FROM_GAME.index("<118>[SceSystemStateMgr] State Change: MAIN_ON_STANDBY")
        for i, line in enumerate(REST_FROM_GAME):
            self.sm.ingest(line)
            with self.subTest(line=line):
                self.assertEqual(self.sm.power_state, "on" if i < rest_at else "rest")
        self.assertIsNone(self.sm.current_title_id)
        self.assertEqual(self.sm.last_reason, "state_change_main_on_standby")

    def test_power_mode_change_after_a_reconnect_means_on(self):  # wake from deep rest: klog joins after WORKING
        feed(self.sm, ENTER_REST + [DEEP_REST])
        self.sm.on_klog_connected(100.0)
        self.assertTrue(self.sm.ingest(POWER_MODE))
        self.assertEqual(self.sm.power_state, "on")

    def test_power_mode_change_after_a_restored_rest_means_on(self):  # HA restarted during rest, then a wake
        sm = KlogStateMachine()
        sm.restore_power_state("rest")
        sm.on_klog_connected(0.0)
        self.assertTrue(sm.ingest(POWER_MODE))
        self.assertEqual(sm.power_state, "on")

    def test_wake_on_the_same_connection_means_on(self):
        feed(self.sm, REST_FROM_GAME[:5] + WAKE)
        self.assertEqual(self.sm.power_state, "on")
        self.assertFalse(self.sm.ingest(POWER_MODE))
        self.assertEqual(self.sm.power_state, "on")

    def test_game_focus_means_on_even_if_working_line_missed(self):
        feed(self.sm, ENTER_REST)
        self.assertTrue(self.sm.ingest(GAME_FOCUS))
        self.assertEqual(self.sm.power_state, "on")
        self.assertEqual(self.sm.current_title_id, "CUSA90007")

    def test_shutdown_means_off(self):
        feed(self.sm, WAKE + [GAME_FOCUS, SHUTDOWN])
        self.assertEqual(self.sm.power_state, "off")
        self.assertIsNone(self.sm.current_title_id)

    def test_live_shutdown_stays_off(self):  # the 90 s rule must not flip a live-seen OFF back to on
        feed(self.sm, WAKE + [GAME_FOCUS, SHUTDOWN, "<118>[SceSystemStateMgr] Trigger Code: MISC"])
        self.assertFalse(self.sm.tick(10 * GRACE))
        self.assertEqual(self.sm.power_state, "off")

    def test_unknown_state_name_ignored(self):
        feed(self.sm, WAKE)
        self.assertFalse(self.sm.ingest("<118>[SceSystemStateMgr] State Change: INITIALIZING"))
        self.assertEqual(self.sm.power_state, "on")


class ChooseUserScreenTests(unittest.TestCase):
    """Lines verbatim from a 12.00 Pro's klog: HA wake → Remote Play login."""

    WELCOME = [
        "<118>[SceSystemStateMgr] State Change: WORKING",
        "<118>[SceLncService] Num. of logged-in users is 0",
        "<118>[AutoLogin] Start",
        "<118>[AutoLogin] End(2)",
        "<118>[Theme/I] : OnLogin : ffffffff",
        "<118>[UserSelectScene] CurrentSceneState : NoDevice",
    ]
    RP_LOGIN = "<118>[Theme/I] : OnLogin : 10000001"
    LAUNCH_COUNT = "<118>[SceLncService] Num. of logged-in users is 1"

    def setUp(self):
        self.sm = KlogStateMachine()
        self.sm.klog_connected = True
        self.sm.on_klog_connected(0.0)

    def test_wake_lands_on_choose_user_screen(self):
        feed(self.sm, ENTER_REST + self.WELCOME)
        snap = self.sm.snapshot()
        self.assertEqual(snap["power_state"], "on")
        self.assertTrue(snap["no_user_logged_in"])

    def test_login_clears_it(self):
        feed(self.sm, self.WELCOME)
        self.assertTrue(self.sm.ingest(self.RP_LOGIN))  # changed → coordinator update
        self.assertFalse(self.sm.no_user_logged_in)

    def test_logged_in_count_clears_it(self):
        feed(self.sm, self.WELCOME + [self.LAUNCH_COUNT])
        self.assertFalse(self.sm.no_user_logged_in)

    def test_nobody_onlogin_is_not_a_login(self):
        feed(self.sm, self.WELCOME[:2])
        self.assertFalse(self.sm.ingest("<118>[Theme/I] : OnLogin : ffffffff"))
        self.assertTrue(self.sm.no_user_logged_in)

    def test_rest_resets_it(self):
        feed(self.sm, self.WELCOME + ENTER_REST)
        self.assertFalse(self.sm.no_user_logged_in)

    def test_login_user_kept_through_rest(self):  # the media browser shows this user's folders
        feed(self.sm, self.WELCOME)
        self.assertIsNone(self.sm.snapshot()["login_user_id"])  # ffffffff = nobody
        feed(self.sm, [self.RP_LOGIN] + ENTER_REST + self.WELCOME)
        self.assertEqual(self.sm.snapshot()["login_user_id"], "10000001")

    def test_other_user_login_is_a_change(self):
        feed(self.sm, self.WELCOME + [self.RP_LOGIN])
        self.assertTrue(self.sm.ingest("<118>[Theme/I] : OnLogin : 1A2B3C10"))
        self.assertEqual(self.sm.login_user_id, "1a2b3c10")
        self.assertFalse(self.sm.ingest("<118>[Theme/I] : OnLogin : 1a2b3c10"))


class HeartbeatGraceTests(unittest.TestCase):
    """Wake from deep rest: 'State Change: WORKING' can be emitted before klog reconnects."""

    def setUp(self):
        self.sm = KlogStateMachine()
        feed(self.sm, ENTER_REST + [DEEP_REST])
        self.sm.klog_connected = False

    def reconnect(self, at):
        self.sm.klog_connected = True
        self.sm.on_klog_connected(at)

    def test_reconnect_without_rest_heartbeat_becomes_on(self):
        self.reconnect(100.0)
        self.assertFalse(self.sm.tick(100.0 + GRACE - 1))
        self.assertEqual(self.sm.power_state, "rest")
        self.assertTrue(self.sm.tick(100.0 + GRACE))
        self.assertEqual(self.sm.power_state, "on")
        self.assertEqual(self.sm.last_reason, "klog_up_no_rest_heartbeat")

    def test_reconnect_into_main_on_standby_stays_rest(self):  # maintenance wake / download in rest
        self.reconnect(100.0)
        self.sm.ingest(KEEPING)
        self.assertFalse(self.sm.tick(100.0 + 10 * GRACE))
        self.assertEqual(self.sm.power_state, "rest")

    def test_heartbeat_before_reconnect_does_not_count(self):
        self.sm.ingest(KEEPING)
        self.reconnect(100.0)
        self.assertTrue(self.sm.tick(100.0 + GRACE))

    def test_grace_covers_the_60s_heartbeat(self):
        self.assertGreater(GRACE, 60)


class NotRespondingTests(unittest.TestCase):
    """On, klog silent, no DDP reply (the caller's checks are a minute apart): frozen."""

    def setUp(self):
        self.sm = KlogStateMachine()
        self.sm.klog_connected = True
        self.sm.on_klog_connected(0.0)
        feed(self.sm, WAKE + [GAME_FOCUS])

    def flag(self):
        self.sm.on_ddp_silence_check(None)
        self.assertTrue(self.sm.on_ddp_silence_check(None))

    def test_two_misses_in_a_row(self):
        self.assertFalse(self.sm.on_ddp_silence_check(None))
        self.assertFalse(self.sm.snapshot()["not_responding"])
        self.assertTrue(self.sm.on_ddp_silence_check(None))
        snap = self.sm.snapshot()
        self.assertTrue(snap["not_responding"])
        self.assertEqual(snap["power_state"], "on")
        self.assertEqual(snap["state_reason"], "ddp_silent_klog_silent")
        self.assertFalse(self.sm.on_ddp_silence_check(None))  # already flagged: no change event

    def test_a_reply_between_misses_starts_over(self):
        for code in (None, 200, None):
            self.sm.on_ddp_silence_check(code)
        self.assertFalse(self.sm.not_responding)

    def test_klog_between_misses_starts_over(self):
        self.sm.on_ddp_silence_check(None)
        self.assertFalse(self.sm.on_klog_heard())
        self.assertFalse(self.sm.on_ddp_silence_check(None))
        self.assertFalse(self.sm.not_responding)

    def test_a_reply_clears_it(self):
        self.flag()
        self.assertTrue(self.sm.on_ddp_silence_check(200))
        self.assertFalse(self.sm.not_responding)
        self.assertFalse(self.sm.on_ddp_silence_check(200))

    def test_klog_data_clears_it(self):
        self.flag()
        self.assertTrue(self.sm.on_klog_heard())
        self.assertFalse(self.sm.not_responding)
        self.assertFalse(self.sm.on_klog_heard())

    def test_a_reconnect_clears_it(self):
        self.flag()
        self.sm.on_klog_connected(500.0)
        self.assertFalse(self.sm.not_responding)

    def test_ddp_standby_means_rest(self):
        self.assertTrue(self.sm.on_ddp_silence_check(620))
        self.assertEqual(self.sm.power_state, "rest")
        self.assertIsNone(self.sm.current_title_id)
        self.assertFalse(self.sm.not_responding)

    def test_rest_or_off_clears_it(self):
        for lines in (ENTER_REST, [SHUTDOWN]):
            with self.subTest(lines=lines[0]):
                self.setUp()
                self.flag()
                feed(self.sm, lines)
                self.assertFalse(self.sm.not_responding)
                self.assertNotEqual(self.sm.power_state, "on")

    def test_only_while_on(self):
        for power_lines in (ENTER_REST, [SHUTDOWN]):
            with self.subTest(lines=power_lines[0]):
                sm = KlogStateMachine()
                feed(sm, power_lines)
                self.assertFalse(sm.on_ddp_silence_check(None))
                self.assertFalse(sm.on_ddp_silence_check(None))
                self.assertFalse(sm.not_responding)
        sm = KlogStateMachine()  # unknown
        sm.on_ddp_silence_check(None)
        self.assertFalse(sm.on_ddp_silence_check(None))


class UnreachableTests(unittest.TestCase):
    """Fully off = no ARP reply → connect fails with EHOSTUNREACH. Rest still answers and refuses (111)."""

    def test_unreachable_means_off(self):
        sm = KlogStateMachine()
        feed(sm, WAKE + [GAME_FOCUS])
        sm.klog_connected = False
        self.assertTrue(sm.on_klog_unreachable())
        self.assertEqual(sm.power_state, "off")
        self.assertIsNone(sm.current_title_id)
        self.assertFalse(sm.on_klog_unreachable())  # retried every 10 s: no change event

    def test_cold_boot_after_off_becomes_on(self):  # power on + GoldHEN loaded → klog up, no rest heartbeat
        sm = KlogStateMachine()
        sm.on_klog_unreachable()
        sm.klog_connected = True
        sm.on_klog_connected(100.0)
        self.assertTrue(sm.tick(100.0 + GRACE))
        self.assertEqual(sm.power_state, "on")


class RefusedAfterDropTests(unittest.TestCase):
    """A menu Restart logs no shutdown line: klog drops (ETIMEDOUT / EOF), then the console refuses it (111) until
    GoldHEN is loaded again. Rest refuses too, so DDP decides."""

    def dropped(self):
        sm = KlogStateMachine()
        sm.klog_connected = True
        sm.on_klog_connected(0.0)
        feed(sm, WAKE + [GAME_FOCUS])
        sm.klog_connected = False
        sm.on_klog_disconnected()
        return sm

    def test_no_ddp_reply_means_off(self):
        sm = self.dropped()
        self.assertTrue(sm.dropped_while_on)
        self.assertTrue(sm.on_klog_refused(None))
        snap = sm.snapshot()
        self.assertEqual((snap["power_state"], snap["title_id"], snap["suspended_title_id"]), ("off", None, None))
        self.assertEqual(sm.last_reason, "klog_refused_after_drop")
        self.assertFalse(sm.dropped_while_on)

    def test_ddp_on_still_means_off(self):  # on without GoldHEN shows off, as after a cold boot
        sm = self.dropped()
        self.assertTrue(sm.on_klog_refused(200))
        self.assertEqual(sm.power_state, "off")

    def test_ddp_standby_means_rest_and_unknown_suspended(self):
        sm = self.dropped()
        self.assertTrue(sm.on_klog_refused(620))
        self.assertEqual((sm.power_state, sm.current_title_id), ("rest", None))
        self.assertEqual(sm.last_reason, "klog_refused_ddp_rest")
        self.assertFalse(sm.suspended_known)  # HA didn't see the rest begin: turn on sends the resume payload

    def test_only_the_first_refusal_counts(self):  # retried every 10 s
        sm = self.dropped()
        sm.on_klog_refused(None)
        sm.on_klog_disconnected()
        self.assertFalse(sm.dropped_while_on)
        self.assertFalse(sm.on_klog_refused(None))

    def test_a_failed_connect_in_between_keeps_it(self):  # a connect timeout before the first refusal
        sm = self.dropped()
        sm.on_klog_disconnected()
        self.assertTrue(sm.on_klog_refused(None))

    def test_rest_seen_before_the_drop_changes_nothing(self):
        sm = KlogStateMachine()
        sm.klog_connected = True
        sm.on_klog_connected(0.0)
        feed(sm, WAKE + ENTER_REST)
        sm.on_klog_disconnected()
        self.assertFalse(sm.on_klog_refused(None))
        self.assertEqual(sm.power_state, "rest")

    def test_reconnect_clears_it(self):  # a dropped socket, then klog right back (another client, a blip)
        sm = self.dropped()
        sm.on_klog_connected(100.0)
        self.assertFalse(sm.on_klog_refused(None))
        self.assertEqual((sm.power_state, sm.current_title_id), ("on", "CUSA90007"))

    def test_refused_before_any_connect_changes_nothing(self):  # HA started while the console runs without GoldHEN
        sm = KlogStateMachine()
        sm.on_ddp_status(200, None)
        sm.on_klog_disconnected()
        self.assertFalse(sm.on_klog_refused(None))
        self.assertEqual(sm.power_state, "on")

    def test_klog_back_after_the_restart_is_a_wake(self):
        sm = self.dropped()
        sm.on_klog_refused(None)
        sm.klog_connected = True
        sm.on_klog_connected(200.0)
        self.assertTrue(sm.tick(200.0 + GRACE))
        self.assertEqual(sm.power_state, "on")
        self.assertIsNone(sm.current_title_id)


class StaleKlogTests(unittest.TestCase):
    """DDP said on while klog still said rest (woke from deep rest without HA)."""

    def test_ddp_on_after_deep_rest_means_on(self):
        sm = KlogStateMachine()
        feed(sm, WAKE + [GAME_FOCUS] + ENTER_REST + [DEEP_REST])
        self.assertTrue(sm.on_ddp_on())
        self.assertEqual(sm.power_state, "on")
        self.assertEqual(sm.last_reason, "ddp_on_klog_stale")
        self.assertIsNone(sm.current_title_id)  # the game comes back with klog's next AppFocusChanged
        self.assertFalse(sm.on_ddp_on())  # already on: no change event

    def test_rest_after_reconnect_still_wins(self):
        sm = KlogStateMachine()
        feed(sm, ENTER_REST)
        sm.on_ddp_on()
        sm.on_klog_connected(100.0)
        feed(sm, [KEEPING])
        self.assertEqual(sm.power_state, "rest")


class DdpStatusTests(unittest.TestCase):
    """Power + running game from DDP at setup / klog connect (title lost after an HA restart)."""

    def test_restart_mid_game_gets_the_title(self):
        sm = KlogStateMachine()
        sm.on_klog_connected(100.0)
        self.assertTrue(sm.on_ddp_status(200, "CUSA90005"))
        self.assertEqual((sm.power_state, sm.current_title_id), ("on", "CUSA90005"))
        self.assertEqual(sm.last_reason, "ddp_running_app")

    def test_home_screen_only_power(self):
        sm = KlogStateMachine()
        self.assertTrue(sm.on_ddp_status(200, None))
        self.assertEqual((sm.power_state, sm.current_title_id), ("on", None))
        self.assertEqual(sm.last_reason, "ddp_on_at_connect")
        self.assertFalse(sm.on_ddp_status(200, None))  # nothing new: no update event
        self.assertFalse(sm.on_ddp_status(200, "NPXS20001"))  # a system app isn't a game

    def test_klog_title_wins(self):
        sm = KlogStateMachine()
        feed(sm, WAKE + [GAME_FOCUS])
        self.assertFalse(sm.on_ddp_status(200, "CUSA90005"))
        self.assertEqual(sm.current_title_id, "CUSA90007")

    def test_game_behind_the_home_screen_stays_there(self):  # DDP names a game in the background too
        sm = KlogStateMachine()
        sm.on_klog_connected(0.0)
        feed(sm, WAKE + [GAME_FOCUS, HOME_FOCUS])
        sm.on_klog_connected(100.0)  # klog reconnected
        self.assertFalse(sm.on_ddp_status(200, "CUSA90007"))
        self.assertEqual((sm.current_title_id, sm.suspended_title_id), (None, "CUSA90007"))

    def test_rest_ignored(self):
        sm = KlogStateMachine()
        sm.restore_power_state("rest")
        self.assertFalse(sm.on_ddp_status(620, None))
        self.assertEqual(sm.power_state, "rest")

    def test_rest_seen_on_this_connection_wins(self):
        sm = KlogStateMachine()
        sm.on_klog_connected(100.0)
        feed(sm, [KEEPING])
        self.assertFalse(sm.on_ddp_status(200, "CUSA90005"))  # a stale reply racing the rest line
        self.assertEqual((sm.power_state, sm.current_title_id), ("rest", None))

    def test_restored_rest_overridden_by_ddp_on(self):
        # HA restarted during rest, then a controller woke the console before klog reconnected
        sm = KlogStateMachine()
        sm.restore_power_state("rest")
        sm.on_klog_connected(100.0)
        self.assertTrue(sm.on_ddp_status(200, "CUSA90006"))
        self.assertEqual((sm.power_state, sm.current_title_id), ("on", "CUSA90006"))


class RestoreTests(unittest.TestCase):
    def test_restore_rest_only_when_unknown(self):
        sm = KlogStateMachine()
        sm.restore_power_state("rest")
        self.assertEqual(sm.power_state, "rest")
        sm2 = KlogStateMachine()
        feed(sm2, WAKE)
        sm2.restore_power_state("rest")
        self.assertEqual(sm2.power_state, "on")

    def test_restore_ignores_none_and_on(self):
        sm = KlogStateMachine()
        sm.restore_power_state(None)
        sm.restore_power_state("on")
        self.assertIsNone(sm.power_state)


HOME_FOCUS = "<118>[SL] AppFocusChanged [CUSA90007] -> [NPXS20001]"


class SuspendedKnownTests(unittest.TestCase):
    """`suspended_known`: HA saw the console turn on and go into rest, so `suspended_title_id` is all rest left
    suspended (turn on skips the resume payload when that's nothing)."""

    def watched(self):
        sm = KlogStateMachine()
        sm.klog_connected = True
        sm.on_klog_connected(0.0)
        feed(sm, [KEEPING] + WAKE)  # HA joined in rest, then saw the wake
        return sm

    def test_rest_from_the_home_screen_knows_nothing_is_suspended(self):
        sm = self.watched()
        feed(sm, ENTER_REST)
        snap = sm.snapshot()
        self.assertEqual((snap["power_state"], snap["suspended_known"], snap["suspended_title_id"]),
                         ("rest", True, None))

    def test_rest_from_a_game_knows_the_game(self):
        sm = self.watched()
        feed(sm, [GAME_FOCUS] + REST_FROM_GAME)
        self.assertEqual((sm.suspended_known, sm.suspended_title_id), (True, "CUSA90007"))

    def test_game_left_behind_the_home_screen_is_known(self):  # PS button, then rest from the home screen
        sm = self.watched()
        feed(sm, [GAME_FOCUS, HOME_FOCUS] + ENTER_REST)
        self.assertEqual((sm.suspended_known, sm.suspended_title_id), (True, "CUSA90007"))

    def test_ha_joined_while_on_is_unknown(self):  # a game suspended before HA joined would be invisible
        sm = KlogStateMachine()
        feed(sm, [POWER_MODE] + ENTER_REST)
        self.assertEqual((sm.power_state, sm.suspended_known), ("rest", False))

    def test_ha_joined_in_rest_is_unknown(self):
        sm = KlogStateMachine()
        feed(sm, [KEEPING])
        self.assertEqual((sm.power_state, sm.suspended_known), ("rest", False))

    def test_off_is_unknown_and_a_cold_boot_counts_as_seen(self):
        sm = self.watched()
        sm.klog_connected = False
        sm.on_klog_unreachable()
        self.assertEqual((sm.power_state, sm.suspended_known), ("off", False))
        sm.klog_connected = True
        sm.on_klog_connected(100.0)
        sm.tick(100.0 + GRACE)  # power on + GoldHEN loaded: klog up, no rest heartbeat
        feed(sm, ENTER_REST)
        self.assertEqual((sm.suspended_known, sm.suspended_title_id), (True, None))

    def test_next_wake_keeps_it_until_the_next_rest(self):  # turn on reads it after the wake + login
        sm = self.watched()
        feed(sm, [GAME_FOCUS] + REST_FROM_GAME + WAKE)
        self.assertEqual((sm.power_state, sm.suspended_known, sm.suspended_title_id), ("on", True, "CUSA90007"))


class SuspendedBehindAnAppTests(unittest.TestCase):
    """An app (Apollo, Spotify, Itemzflow…) runs next to the game suspended behind the home screen: opening or leaving
    it keeps that game suspended, so save backup still skips it and turn on still resumes it. Only a game taking focus
    replaces it. Order from a live capture (FW 9.03: Apollo opened over a suspended game, which later resumed in its
    own process)."""

    APP = "APOL00004"
    OTHER_GAME = "CUSA90005"

    def watched(self):
        sm = KlogStateMachine(runs_as_game=lambda tid: tid != self.APP)
        sm.klog_connected = True
        sm.on_klog_connected(0.0)
        feed(sm, [KEEPING] + WAKE + [GAME_FOCUS, HOME_FOCUS])  # game, then the PS button
        return sm

    def focus(self, old, new):
        return f"<118>[SL] AppFocusChanged [{old}] -> [{new}]"

    def test_app_in_front_keeps_the_game_suspended(self):
        sm = self.watched()
        feed(sm, [self.focus("NPXS20001", self.APP)])
        self.assertEqual((sm.current_title_id, sm.suspended_title_id), (self.APP, "CUSA90007"))

    def test_leaving_the_app_keeps_the_game_not_the_app(self):
        sm = self.watched()
        feed(sm, [self.focus("NPXS20001", self.APP), self.focus(self.APP, "NPXS20001")])
        self.assertEqual((sm.current_title_id, sm.suspended_title_id), (None, "CUSA90007"))

    def test_game_back_in_front_after_the_app(self):
        sm = self.watched()
        feed(sm, [self.focus("NPXS20001", self.APP), self.focus(self.APP, "NPXS20001"),
                  self.focus("NPXS20001", "CUSA90007")])
        self.assertEqual((sm.current_title_id, sm.suspended_title_id), ("CUSA90007", None))

    def test_rest_with_the_app_in_front_knows_the_game(self):  # turn on resumes the game
        sm = self.watched()
        feed(sm, [self.focus("NPXS20001", self.APP)] + ENTER_REST)
        self.assertEqual((sm.power_state, sm.suspended_known, sm.suspended_title_id), ("rest", True, "CUSA90007"))

    def test_app_closed_keeps_the_game(self):
        sm = self.watched()
        feed(sm, [self.focus("NPXS20001", self.APP), "<118>[SceShellCore] Game Close detected"])
        self.assertEqual((sm.current_title_id, sm.suspended_title_id), (None, "CUSA90007"))

    def test_another_game_replaces_it(self):
        sm = self.watched()
        feed(sm, [self.focus("NPXS20001", self.OTHER_GAME)])
        self.assertEqual((sm.current_title_id, sm.suspended_title_id), (self.OTHER_GAME, None))

    def test_an_app_alone_is_never_suspended(self):  # nothing for turn on to resume
        sm = KlogStateMachine(runs_as_game=lambda tid: tid != self.APP)
        sm.klog_connected = True
        sm.on_klog_connected(0.0)
        feed(sm, [KEEPING] + WAKE + [self.focus("NPXS20001", self.APP), self.focus(self.APP, "NPXS20001")]
             + ENTER_REST)
        self.assertEqual((sm.suspended_known, sm.suspended_title_id), (True, None))

    # live capture, FW 11.00: the "close application" screen from the home screen / the quick menu; the console kills
    # the closed title, then NPXS22010 (its dialog helper), then the screen goes back to the home screen
    def close_screen(self, tid, from_scene="QuickMenuScene : MenuScene"):
        return [
            f"<118>[SceShellUI] I/PSM.UI : OnFocusActiveSceneChanged [{from_scene}] -> [ApplicationExitScene : ApplicationExitScene]",
            "<118>[SceShellUI] I/PSM.UI :      Scene [ApplicationExitScene : ApplicationExitScene] : Alive",
            f"<118>[SceLncService] KillApp() appId={{0x60002a0e}}, withSuspend={{1}}, forceKill={{0}} killReason={{0}}",
            f"<118>[SceLncService] Start suspending {tid}",
            f"<118>[SceLncService] BlockingKill() appId={{0x60002a0e}}, titleId={{{tid}}}, is_coredumpFinished={{0}}, forceKill={{0}}",
            f"<118>[Syscore App] Kill App : 0x60002a0e {tid}",
            f"<118>[BGFT] [5140] GameSuspended({tid}, 7)",
            "<118>[SceLncService] BlockingKill() appId={0x60002b0f}, titleId={NPXS22010}, is_coredumpFinished={0}, forceKill={1}",
            "<118>[Syscore App] Kill App : 0x60002b0f NPXS22010",
            "<118>[SceShellUI] I/PSM.UI : OnFocusActiveSceneChanged [ApplicationExitScene : ApplicationExitScene] -> [ContentAreaScene : ContentAreaScene]",
        ]

    def test_closing_the_app_from_the_home_screen_keeps_the_game(self):
        sm = self.watched()
        feed(sm, [self.focus("NPXS20001", self.APP), self.focus(self.APP, "NPXS20001")] + self.close_screen(self.APP))
        self.assertEqual((sm.current_title_id, sm.suspended_title_id), (None, "CUSA90007"))

    def test_closing_the_game_clears_it(self):  # from inside the game: focus goes home first, then the kill
        sm = self.watched()
        lines = self.close_screen("CUSA90007")
        feed(sm, [self.focus("NPXS20001", "CUSA90007")] + lines[:3] + [self.focus("CUSA90007", "NPXS20001")] + lines[3:])
        self.assertEqual((sm.current_title_id, sm.suspended_title_id), (None, None))

    def test_closing_the_game_behind_the_app_from_the_home_screen_clears_it(self):
        sm = self.watched()
        feed(sm, [self.focus("NPXS20001", self.APP), self.focus(self.APP, "NPXS20001")]
             + self.close_screen("CUSA90007", "ContentAreaScene : ContentAreaScene"))
        self.assertEqual(sm.suspended_title_id, None)

    def test_close_screen_left_without_a_kill_keeps_the_game(self):  # live: opened, then left 6 s later
        sm = self.watched()
        lines = self.close_screen(self.APP, "ContentAreaScene : ContentAreaScene")
        feed(sm, lines[:2] + lines[-1:])
        self.assertEqual(sm.suspended_title_id, "CUSA90007")

    def test_exit_line_without_its_screen_opening_clears_it_as_before(self):  # e.g. HA joined mid-close
        sm = self.watched()
        feed(sm, self.close_screen(self.APP)[2:])
        self.assertEqual(sm.suspended_title_id, None)
        sm = self.watched()
        feed(sm, self.close_screen(self.APP)[:6])
        sm.on_klog_connected(1.0)  # a reconnect forgets the kills it saw
        feed(sm, self.close_screen(self.APP)[-1:])
        self.assertEqual(sm.suspended_title_id, None)

    def test_starting_an_app_over_the_game_is_no_close_screen(self):  # [LaunchWaitingSceneBody : ApplicationExitScene]
        sm = self.watched()
        feed(sm, [
            "<118>[SceShellUI] I/PSM.UI : OnFocusActiveSceneChanged [ContentAreaScene : ContentAreaScene] -> [LaunchWaitingSceneBody : ApplicationExitScene]",
            "<118>[SceLncService] Start suspending CUSA90007",
            "<118>[BGFT] [5140] GameSuspended(CUSA90007, 2)",
            "<118>[SceShellUI] I/PSM.UI : OnFocusActiveSceneChanged [LaunchWaitingSceneBody : ApplicationExitScene] -> [ContentAreaScene : ContentAreaScene]",
            self.focus("NPXS20001", self.APP),
        ])
        self.assertEqual((sm.current_title_id, sm.suspended_title_id), (self.APP, "CUSA90007"))

    def test_without_app_db_every_title_is_a_game(self):  # before the first app.db pull, as before
        sm = KlogStateMachine()
        feed(sm, WAKE + [GAME_FOCUS, HOME_FOCUS, self.focus("NPXS20001", self.APP)])
        self.assertIsNone(sm.suspended_title_id)


class InstalledNpxsTitleTests(unittest.TestCase):
    """Homebrew can take a system-style NPXS ID (the homebrew Store is NPXS39041). App.db listing it as installed
    makes it a title like any other; the console's own NPXS apps and the home screen stay the home screen."""

    STORE = "NPXS39041"

    def machine(self, installed=None):
        sm = KlogStateMachine(installed or (lambda tid: tid == self.STORE))
        feed(sm, WAKE)
        return sm

    def test_installed_npxs_app_takes_focus(self):
        sm = self.machine()
        feed(sm, [f"<118>[SL] AppFocusChanged [NPXS20001] -> [{self.STORE}]"])
        self.assertEqual((sm.current_title_id, sm.last_reason), (self.STORE, "sl_focus_game"))
        feed(sm, [f"<118>[SL] AppFocusChanged [{self.STORE}] -> [NPXS20001]"])
        self.assertIsNone(sm.current_title_id)

    def test_built_in_npxs_app_stays_home_screen(self):  # the Internet Browser runs inside the home screen
        sm = self.machine()
        self.assertFalse(sm.ingest("<118>[SL] AppFocusChanged [NPXS20001] -> [NPXS20102]"))
        self.assertIsNone(sm.current_title_id)

    def test_no_app_db_yet_is_home_screen(self):  # before the first app.db pull, as before
        sm = KlogStateMachine()
        feed(sm, WAKE + [f"<118>[SL] AppFocusChanged [NPXS20001] -> [{self.STORE}]"])
        self.assertIsNone(sm.current_title_id)

    def test_home_screen_never_a_title(self):
        sm = self.machine(installed=lambda tid: True)
        feed(sm, [GAME_FOCUS, "<118>[SL] AppFocusChanged [CUSA90007] -> [NPXS20001]"])
        self.assertIsNone(sm.current_title_id)

    def test_ddp_names_it_at_connect(self):
        sm = KlogStateMachine(lambda tid: tid == self.STORE)
        sm.on_klog_connected(100.0)
        self.assertTrue(sm.on_ddp_status(200, self.STORE))
        self.assertEqual((sm.power_state, sm.current_title_id), ("on", self.STORE))


if __name__ == "__main__":
    unittest.main()
