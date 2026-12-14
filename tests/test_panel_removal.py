"""The sidebar panel goes with the last console: deleting or disabling the last entry removes it, a reload keeps it.

Without it, a removed integration leaves a "PS4 GoldHEN" sidebar link whose page (the panel JS) is gone until HA
restarts. The functions run on their own (AST-isolated from __init__.py) against stand-in config entries and frontend.
"""
import ast
import asyncio
import contextlib
from functools import partial
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMP = ROOT / "custom_components/ps4_goldhen"
DOMAIN = "ps4_goldhen"
NAMES = ("_ensure_domain_root", "_global", "_remove_panel_if_last", "async_unload_entry", "async_remove_entry")


def load_functions(path: Path, names: tuple[str, ...], ns: dict) -> dict:
    tree = ast.parse(path.read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert {n.name for n in nodes} == set(names), names
    for n in nodes:
        n.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), ns)
    return ns


class Entry:
    def __init__(self, entry_id, disabled_by=None, source="user"):
        self.entry_id, self.disabled_by, self.source = entry_id, disabled_by, source


class ConfigEntries:
    """HA's async_entries filters (config_entries.py, 2026.12); deleting drops the entry before async_remove_entry."""

    def __init__(self, entries):
        self.entries = list(entries)

    def async_entries(self, domain=None, include_ignore=True, include_disabled=True):
        return [
            e for e in self.entries
            if (include_ignore or e.source != "ignore") and (include_disabled or not e.disabled_by)
        ]

    async def async_unload_platforms(self, entry, platforms):
        return True


async def _noop(*args, **kwargs):
    return None


def make(entries):
    removed = []
    ns = load_functions(COMP / "__init__.py", NAMES, {
        "Any": object, "HomeAssistant": object, "ConfigEntry": object, "DOMAIN": DOMAIN, "PLATFORMS": [],
        "_PANEL_URL_PATH": "ps4_goldhen", "asyncio": asyncio, "contextlib": contextlib, "partial": partial,
        "shutil": shutil, "Path": Path, "COVER_CACHE_DIR": "/nonexistent-ps4-test",
        "async_remove_panel": lambda hass, path: removed.append(path),
        "play_time": SimpleNamespace(async_unload=_noop, async_remove=_noop),
        **{m: SimpleNamespace(async_remove=_noop) for m in ("console_info", "fan", "screenshots", "save_backup")},
    })

    async def executor(fn, *args):
        return None  # the cover folder: nothing to delete here

    hass = SimpleNamespace(data={}, config_entries=ConfigEntries(entries), async_add_executor_job=executor)
    ns["_global"](hass)["panel_registered"] = True  # set up: the panel is in the sidebar
    return ns, hass, removed


class PanelRemovalTests(unittest.TestCase):
    def test_deleting_the_last_console_removes_the_panel(self):
        last = Entry("A")
        ns, hass, removed = make([])  # HA has already dropped the deleted entry
        asyncio.run(ns["async_remove_entry"](hass, last))
        self.assertEqual(removed, ["ps4_goldhen"])
        self.assertFalse(ns["_global"](hass)["panel_registered"])  # the next setup registers it again

    def test_deleting_one_of_two_keeps_it(self):
        ns, hass, removed = make([Entry("B")])
        asyncio.run(ns["async_remove_entry"](hass, Entry("A")))
        self.assertEqual(removed, [])
        self.assertTrue(ns["_global"](hass)["panel_registered"])

    def test_disabling_the_last_console_removes_it(self):
        a = Entry("A", disabled_by="user")  # HA sets disabled_by, then unloads
        ns, hass, removed = make([a, Entry("B", disabled_by="user"), Entry("I", source="ignore")])
        self.assertTrue(asyncio.run(ns["async_unload_entry"](hass, a)))
        self.assertEqual(removed, ["ps4_goldhen"])

    def test_disabling_one_of_two_keeps_it(self):
        a = Entry("A", disabled_by="user")
        ns, hass, removed = make([a, Entry("B")])
        asyncio.run(ns["async_unload_entry"](hass, a))
        self.assertEqual(removed, [])

    def test_reload_keeps_it(self):
        # Configure → Save reloads the entry: an open panel must not lose its page
        a = Entry("A")
        ns, hass, removed = make([a])
        asyncio.run(ns["async_unload_entry"](hass, a))
        self.assertEqual(removed, [])
        self.assertTrue(ns["_global"](hass)["panel_registered"])

    def test_removed_only_once(self):
        # disable the last console, then delete it: HA would warn about removing an unknown panel
        a = Entry("A", disabled_by="user")
        ns, hass, removed = make([a])
        asyncio.run(ns["async_unload_entry"](hass, a))
        hass.config_entries.entries = []
        asyncio.run(ns["async_remove_entry"](hass, a))
        self.assertEqual(removed, ["ps4_goldhen"])

    def test_setup_adds_it_back(self):
        # registration checks the flag the removal clears (_register_frontend_and_panel_once)
        source = (COMP / "__init__.py").read_text()
        self.assertIn('if not g["panel_registered"]:\n        await panel_custom.async_register_panel(', source)


if __name__ == "__main__":
    unittest.main()
