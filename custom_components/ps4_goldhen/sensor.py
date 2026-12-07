"""PS4 GoldHEN sensors."""
from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    POWER_ON,
    SENSOR_CPU_TEMP,
    SENSOR_SOC_TEMP,
    SENSOR_TITLE_ID,
    SENSOR_GAME_NAME,
    SENSOR_FAN_DUTY,
    SENSOR_FW_VERSION,
    SENSOR_HW_MODEL,
    HOME_SCREEN,
    POWER_OFF,
    POWER_REST,
)
from .entity import entity_unique_id, ps4_device_info
from . import live_sensors
from . import play_time

_HOME_SCREEN_STATE = HOME_SCREEN
_REST_MODE_STATE   = "Rest Mode"
_OFF_STATE         = "Off"
_NOT_RESPONDING_STATE = "Not responding"

# Status sensor keys; the words people see are in translations (entity.sensor.status.state)
STATUS_PLAYING     = "playing"
STATUS_HOME_SCREEN = "home_screen"
STATUS_REST        = "rest"
STATUS_OFF         = "off"
STATUS_NOT_RESPONDING = "not_responding"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        [
            PS4CurrentGameSensor(coordinator, entry),
            PS4StatusSensor(coordinator, entry),
            PS4CPUTempSensor(coordinator, entry),
            PS4SoCTempSensor(coordinator, entry),
            PS4FanDutySensor(coordinator, entry),
            PS4FWVersionSensor(coordinator, entry),
            PS4HWModelSensor(coordinator, entry),
            PS4PlayTimeTodaySensor(entry),
            PS4PlayTimeLast7DaysSensor(entry),
            PS4PlayTimeLast30DaysSensor(entry),
            PS4CurrentSessionSensor(entry),
        ],
        update_before_add=False,
    )
    from . import save_backup, save_backup_entities  # preloaded by __init__
    save_backup.register_platform(hass, entry, "sensor", async_add_entities, lambda: [
        save_backup_entities.PS4SaveBackupStatusSensor(entry), save_backup_entities.PS4LastSaveBackupSensor(entry),
    ])


