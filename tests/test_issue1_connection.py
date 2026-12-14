"""Complete-module setup + the setup form's TCP probe; no PS4 access required."""
import asyncio
import contextlib
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components/ps4_goldhen"


def load_integration():
    def module(name, **attrs):
        m = ModuleType(name)
        m.__dict__.update(attrs)
        return m

    class Coordinator:
        def __init__(self, hass, logger, *, update_method, **kwargs):
            self.update_method = update_method
            self.data = None
            self.listeners = []
        async def async_config_entry_first_refresh(self):
            self.data = await self.update_method()
        def async_set_updated_data(self, data):
            self.data = data
        def async_add_listener(self, update_callback, context=None):
            self.listeners.append(update_callback)
            return lambda: self.listeners.remove(update_callback)

    class Flow:
        def __init_subclass__(cls, **kwargs):
            pass

    class Entity:
        pass

    class Any_:
        def __getattr__(self, name):
            return name

    api = module("homeassistant.components.websocket_api",
                 websocket_command=lambda schema: lambda fn: fn, require_admin=lambda fn: fn,
                 async_response=lambda fn: fn, async_register_command=lambda *a: None,
                 ActiveConnection=object)
    device_registry = module("homeassistant.helpers.device_registry", DeviceInfo=dict)
    entity_registry = module("homeassistant.helpers.entity_registry",
                             async_get=lambda hass: None, async_entries_for_config_entry=lambda reg, entry_id: [])
    config_entries = module("homeassistant.config_entries", ConfigEntry=object,
                            ConfigFlow=Flow, OptionsFlow=Flow)
    util_dt = module("homeassistant.util.dt")
    vol = module("voluptuous", Schema=lambda value: value,
                 Required=lambda value, **kw: value, Optional=lambda value, **kw: value,
                 All=lambda *a: None, Coerce=lambda *a: None, Range=lambda **kw: None,
                 In=lambda *a: None, Length=lambda **kw: None)
    fake = {
        "voluptuous": vol,
        "aiohttp": module("aiohttp", web=SimpleNamespace()),
        "homeassistant": module("homeassistant", config_entries=config_entries),
        "homeassistant.components": module("homeassistant.components",
            websocket_api=api, panel_custom=SimpleNamespace()),
        "homeassistant.components.websocket_api": api,
        "homeassistant.components.button": module("homeassistant.components.button", ButtonEntity=Entity),
        "homeassistant.components.frontend": module(
            "homeassistant.components.frontend", StaticPathConfig=object, async_remove_panel=lambda hass, path: None
        ),
        "homeassistant.components.http": module("homeassistant.components.http", HomeAssistantView=object),
        "homeassistant.components.image": module("homeassistant.components.image", ImageEntity=Entity),
        "homeassistant.components.sensor": module("homeassistant.components.sensor",
            SensorDeviceClass=Any_(), SensorEntity=Entity),
        "homeassistant.config_entries": config_entries,
        "homeassistant.const": module("homeassistant.const", EVENT_HOMEASSISTANT_STOP="homeassistant_stop"),
        "homeassistant.core": module("homeassistant.core", HomeAssistant=object,
            ServiceCall=object, callback=lambda fn: fn),
        "homeassistant.data_entry_flow": module("homeassistant.data_entry_flow", FlowResult=dict),
        "homeassistant.exceptions": module("homeassistant.exceptions", HomeAssistantError=RuntimeError),
        "homeassistant.helpers": module("homeassistant.helpers",
            device_registry=device_registry, entity_registry=entity_registry),
        "homeassistant.helpers.update_coordinator": module("homeassistant.helpers.update_coordinator", DataUpdateCoordinator=Coordinator),
        # console_info.py (imported by __init__.py)
        "homeassistant.helpers.device_registry": device_registry,
        "homeassistant.helpers.entity_registry": entity_registry,
        "homeassistant.helpers.storage": module("homeassistant.helpers.storage", Store=object),
        "homeassistant.helpers.dispatcher": module("homeassistant.helpers.dispatcher",
            async_dispatcher_send=lambda *a: None, async_dispatcher_connect=lambda *a: None),
        "homeassistant.helpers.event": module("homeassistant.helpers.event",
            async_call_later=lambda *a: None, async_track_time_interval=lambda *a: None),
        "homeassistant.helpers.selector": module("homeassistant.helpers.selector",
            EntitySelector=lambda config: config, EntitySelectorConfig=dict,
            TextSelector=lambda config: config, TextSelectorConfig=dict, TextSelectorType=Any_()),
        "homeassistant.util": module("homeassistant.util", dt=util_dt),
        "homeassistant.util.dt": util_dt,
    }
    name = "_ps4_issue1_test"
    old = {k: v for k, v in sys.modules.items() if k == name or k.startswith(name + ".")}
    with patch.dict(sys.modules, fake):
        try:
            spec = importlib.util.spec_from_file_location(name, COMPONENT / "__init__.py",
                submodule_search_locations=[str(COMPONENT)])
            integration = importlib.util.module_from_spec(spec)
            sys.modules[name] = integration
            spec.loader.exec_module(integration)
            flow_spec = importlib.util.spec_from_file_location(name + ".config_flow", COMPONENT / "config_flow.py")
            flow = importlib.util.module_from_spec(flow_spec)
            sys.modules[flow_spec.name] = flow
            flow_spec.loader.exec_module(flow)
            return integration, flow
        finally:
            for key in list(sys.modules):
                if key == name or key.startswith(name + "."):
                    del sys.modules[key]
            sys.modules.update(old)


