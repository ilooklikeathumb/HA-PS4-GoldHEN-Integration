"""Config entry 1.1 → 1.2: entity unique IDs move from the console's host to the entry ID.

An IP change (DHCP follow, Configure) then keeps every entity: same entity ID, name and history. The migration and
the ID helper run on their own (AST-isolated from __init__.py / entity.py), against a stand-in entity registry.
"""
import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMP = ROOT / "custom_components/ps4_goldhen"
DOMAIN = "ps4_goldhen"


def load_functions(path: Path, names: tuple[str, ...], ns: dict) -> dict:
    tree = ast.parse(path.read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert {n.name for n in nodes} == set(names), names
    for n in nodes:
        n.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), ns)
    return ns


class RegistryEntry:
    def __init__(self, entity_id, unique_id, config_entry_id):
        self.entity_id, self.unique_id, self.config_entry_id = entity_id, unique_id, config_entry_id
        self.domain = entity_id.split(".")[0]


class EntityRegistry:
    """The parts of HA's entity registry the migration uses."""

    def __init__(self, rows):
        self.entities = {r.entity_id: r for r in rows}

    def async_get_entity_id(self, domain, platform, unique_id):
        assert platform == DOMAIN
        return next((e.entity_id for e in self.entities.values() if e.domain == domain and e.unique_id == unique_id),
                    None)

    def async_update_entity(self, entity_id, *, new_unique_id):
        assert self.async_get_entity_id(self.entities[entity_id].domain, DOMAIN, new_unique_id) is None  # HA raises
        self.entities[entity_id].unique_id = new_unique_id

    def async_remove(self, entity_id):
        del self.entities[entity_id]

    def ids(self):
        return {e.entity_id: e.unique_id for e in self.entities.values()}


class ConfigEntries:
    def __init__(self):
        self.updates = []

    def async_update_entry(self, entry, **changes):
        self.updates.append(changes)
        for key, value in changes.items():
            setattr(entry, key, value)


def make(rows):
    registry = EntityRegistry([RegistryEntry(*r) for r in rows])
    er = SimpleNamespace(
        async_get=lambda hass: registry,
        async_entries_for_config_entry=lambda reg, entry_id: [e for e in reg.entities.values()
                                                              if e.config_entry_id == entry_id],
    )
    ns = load_functions(COMP / "entity.py", ("entity_unique_id",), {"DOMAIN": DOMAIN, "ConfigEntry": object})
    ns.update(er=er, CONF_PS4_HOST="ps4_host", HomeAssistant=object, _LOGGER=logging.getLogger("migration-test"))
    load_functions(COMP / "__init__.py", ("_migrate_unique_ids", "async_migrate_entry", "_remove_stale_entities"), ns)
    stale = next(n for n in ast.parse((COMP / "__init__.py").read_text()).body
                 if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "_STALE_ENTITY_KEYS")
    exec(compile(ast.Module(body=[stale], type_ignores=[]), "__init__.py", "exec"), ns)
    hass = SimpleNamespace(config_entries=ConfigEntries())
    return registry, hass, ns


def entry(entry_id="E1", host="192.0.2.40", version=1, minor_version=1):
    return SimpleNamespace(entry_id=entry_id, data={"ps4_host": host}, title=f"PS4 GoldHEN ({host})",
                           version=version, minor_version=minor_version)


# a 1.1.0 install: host-based IDs, plus the save backup / screenshot entities that already used the entry
ROWS_1_1 = [
    ("media_player.ps4_a", "ps4_goldhen_192.0.2.40_media_player", "E1"),
    ("sensor.ps4_a_status", "ps4_goldhen_192.0.2.40_status", "E1"),
    ("sensor.ps4_a_play_time_today", "ps4_goldhen_192.0.2.40_play_time_today", "E1"),
    ("switch.ps4_a_fan_control", "ps4_goldhen_192.0.2.40_fan_control", "E1"),
    ("number.ps4_a_fan_target_temperature", "ps4_goldhen_192.0.2.40_fan_threshold", "E1"),
    ("image.ps4_a_latest_screenshot", "ps4_goldhen_E1_latest_screenshot", "E1"),
    ("sensor.ps4_a_save_backup_status", "ps4_goldhen_E1_save_backup_status", "E1"),
    # another console's entry: not this migration's
    ("sensor.ps4_pro_status", "ps4_goldhen_192.0.2.20_status", "E2"),
]