class PS4CurrentGameSensor(CoordinatorEntity, RestoreEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Current game"
    # always the icon — the cover is the media player's picture (or image.ps4_game_cover)
    _attr_icon = "mdi:sony-playstation"
    # these change with klog lines, not with the game; the recorder would save a copy each time
    _unrecorded_attributes = frozenset({"state_signal_line", "state_reason", "pending_title_id", "power_trigger"})

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entity_unique_id(entry, "current_game")
        self._attr_device_info = ps4_device_info(entry)
        self._entry_id = entry.entry_id

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # an HA restart during deep rest finds klog refused — keep showing Rest instead of Home Screen
        last = await self.async_get_last_state()
        if last is not None:
            _restore_power(self, last.attributes.get("power_state") or {
                _REST_MODE_STATE: POWER_REST, _OFF_STATE: POWER_OFF
            }.get(last.state))

    def _ps4_state(self) -> str:
        data = self.coordinator.data or {}
        tid  = data.get(SENSOR_TITLE_ID)
        if not tid:
            return _HOME_SCREEN_STATE
        name = data.get(SENSOR_GAME_NAME)
        if name and name.strip():
            return name.strip()
        return tid

    def _power_class(self) -> str | None:
        """"rest" / "off" when the console isn't running, "not_responding" when it's on but silent, else None."""
        data = self.coordinator.data or {}
        power = data.get("power_state")  # from klog
        if power == POWER_REST:
            return "rest"
        if power == POWER_OFF:
            return "off"
        if data.get("not_responding"):
            return "not_responding"
        return None

    @property
    def native_value(self) -> str:
        power = self._power_class()
        if power == "rest":
            return _REST_MODE_STATE
        if power == "off":
            return _OFF_STATE
        if power == "not_responding":
            return _NOT_RESPONDING_STATE
        return self._ps4_state()

    @property
    def extra_state_attributes(self) -> dict:
        data      = self.coordinator.data or {}
        val       = self.native_value
        tid       = data.get(SENSOR_TITLE_ID)
        return {
            SENSOR_TITLE_ID:    tid,
            SENSOR_GAME_NAME:   data.get(SENSOR_GAME_NAME),
            # dashboards + automations read this, not the state text
            "state_classification": (
                self._power_class()
                or ("home_screen" if val == _HOME_SCREEN_STATE else "game")
            ),
            "klog_connected":    data.get("klog_connected", False),
            "power_state":       data.get("power_state"),
            "power_trigger":     data.get("power_trigger"),
            "state_reason":      data.get("state_reason"),
            "pending_title_id":  data.get("pending_title_id"),
            "state_signal_line": data.get("state_signal_line"),
        }


def _restore_power(entity, power: str | None) -> None:
    """Seed the klog state machine with the power state from before an HA restart.

    Current game and Status both do it, so either one alone (the other disabled) still restores. The machine only
    takes the first value, and only while its own state is unknown.
    """
    entry_data = entity.hass.data.get(DOMAIN, {}).get(entity._entry_id, {})
    machine = entry_data.get("klog_state_machine")
    if machine is None:
        return
    machine.restore_power_state(power)
    entry_data["klog_data"].update(machine.snapshot())
    entity.coordinator.async_set_updated_data({**(entity.coordinator.data or {}), **entry_data["klog_data"]})


class PS4StatusSensor(CoordinatorEntity, RestoreEntity, SensorEntity):
    """What the console is doing: Playing / Home screen / Rest mode / Off / Not responding.

    Same source and rules as media_player.ps4 (klog power state + running title), but keeps rest and off apart,
    which the media player can't (HA deprecated STANDBY). Automations use the keys; the shown words come from
    translations and can change without breaking them. Unknown until klog reports, like the media player.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [STATUS_PLAYING, STATUS_HOME_SCREEN, STATUS_REST, STATUS_OFF, STATUS_NOT_RESPONDING]

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entity_unique_id(entry, "status")
        self._attr_device_info = ps4_device_info(entry)
        self._entry_id = entry.entry_id

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            _restore_power(self, {STATUS_REST: POWER_REST, STATUS_OFF: POWER_OFF}.get(last.state))

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data or {}
        power = data.get("power_state")
        if power == POWER_REST:
            return STATUS_REST
        if power == POWER_OFF:
            return STATUS_OFF
        if data.get("not_responding"):  # on, but klog silent and no DDP reply: frozen
            return STATUS_NOT_RESPONDING
        if data.get(SENSOR_TITLE_ID):
            return STATUS_PLAYING
        if power == POWER_ON:
            return STATUS_HOME_SCREEN
        return None


class PS4CPUTempSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True  # enabled by default (live sensors payload)
    _attr_name = "CPU temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:thermometer"

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entity_unique_id(entry, "cpu_temp")
        self._attr_device_info = ps4_device_info(entry)
        self._entry_id = entry.entry_id

    @property
    def available(self) -> bool:
        # no current reading (switch off, console not on, nothing for 10 min, the last line lacked it) → unavailable
        return super().available and live_sensors.is_live(self.hass, self._entry_id, SENSOR_CPU_TEMP)

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data or {}
        temp = data.get(SENSOR_CPU_TEMP)
        return float(temp) if temp is not None else None


class PS4SoCTempSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True  # enabled by default (live sensors payload)
    _attr_name = "SoC temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:thermometer"

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entity_unique_id(entry, "soc_temp")
        self._attr_device_info = ps4_device_info(entry)
        self._entry_id = entry.entry_id

    @property
    def available(self) -> bool:
        return super().available and live_sensors.is_live(self.hass, self._entry_id, SENSOR_SOC_TEMP)

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data or {}
        temp = data.get(SENSOR_SOC_TEMP)
        return float(temp) if temp is not None else None


class PS4FanDutySensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True  # enabled by default (live sensors payload)
    _attr_name = "Fan duty"
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:fan"

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entity_unique_id(entry, "fan_duty")
        self._attr_device_info = ps4_device_info(entry)
        self._entry_id = entry.entry_id

    @property
    def available(self) -> bool:
        return super().available and live_sensors.is_live(self.hass, self._entry_id, SENSOR_FAN_DUTY)

    @property
    def native_value(self) -> int | None:
        val = (self.coordinator.data or {}).get(SENSOR_FAN_DUTY)
        return int(val) if val is not None else None


class PS4FWVersionSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    # from DDP system-version; on by default
    _attr_name = "Firmware version"
    _attr_icon = "mdi:tag"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entity_unique_id(entry, "fw_version")
        self._attr_device_info = ps4_device_info(entry)

    @property
    def native_value(self) -> str | None:
        return (self.coordinator.data or {}).get(SENSOR_FW_VERSION)


class PS4HWModelSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    # from the console-info payload; on by default
    _attr_name = "Hardware model"
    _attr_icon = "mdi:sony-playstation"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entity_unique_id(entry, "hw_model")
        self._attr_device_info = ps4_device_info(entry)

    @property
    def native_value(self) -> str | None:
        return (self.coordinator.data or {}).get(SENSOR_HW_MODEL)


# ── Play time (play_time.py keeps it; these show it) ────────────────────────────

class _PlayTimeUpdates:
    """Mixin: refresh on play_time's signal; read that console's book."""

    _entry_id: str

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()  # type: ignore[misc]
        self.async_on_remove(async_dispatcher_connect(  # type: ignore[attr-defined]
            self.hass, play_time.signal_updated(self._entry_id), self.async_write_ha_state))  # type: ignore[attr-defined]

    def _book(self) -> play_time.PlayTimeBook | None:
        rt = play_time.runtime(self.hass, self._entry_id)  # type: ignore[attr-defined]
        return rt.book if rt else None


def _hours(seconds: float) -> float:
    """In hours with no display precision, HA's frontend shows 47 min as "0h 47m" and 187 as "3h 7m"
    (in minutes it shows "187m"; hours with precision 0 show "3h")."""
    return round(seconds / 3600, 4)


class _PlayTimeSensor(_PlayTimeUpdates, SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.HOURS

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry_id = entry.entry_id
        self._attr_unique_id = entity_unique_id(entry, self._attr_translation_key)
        self._attr_device_info = ps4_device_info(entry)


class PS4PlayTimeTodaySensor(_PlayTimeSensor):
    """Hours played today (local day), all games. Back to 0 at midnight, which HA's statistics read as a meter
    reset, so the statistics-graph card charts play time per day / week / month from it."""

    _attr_translation_key = "play_time_today"
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    @property
    def native_value(self) -> float | None:
        book = self._book()
        return _hours(book.today_seconds(dt_util.utcnow())) if book else None


class PS4PlayTimeLast7DaysSensor(_PlayTimeSensor):
    """Hours played today + the 6 days before (what the panel calls "Last 7 days")."""

    _attr_translation_key = "play_time_7_days"
    _days = 7

    @property
    def native_value(self) -> float | None:
        book = self._book()
        return _hours(book.last_days_seconds(dt_util.utcnow(), self._days)) if book else None


class PS4PlayTimeLast30DaysSensor(PS4PlayTimeLast7DaysSensor):
    """Hours played today + the 29 days before."""

    _attr_translation_key = "play_time_30_days"
    _days = 30


class PS4CurrentSessionSensor(_PlayTimeSensor):
    """Hours played in the open session (paused while away, ends 30 min after the game was left); 0 when none."""

    _attr_translation_key = "current_session"

    @property
    def native_value(self) -> float | None:
        book = self._book()
        return _hours(book.session_seconds()) if book else None

    @property
    def extra_state_attributes(self) -> dict:
        book = self._book()
        o = book.open if book else None
        return {
            SENSOR_TITLE_ID: o["title_id"] if o else None,
            "game":          o.get("name") if o else None,
            "started":       o["start"] if o else None,
            "playing":       bool(book and o and book.active == o["title_id"]),
        }
