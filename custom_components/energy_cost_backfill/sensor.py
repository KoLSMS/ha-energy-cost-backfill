"""Sensor showing the result of the last calculation."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import BackfillConfigEntry, BackfillManager
from .button import device_info
from .const import signal_result_updated


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BackfillConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the result sensor."""
    async_add_entities([BackfillResultSensor(hass, entry)])


class BackfillResultSensor(SensorEntity):
    """Calculated historic costs of the last preview/run."""

    _attr_has_entity_name = True
    _attr_translation_key = "calculated_cost"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_icon = "mdi:cash-clock"
    _attr_suggested_display_precision = 2

    def __init__(self, hass: HomeAssistant, entry: BackfillConfigEntry) -> None:
        self._entry = entry
        self._manager: BackfillManager = entry.runtime_data
        self._attr_unique_id = f"{entry.entry_id}_calculated_cost"
        self._attr_device_info = device_info(entry)
        self._attr_native_unit_of_measurement = hass.config.currency

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_result_updated(self._entry.entry_id), self._handle_update
            )
        )

    @callback
    def _handle_update(self) -> None:
        if (result := self._manager.last_result) and result.unit:
            self._attr_native_unit_of_measurement = result.unit
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        if (result := self._manager.last_result) is None:
            return None
        return round(result.cost, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "source_statistic": self._manager.source_statistic,
            "cost_statistic": self._manager.cost_statistic,
            "price_periods": self._entry.options.get("periods", []),
        }
        if (result := self._manager.last_result) is not None:
            attrs.update(result.as_dict())
        return attrs