class MigrationTests(unittest.TestCase):
    def test_host_ids_move_to_the_entry(self):
        registry, hass, ns = make(ROWS_1_1)
        self.assertEqual(ns["_migrate_unique_ids"](hass, entry()), 5)
        self.assertEqual(registry.ids(), {
            "media_player.ps4_a": "ps4_goldhen_E1_media_player",
            "sensor.ps4_a_status": "ps4_goldhen_E1_status",
            "sensor.ps4_a_play_time_today": "ps4_goldhen_E1_play_time_today",
            "switch.ps4_a_fan_control": "ps4_goldhen_E1_fan_control",
            "number.ps4_a_fan_target_temperature": "ps4_goldhen_E1_fan_threshold",
            "image.ps4_a_latest_screenshot": "ps4_goldhen_E1_latest_screenshot",  # already the entry's
            "sensor.ps4_a_save_backup_status": "ps4_goldhen_E1_save_backup_status",
            "sensor.ps4_pro_status": "ps4_goldhen_192.0.2.20_status",  # E2 waits for its own migration
        })

    def test_ids_match_what_the_entities_build_after_an_ip_change(self):
        registry, hass, ns = make(ROWS_1_1)
        ns["_migrate_unique_ids"](hass, entry())
        moved = entry(host="192.0.2.150")  # DHCP follow / Configure: same entry, new host
        for entity_id, key in (("media_player.ps4_a", "media_player"), ("sensor.ps4_a_status", "status"),
                               ("switch.ps4_a_fan_control", "fan_control")):
            with self.subTest(entity=entity_id):
                self.assertEqual(registry.async_get_entity_id(entity_id.split(".")[0], DOMAIN,
                                                              ns["entity_unique_id"](moved, key)), entity_id)

    def test_upstream_0_9_entities_move_too(self):
        # Tech-Morph's 0.9.x: the same host-based scheme, entities this integration no longer makes included
        registry, hass, ns = make([
            ("sensor.ps4_ftp_status", "ps4_goldhen_192.0.2.40_ftp_status", "E1"),
            ("button.ps4_restart", "ps4_goldhen_192.0.2.40_restart", "E1"),
            ("sensor.ps4_soc_power", "ps4_goldhen_192.0.2.40_soc_power", "E1"),
        ])
        self.assertEqual(ns["_migrate_unique_ids"](hass, entry()), 3)
        self.assertEqual(set(registry.ids().values()),
                         {"ps4_goldhen_E1_ftp_status", "ps4_goldhen_E1_restart", "ps4_goldhen_E1_soc_power"})

    def test_ids_from_an_earlier_host_stay(self):
        # an IP move before this version left orphans keyed by the old IP; the live `_2` entities move
        registry, hass, ns = make([
            ("sensor.ps4_status", "ps4_goldhen_192.0.2.100_status", "E1"),
            ("sensor.ps4_status_2", "ps4_goldhen_192.0.2.40_status", "E1"),
        ])
        self.assertEqual(ns["_migrate_unique_ids"](hass, entry()), 1)
        self.assertEqual(registry.ids(), {"sensor.ps4_status": "ps4_goldhen_192.0.2.100_status",
                                          "sensor.ps4_status_2": "ps4_goldhen_E1_status"})

    def test_a_taken_id_is_skipped(self):
        registry, hass, ns = make([
            ("sensor.ps4_status", "ps4_goldhen_192.0.2.40_status", "E1"),
            ("sensor.ps4_status_2", "ps4_goldhen_E1_status", "E1"),
        ])
        with self.assertLogs("migration-test", "WARNING"):
            self.assertEqual(ns["_migrate_unique_ids"](hass, entry()), 0)
        self.assertEqual(registry.ids()["sensor.ps4_status"], "ps4_goldhen_192.0.2.40_status")

    def test_hostname_host(self):
        registry, hass, ns = make([("sensor.ps4_status", "ps4_goldhen_ps4-pro.lan_status", "E1")])
        self.assertEqual(ns["_migrate_unique_ids"](hass, entry(host="ps4-pro.lan")), 1)
        self.assertEqual(registry.ids(), {"sensor.ps4_status": "ps4_goldhen_E1_status"})


class KeyTests(unittest.TestCase):
    def test_every_key_is_its_own(self):
        # one key per entity across the integration: entity_unique_id puts them all under the same entry prefix
        keys = []
        for path in sorted(COMP.glob("*.py")):
            tree = ast.parse(path.read_text())
            for call in ast.walk(tree):
                if (isinstance(call, ast.Call) and isinstance(call.func, (ast.Name, ast.Attribute))
                        and getattr(call.func, "id", getattr(call.func, "attr", None)) in ("entity_unique_id", "_setup")
                        and len(call.args) == 2 and isinstance(call.args[1], ast.Constant)):
                    keys.append(call.args[1].value)
            for cls in tree.body:  # the play time sensors use their translation key
                if isinstance(cls, ast.ClassDef) and any(getattr(b, "id", "") == "_PlayTimeSensor" for b in cls.bases):
                    keys += [s.value.value for s in cls.body if isinstance(s, ast.Assign)
                             and any(getattr(t, "id", "") == "_attr_translation_key" for t in s.targets)]
        self.assertGreater(len(keys), 20)
        self.assertEqual(sorted(k for k in set(keys) if keys.count(k) > 1), [])


