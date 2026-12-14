"""Sensor showing the result of the last calculation."""

from __future__ import annotations

from datetime import date
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import BackfillConfigEntry, BackfillManager
from .button import device_info
from .const import (
    CONF_PERIOD_END,
    CONF_PERIOD_OFF_PEAK_END,
    CONF_PERIOD_OFF_PEAK_PRICE,
    CONF_PERIOD_OFF_PEAK_START,
    CONF_PERIOD_PRICE,
    CONF_PERIOD_START,
    CONF_PERIODS,
    signal_result_updated,
)

MAX_STATE_LENGTH = 255


def _truncate_state(value: str) -> str:
    if len(value) <= MAX_STATE_LENGTH:
        return value
    return f"{value[: MAX_STATE_LENGTH - 1]}…"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BackfillConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the result and configuration overview sensors."""
    async_add_entities(
        [
            BackfillResultSensor(hass, entry),
            BackfillStartSensor(hass, entry),
            BackfillEndSensor(entry),
            BackfillPricesSensor(hass, entry),
        ]
    )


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


class BackfillStartSensor(SensorEntity):
    """Displays the configured start timestamp (or Beginning when unset)."""

    _attr_has_entity_name = True
    _attr_translation_key = "recalculation_start"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:calendar-start"

    def __init__(self, hass: HomeAssistant, entry: BackfillConfigEntry) -> None:
        self._hass = hass
        self._manager: BackfillManager = entry.runtime_data
        self._attr_unique_id = f"{entry.entry_id}_recalculation_start"
        self._attr_device_info = device_info(entry)

    @property
    def native_value(self) -> str:
        start = self._manager.start
        if start is not None:
            return dt_util.as_local(start).strftime("%d.%m.%Y %H:%M")
        is_de = (self._hass.config.language or "").lower().startswith("de")
        return "Beginn" if is_de else "Beginning"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "source_statistic": self._manager.source_statistic,
            "cost_statistic": self._manager.cost_statistic,
            "start": self._manager.start.isoformat() if self._manager.start else None,
        }


class BackfillEndSensor(SensorEntity):
    """Displays the configured end (cutoff) timestamp."""

    _attr_has_entity_name = True
    _attr_translation_key = "recalculation_end"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:calendar-end"

    def __init__(self, entry: BackfillConfigEntry) -> None:
        self._manager: BackfillManager = entry.runtime_data
        self._attr_unique_id = f"{entry.entry_id}_recalculation_end"
        self._attr_device_info = device_info(entry)

    @property
    def native_value(self) -> str:
        return dt_util.as_local(self._manager.cutoff).strftime("%d.%m.%Y %H:%M")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "source_statistic": self._manager.source_statistic,
            "cost_statistic": self._manager.cost_statistic,
            "cutoff": self._manager.cutoff.isoformat(),
        }


class BackfillPricesSensor(SensorEntity):
    """Displays the configured price periods."""

    _attr_has_entity_name = True
    _attr_translation_key = "price_periods"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:cash-multiple"

    def __init__(self, hass: HomeAssistant, entry: BackfillConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        self._manager: BackfillManager = entry.runtime_data
        self._attr_unique_id = f"{entry.entry_id}_price_periods"
        self._attr_device_info = device_info(entry)

    @property
    def native_value(self) -> str:
        periods = sorted(
            self._entry.options.get(CONF_PERIODS, []),
            key=lambda p: p[CONF_PERIOD_START],
        )
        if not periods:
            is_de = (self._hass.config.language or "").lower().startswith("de")
            return "Keine Preise hinterlegt" if is_de else "No prices configured"
        parts: list[str] = []
        for p in periods:
            start = date.fromisoformat(p[CONF_PERIOD_START]).strftime("%d.%m.%Y")
            end = (
                date.fromisoformat(p[CONF_PERIOD_END]).strftime("%d.%m.%Y")
                if p.get(CONF_PERIOD_END)
                else "…"
            )
            item = f"{start}–{end}: {p[CONF_PERIOD_PRICE]}"
            if p.get(CONF_PERIOD_OFF_PEAK_PRICE) is not None:
                item += (
                    f" (NT {p[CONF_PERIOD_OFF_PEAK_START]}–"
                    f"{p[CONF_PERIOD_OFF_PEAK_END]}: {p[CONF_PERIOD_OFF_PEAK_PRICE]})"
                )
            parts.append(item)
        return _truncate_state(" | ".join(parts))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "source_statistic": self._manager.source_statistic,
            "cost_statistic": self._manager.cost_statistic,
            "periods": self._entry.options.get(CONF_PERIODS, []),
        }
