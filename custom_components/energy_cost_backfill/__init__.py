"""Energy Cost Backfill: fill in energy dashboard costs for the past."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging

import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .backfill import BackfillResult, PricePeriod, async_backfill
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DRY_RUN,
    CONF_COST_STATISTIC,
    CONF_CUTOFF,
    CONF_PERIODS,
    CONF_SOURCE_STATISTIC,
    CONF_START,
    DOMAIN,
    SERVICE_RUN,
    signal_result_updated,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BUTTON, Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_RUN_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_DRY_RUN, default=True): cv.boolean,
    }
)


class BackfillManager:
    """Holds the configuration of one entry and runs the backfill."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.last_result: BackfillResult | None = None
        self._lock = asyncio.Lock()

    @property
    def source_statistic(self) -> str:
        return self.entry.data[CONF_SOURCE_STATISTIC]

    @property
    def cost_statistic(self) -> str:
        return self.entry.data[CONF_COST_STATISTIC]

    @property
    def start(self) -> datetime | None:
        value = self.entry.options.get(CONF_START, self.entry.data.get(CONF_START))
        return dt_util.parse_datetime(value) if value else None

    @property
    def cutoff(self) -> datetime:
        value = self.entry.options.get(CONF_CUTOFF, self.entry.data.get(CONF_CUTOFF))
        parsed = dt_util.parse_datetime(value) if value else None
        if parsed is None:
            raise ServiceValidationError("No cutoff configured")
        return parsed

    @property
    def periods(self) -> list[PricePeriod]:
        return [PricePeriod.from_dict(p) for p in self.entry.options.get(CONF_PERIODS, [])]

    async def async_run(self, dry_run: bool) -> BackfillResult:
        """Run the calculation and (optionally) write the statistics."""
        if not self.periods:
            is_de = (self.hass.config.language or "").lower().startswith("de")
            raise ServiceValidationError(
                "Keine Preise hinterlegt – bitte unter „Konfigurieren → Preiszeitraum hinzufügen“ "
                "mindestens einen Preis eintragen."
                if is_de
                else "No prices configured – please add at least one price under "
                "Configure → Add price period."
            )
        if self._lock.locked():
            raise ServiceValidationError("A backfill is already running")

        async with self._lock:
            result = await async_backfill(
                self.hass,
                source_statistic=self.source_statistic,
                cost_statistic=self.cost_statistic,
                cutoff=self.cutoff,
                start=self.start,
                periods=self.periods,
                dry_run=dry_run,
            )

        self.last_result = result
        async_dispatcher_send(self.hass, signal_result_updated(self.entry.entry_id))
        self._notify(result)
        return result

    def _notify(self, result: BackfillResult) -> None:
        unit = result.unit or ""
        is_de = (self.hass.config.language or "").lower().startswith("de")
        local = lambda d: dt_util.as_local(d).strftime("%d.%m.%Y %H:%M") if d else "-"  # noqa: E731
        if is_de:
            title = (
                f"{self.entry.title}: Vorschau"
                if result.dry_run
                else f"{self.entry.title}: Kosten nachgetragen"
            )
            lines = [
                f"**Quelle:** `{result.source_statistic}`",
                f"**Ziel:** `{result.cost_statistic}`",
                f"**Zeitraum:** {local(result.first_hour)} – {local(result.cutoff)}",
                f"**Stunden:** {result.hours}",
                f"**Energie:** {result.energy:.2f}",
                f"**Kosten:** {result.cost:.2f} {unit}",
                f"**Bisheriger Wert vor Endzeitpunkt:** {result.previous_sum_before_cutoff:.2f} {unit}",
                f"**Korrektur späterer Werte:** {result.adjustment:+.2f} {unit}",
            ]
            if result.period_breakdown:
                lines.append("**Aufschlüsselung nach Zeitraum:**")
                for b in result.period_breakdown:
                    tariff = f" ({b['tariff']})" if b.get("tariff") else ""
                    lines.append(
                        f"- {b['period']}{tariff}: {b['energy']:.2f} × {b['price']} = **{b['cost']:.2f} {unit}**"
                    )
            if result.hours_without_price:
                lines.append(
                    f"⚠️ **{result.hours_without_price} Stunden ohne Preis** "
                    f"({result.energy_without_price:.2f} Einheiten) wurden mit 0 berechnet."
                )
            if result.neutralised_rows:
                lines.append(
                    f"ℹ️ {result.neutralised_rows} vorhandene Einträge ohne Quelldaten wurden neutralisiert."
                )
            if result.dry_run:
                if result.hours_without_price:
                    lines.append(
                        "\nEs wurde **nichts** geschrieben. **Kosten schreiben** ist gesperrt, bis alle Stunden vor dem Endzeitpunkt durch einen Preiszeitraum abgedeckt sind."
                    )
                else:
                    lines.append(
                        "\nEs wurde **nichts** geschrieben. Zum Übernehmen „Kosten schreiben“ drücken."
                    )
        else:
            title = (
                f"{self.entry.title}: preview"
                if result.dry_run
                else f"{self.entry.title}: costs written"
            )
            lines = [
                f"**Source:** `{result.source_statistic}`",
                f"**Target:** `{result.cost_statistic}`",
                f"**Period:** {local(result.first_hour)} – {local(result.cutoff)}",
                f"**Hours:** {result.hours}",
                f"**Energy:** {result.energy:.2f}",
                f"**Costs:** {result.cost:.2f} {unit}",
                f"**Previous value before cutoff:** {result.previous_sum_before_cutoff:.2f} {unit}",
                f"**Adjustment of later values:** {result.adjustment:+.2f} {unit}",
            ]
            if result.period_breakdown:
                lines.append("**Breakdown by period:**")
                for b in result.period_breakdown:
                    tariff = f" ({b['tariff']})" if b.get("tariff") else ""
                    lines.append(
                        f"- {b['period']}{tariff}: {b['energy']:.2f} × {b['price']} = **{b['cost']:.2f} {unit}**"
                    )
            if result.hours_without_price:
                lines.append(
                    f"⚠️ **{result.hours_without_price} hours without a price** "
                    f"({result.energy_without_price:.2f} units) were calculated with 0."
                )
            if result.neutralised_rows:
                lines.append(
                    f"ℹ️ {result.neutralised_rows} existing rows without source data were neutralised."
                )
            if result.dry_run:
                if result.hours_without_price:
                    lines.append(
                        "\n**Nothing** was written. **Write costs** is blocked until all hours before the cutoff are covered by a price period."
                    )
                else:
                    lines.append("\n**Nothing** was written. Press “Write costs” to apply.")
        persistent_notification.async_create(
            self.hass,
            "\n\n".join(lines),
            title=title,
            notification_id=f"{DOMAIN}_{self.entry.entry_id}",
        )


type BackfillConfigEntry = ConfigEntry[BackfillManager]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the service."""

    async def _async_handle_run(call: ServiceCall) -> ServiceResponse:
        entry_id = call.data[ATTR_CONFIG_ENTRY_ID]
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(f"Config entry '{entry_id}' not found or not loaded")
        manager: BackfillManager = entry.runtime_data
        result = await manager.async_run(call.data[ATTR_DRY_RUN])
        return result.as_dict()

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_RUN,
        _async_handle_run,
        schema=SERVICE_RUN_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BackfillConfigEntry) -> bool:
    """Set up from a config entry."""
    entry.runtime_data = BackfillManager(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: BackfillConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: BackfillConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