class MigrateEntryTests(unittest.TestCase):
    def test_1_1_migrates_once(self):
        registry, hass, ns = make(ROWS_1_1)
        e = entry()
        self.assertTrue(asyncio.run(ns["async_migrate_entry"](hass, e)))
        self.assertEqual(hass.config_entries.updates, [{"minor_version": 2}])
        self.assertEqual(registry.ids()["sensor.ps4_a_status"], "ps4_goldhen_E1_status")
        self.assertTrue(asyncio.run(ns["async_migrate_entry"](hass, e)))  # 1.2 now: nothing more
        self.assertEqual(hass.config_entries.updates, [{"minor_version": 2}])

    def test_1_2_is_left_alone(self):
        registry, hass, ns = make(ROWS_1_1)
        self.assertTrue(asyncio.run(ns["async_migrate_entry"](hass, entry(minor_version=2))))
        self.assertEqual((hass.config_entries.updates, registry.ids()["sensor.ps4_a_status"]),
                         ([], "ps4_goldhen_192.0.2.40_status"))

    def test_newer_major_version_refused(self):
        registry, hass, ns = make(ROWS_1_1)
        self.assertFalse(asyncio.run(ns["async_migrate_entry"](hass, entry(version=2))))
        self.assertEqual(hass.config_entries.updates, [])

    def test_flow_creates_1_2(self):
        # a new entry starts at 1.2, so its entities never had host-based IDs to move
        flow = next(n for n in ast.parse((COMP / "config_flow.py").read_text()).body
                    if isinstance(n, ast.ClassDef) and n.name == "PS4GoldHENConfigFlow")
        attrs = {t.id: ast.literal_eval(s.value) for s in flow.body if isinstance(s, ast.Assign)
                 for t in s.targets if isinstance(t, ast.Name) and t.id in ("VERSION", "MINOR_VERSION")}
        self.assertEqual(attrs, {"VERSION": 1, "MINOR_VERSION": 2})


class StaleEntityTests(unittest.TestCase):
    """Setup drops the entities this version no longer makes (upstream's plugin sensors + Restart button)."""

    ROWS = [
        ("sensor.ps4_ftp_status", "ps4_goldhen_E1_ftp_status", "E1"),
        ("button.ps4_restart", "ps4_goldhen_E1_restart", "E1"),
        ("sensor.ps4_soc_power", "ps4_goldhen_E1_soc_power", "E1"),
        ("sensor.ps4_cpu_power", "ps4_goldhen_E1_cpu_power", "E1"),
        ("sensor.ps4_gpu_power", "ps4_goldhen_E1_gpu_power", "E1"),
        ("sensor.ps4_total_power", "ps4_goldhen_E1_total_power", "E1"),
        ("sensor.ps4_console_id", "ps4_goldhen_192.0.2.40_console_id", "E1"),  # left unmigrated (an ID clash)
        ("sensor.ps4_status", "ps4_goldhen_E1_status", "E1"),
        ("sensor.ps4_firmware_version", "ps4_goldhen_E1_fw_version", "E1"),
        ("sensor.ps4_hardware_model", "ps4_goldhen_E1_hw_model", "E1"),
        ("sensor.ps4_cpu_temperature", "ps4_goldhen_E1_cpu_temp", "E1"),
        ("sensor.ps4_fan_duty", "ps4_goldhen_E1_fan_duty", "E1"),
        ("sensor.ps4_pro_soc_power", "ps4_goldhen_E2_soc_power", "E2"),  # another console's entry
    ]

    def test_only_the_stale_entities_of_this_entry_go(self):
        registry, hass, ns = make(self.ROWS)
        self.assertEqual(ns["_remove_stale_entities"](hass, entry()), 7)
        self.assertEqual(set(registry.ids()), {
            "sensor.ps4_status", "sensor.ps4_firmware_version", "sensor.ps4_hardware_model",
            "sensor.ps4_cpu_temperature", "sensor.ps4_fan_duty", "sensor.ps4_pro_soc_power",
        })

    def test_nothing_stale_removes_nothing(self):
        registry, hass, ns = make(ROWS_1_1)
        before = registry.ids()
        self.assertEqual(ns["_remove_stale_entities"](hass, entry()), 0)
        self.assertEqual(registry.ids(), before)

    def test_no_current_entity_is_on_the_stale_list(self):
        source = "".join(p.read_text() for p in COMP.glob("*.py") if p.name != "__init__.py")
        _, _, ns = make([])
        for key in ns["_STALE_ENTITY_KEYS"]:
            with self.subTest(key=key):
                self.assertNotIn(f'entity_unique_id(entry, "{key}")', source)


if __name__ == "__main__":
    unittest.main()