class LocalFTP:
    """A loopback listener that only counts connections: setup must open none."""

    async def __aenter__(self):
        self.connections = 0

        async def accept(reader, writer):
            self.connections += 1
            writer.close()

        self.server = await asyncio.start_server(accept, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


class SocketTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.integration, self.flow = load_integration()

    async def test_tcp_probe_close_is_bounded(self):
        async def never_close():
            await asyncio.Event().wait()
        writer = SimpleNamespace(close=lambda: None, wait_closed=never_close)
        with patch.object(self.flow.asyncio, "open_connection", AsyncMock(return_value=(object(), writer))):
            self.assertTrue(await asyncio.wait_for(self.flow._tcp_reachable("ps4.test", 2121), 0.5))

    async def test_tcp_probe_preserves_cancellation(self):
        ready = asyncio.Event()
        async def never_connect(*args):
            ready.set()
            await asyncio.Event().wait()
        with patch.object(self.flow.asyncio, "open_connection", never_connect):
            task = asyncio.create_task(self.flow._tcp_reachable("ps4.test", 2121))
            await ready.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def setup_entry(self, ftp_port):
        """Run async_setup_entry; the feature hooks have their own suites, so here they only have to be called."""
        hass = SimpleNamespace(data={},
            config_entries=SimpleNamespace(async_forward_entry_setups=AsyncMock()),
            services=SimpleNamespace(has_service=lambda *a: True),
            async_add_executor_job=AsyncMock(return_value={}))  # the cached covers' versions: none here
        global_state = self.integration._global(hass)
        for key in global_state:
            global_state[key] = True
        tasks = []
        def background(hass, coro, *, name):
            tasks.append(name)
            coro.close()
            return SimpleNamespace(done=lambda: True)
        entry = SimpleNamespace(entry_id="entry", title="PS4", data={"ps4_host": "127.0.0.1", "ftp_port": ftp_port},
            async_create_background_task=background, async_on_unload=lambda callback: None,
            add_update_listener=lambda fn: lambda: None)
        features = ("console_info", "live_sensors", "screenshots", "play_time", "game_session", "save_backup")
        with contextlib.ExitStack() as stack:
            hooks = [stack.enter_context(patch.object(getattr(self.integration, name), "async_setup", autospec=True))
                     for name in features]
            fan_load = stack.enter_context(patch.object(self.integration.fan, "async_load", autospec=True))
            self.assertTrue(await asyncio.wait_for(self.integration.async_setup_entry(hass, entry), 1))
        for name, hook in zip(features, hooks):
            with self.subTest(feature=name):
                hook.assert_called_once()
        fan_load.assert_awaited_once()
        self.assertEqual(len(tasks), 2)
        coordinator = hass.data["ps4_goldhen"]["entry"]["coordinator"]
        self.assertEqual([listener.func.__name__ for listener in coordinator.listeners], ["_watch_wake"],
                         "the app.db task hears about wakes")
        hass.config_entries.async_forward_entry_setups.assert_awaited_once()
        return hass.data["ps4_goldhen"]["entry"]["coordinator"].data

    async def test_complete_setup_module_opens_no_ftp(self):
        async with LocalFTP() as server:
            data = await self.setup_entry(server.port)
        self.assertEqual(server.connections, 0, "setup itself opens no FTP session")
        self.assertEqual(data["power_state"], None)
        self.assertNotIn("telemetry_status", data)
        self.assertNotIn("ftp_reachable", data)

if __name__ == "__main__":
    unittest.main(verbosity=2)
