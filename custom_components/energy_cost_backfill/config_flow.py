"""Config and options flow for Energy Cost Backfill."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.recorder.statistics import async_list_statistic_ids
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .backfill import PricePeriod, async_find_first_hour, floor_to_hour
from .const import (
    CONF_ADD_ANOTHER,
    CONF_BACK,
    CONF_COST_STATISTIC,
    CONF_CUTOFF,
    CONF_EDIT,
    CONF_PERIOD_END,
    CONF_PERIOD_OFF_PEAK_END,
    CONF_PERIOD_OFF_PEAK_PRICE,
    CONF_PERIOD_OFF_PEAK_START,
    CONF_PERIOD_PRICE,
    CONF_PERIOD_START,
    CONF_PERIODS,
    CONF_REMOVE,
    CONF_SOURCE_STATISTIC,
    CONF_START,
    DOMAIN,
)

SOURCE_UNIT_CLASSES = {"energy", "volume"}


async def _async_statistic_options(
    hass: HomeAssistant, *, source: bool
) -> list[selector.SelectOptionDict]:
    """Build select options from all statistics that have a sum."""
    stats = await async_list_statistic_ids(hass, statistic_type="sum")
    all_options: list[selector.SelectOptionDict] = []
    filtered: list[selector.SelectOptionDict] = []
    for stat in stats:
        statistic_id = stat["statistic_id"]
        unit = stat.get("statistics_unit_of_measurement") or ""
        name = stat.get("name") or statistic_id
        option = selector.SelectOptionDict(
            value=statistic_id, label=f"{name} ({statistic_id}) [{unit}]"
        )
        all_options.append(option)
        is_source = stat.get("unit_class") in SOURCE_UNIT_CLASSES
        if is_source == source:
            filtered.append(option)
    result = filtered or all_options
    return sorted(result, key=lambda o: o["label"].lower())


DEFAULT_PRICE_FALLBACK = -10.0
V2_PRICE_RESOURCES = {"electricity", "gas", "water", "heat"}


def _iter_energy_price_items(data: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Extract price-bearing entries from Energy Dashboard v1 or v2 data."""
    if not data:
        return []

    if "sources" in data:
        return [
            source
            for source in (data.get("sources") or [])
            if source.get("resource") in V2_PRICE_RESOURCES and source.get("type") == "meter"
        ]

    items: list[dict[str, Any]] = []
    for source in data.get("energy_sources") or []:
        source_type = source.get("type")
        if source_type == "grid":
            items.append(source)
            items.extend(source.get("flow_from") or [])
            items.extend(source.get("flow_to") or [])
        elif source_type in ("gas", "water"):
            items.append(source)
    return items


def _extract_energy_dashboard_price(
    hass: HomeAssistant,
    data: dict[str, Any] | None,
    source_statistic: str,
    cost_statistic: str,
) -> float:
    """Resolve the configured price from Energy Dashboard v1 or v2 data."""
    for item in _iter_energy_price_items(data):
        is_export = (
            cost_statistic == item.get("stat_compensation")
            or source_statistic == item.get("stat_energy_to")
        )
        is_import = (
            cost_statistic == item.get("stat_cost")
            or source_statistic == item.get("stat_energy_from")
        )
        if not (is_export or is_import):
            continue

        if is_export:
            key_pairs: tuple[tuple[str, str], ...] = (
                ("number_energy_price_export", "entity_energy_price_export"),
            )
            # v1 flow_to export-only entries have no import fields and use the generic keys
            if item.get("stat_energy_from") is None and item.get("stat_cost") is None:
                key_pairs = (
                    ("number_energy_price_export", "entity_energy_price_export"),
                    ("number_energy_price", "entity_energy_price"),
                )
        else:
            key_pairs = (("number_energy_price", "entity_energy_price"),)

        for number_key, entity_key in key_pairs:
            if (number_price := item.get(number_key)) is not None:
                return float(number_price)
            if entity_id := item.get(entity_key):
                if (state := hass.states.get(entity_id)) is not None:
                    try:
                        return float(state.state)
                    except (TypeError, ValueError):
                        pass

    return DEFAULT_PRICE_FALLBACK


async def _async_energy_dashboard_price(
    hass: HomeAssistant, source_statistic: str, cost_statistic: str
) -> float:
    """Return the configured price from the energy dashboard, or -10 as fallback."""
    try:
        from homeassistant.components.energy.data import async_get_manager

        manager = await async_get_manager(hass)
        data = manager.data
    except Exception:  # pragma: no cover - energy component unavailable
        return DEFAULT_PRICE_FALLBACK

    return _extract_energy_dashboard_price(hass, data, source_statistic, cost_statistic)


def _uncovered_ranges(
    first_date: date, last_date: date, periods: list[PricePeriod]
) -> list[tuple[date, date]]:
    """Return sorted (start, end) date gaps between first_date and last_date."""
    if first_date > last_date:
        return []
    gaps: list[tuple[date, date]] = []
    cursor = first_date
    for period in sorted(periods, key=lambda p: p.start):
        p_end = period.end or date.max
        if p_end < cursor:
            continue
        if period.start > last_date:
            break
        if period.start > cursor:
            gaps.append((cursor, min(period.start - timedelta(days=1), last_date)))
        if p_end >= last_date:
            cursor = last_date + timedelta(days=1)
            break
        cursor = p_end + timedelta(days=1)
    if cursor <= last_date:
        gaps.append((cursor, last_date))
    return gaps


async def _async_period_context(
    hass: HomeAssistant,
    source_statistic: str,
    cost_statistic: str,
    start_iso: str | None,
    cutoff_iso: str | None,
    periods: list[dict[str, Any]],
    user_input: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Return (suggested values, description placeholders) for period forms."""
    first_hour = await async_find_first_hour(hass, source_statistic)
    first_date = dt_util.as_local(first_hour).date() if first_hour else None
    start_dt: datetime | None = dt_util.parse_datetime(start_iso) if start_iso else None
    if start_dt is not None:
        start_date = dt_util.as_local(start_dt).date()
        effective_first = max(first_date, start_date) if first_date else start_date
        effective_first_dt = max(first_hour, start_dt) if first_hour else start_dt
    else:
        effective_first = first_date
        effective_first_dt = first_hour

    cutoff_dt: datetime | None = dt_util.parse_datetime(cutoff_iso) if cutoff_iso else None
    last_date = (
        dt_util.as_local(cutoff_dt - timedelta(seconds=1)).date()
        if cutoff_dt is not None
        else None
    )

    no_hours_before_cutoff = (
        effective_first_dt is not None and cutoff_dt is not None and effective_first_dt >= cutoff_dt
    )

    gaps: list[tuple[date, date]] = []
    if not no_hours_before_cutoff and effective_first is not None and last_date is not None:
        parsed_periods = [PricePeriod.from_dict(p) for p in periods]
        gaps = _uncovered_ranges(effective_first, last_date, parsed_periods)

    is_de = (hass.config.language or "").lower().startswith("de")
    if no_hours_before_cutoff:
        missing_text = (
            "Keine (keine Verbrauchsdaten vor dem Endzeitpunkt)"
            if is_de
            else "None (no consumption data before end time)"
        )
    elif gaps:
        missing_text = ", ".join(
            s.strftime("%d.%m.%Y")
            if s == e
            else f"{s.strftime('%d.%m.%Y')} – {e.strftime('%d.%m.%Y')}"
            for s, e in gaps
        )
    elif effective_first is not None and last_date is not None:
        missing_text = "Keine (alles abgedeckt)" if is_de else "None (all covered)"
    else:
        missing_text = "-"

    placeholders = {
        "first_date": effective_first.strftime("%d.%m.%Y") if effective_first else "-",
        "cutoff": _format_dt_local(cutoff_dt) if cutoff_dt else "-",
        "missing": missing_text,
    }

    if user_input is not None:
        return user_input, placeholders

    price = await _async_energy_dashboard_price(hass, source_statistic, cost_statistic)
    suggested: dict[str, Any] = {CONF_PERIOD_PRICE: price}
    if gaps:
        gap_start, gap_end = gaps[0]
        suggested[CONF_PERIOD_START] = gap_start.isoformat()
        if last_date is not None and gap_end < last_date:
            suggested[CONF_PERIOD_END] = gap_end.isoformat()
    elif effective_first is not None and not periods:
        suggested[CONF_PERIOD_START] = effective_first.isoformat()

    return suggested, placeholders


def _parse_cutoff(value: str) -> str | None:
    """Selector returns local naive 'YYYY-MM-DD HH:MM:SS'."""
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return floor_to_hour(parsed).isoformat()


def _is_future(iso_value: str) -> bool:
    """Return True if the parsed timestamp lies in the future."""
    parsed = dt_util.parse_datetime(iso_value)
    return parsed is not None and parsed > dt_util.utcnow()


def _cutoff_default(value: str | None) -> str | None:
    if not value or (parsed := dt_util.parse_datetime(value)) is None:
        return None
    return dt_util.as_local(parsed).strftime("%Y-%m-%d %H:%M:%S")


def _format_dt_local(value: datetime | None) -> str:
    """Format a datetime in local DD.MM.YYYY HH:MM format."""
    if value is None:
        return "-"
    return dt_util.as_local(value).strftime("%d.%m.%Y %H:%M")


def _cutoff_placeholders(
    hass: HomeAssistant, first_source: datetime | None, first_cost: datetime | None
) -> dict[str, str]:
    """Return description placeholders for the mode and cutoff forms."""
    is_de = (hass.config.language or "").lower().startswith("de")
    same_start_note = ""
    mode_hint = ""
    if first_source is not None and first_cost is not None:
        if first_source >= first_cost:
            same_start_note = (
                "\n\nℹ️ **Hinweis:** Deine Kostenstatistik beginnt bereits zusammen mit deinen "
                "Verbrauchsdaten – ein Nachtragen ist nur nötig, wenn du dazwischen falsche "
                "Preise korrigieren willst."
                if is_de
                else "\n\nℹ️ **Note:** Your cost statistic already starts together with your "
                "consumption data – backfilling is only needed if you want to correct wrong "
                "prices in between."
            )
            mode_hint = (
                "\n\nℹ️ **Empfehlung:** Deine Kostenstatistik beginnt bereits zusammen mit deinen "
                "Verbrauchsdaten. Wähle **Bestehenden Zeitraum korrigieren**, falls du einen "
                "falschen Preis überschreiben möchtest."
                if is_de
                else "\n\nℹ️ **Recommendation:** Your cost statistic already starts together with "
                "your consumption data. Choose **Fix existing period** if you want to overwrite a "
                "wrong price."
            )
        else:
            mode_hint = (
                "\n\nℹ️ **Empfehlung:** Zwischen deinen ersten Verbrauchsdaten und deinem ersten "
                "Kostenwert fehlen noch Kosten. Wähle **Fehlende Kosten nachtragen**."
                if is_de
                else "\n\nℹ️ **Recommendation:** Costs are missing between your first consumption "
                "data and your first cost value. Choose **Backfill missing costs**."
            )
    return {
        "first_source": _format_dt_local(first_source),
        "detected": _format_dt_local(first_cost),
        "same_start_note": same_start_note,
        "mode_hint": mode_hint,
    }


def _period_schema(
    *,
    include_add_another: bool = False,
    include_back: bool = False,
    off_peak_collapsed: bool = True,
) -> vol.Schema:
    req = vol.Optional if include_back else vol.Required
    fields: dict[Any, Any] = {
        req(CONF_PERIOD_START): selector.DateSelector(),
        vol.Optional(CONF_PERIOD_END): selector.DateSelector(),
        req(CONF_PERIOD_PRICE): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=-10, max=10, step="any", mode=selector.NumberSelectorMode.BOX
            )
        ),
        vol.Optional("off_peak"): section(
            vol.Schema(
                {
                    vol.Optional(CONF_PERIOD_OFF_PEAK_PRICE): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=-10, max=10, step="any", mode=selector.NumberSelectorMode.BOX
                        )
                    ),
                    vol.Optional(CONF_PERIOD_OFF_PEAK_START): selector.TimeSelector(),
                    vol.Optional(CONF_PERIOD_OFF_PEAK_END): selector.TimeSelector(),
                }
            ),
            {"collapsed": off_peak_collapsed},
        ),
    }
    if include_add_another:
        fields[vol.Optional(CONF_ADD_ANOTHER, default=False)] = selector.BooleanSelector()
    if include_back:
        fields[vol.Optional(CONF_BACK, default=False)] = selector.BooleanSelector()
    return vol.Schema(fields)


def _validate_period(
    user_input: dict[str, Any], existing: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (stored period, error key)."""
    if not user_input.get(CONF_PERIOD_START) or user_input.get(CONF_PERIOD_PRICE) is None:
        return None, "missing_fields"
    period_dict: dict[str, Any] = {
        CONF_PERIOD_START: user_input[CONF_PERIOD_START],
        CONF_PERIOD_END: user_input.get(CONF_PERIOD_END) or None,
        CONF_PERIOD_PRICE: float(user_input[CONF_PERIOD_PRICE]),
    }

    off_peak = user_input.get("off_peak") or {}
    op_price = off_peak.get(CONF_PERIOD_OFF_PEAK_PRICE)
    op_start = off_peak.get(CONF_PERIOD_OFF_PEAK_START)
    op_end = off_peak.get(CONF_PERIOD_OFF_PEAK_END)
    if op_price is not None or op_start or op_end:
        if op_price is None or not op_start or not op_end:
            return None, "missing_off_peak_fields"
        op_start_hhmm = str(op_start)[:5]
        op_end_hhmm = str(op_end)[:5]
        if op_start_hhmm[3:5] != "00" or op_end_hhmm[3:5] != "00":
            return None, "off_peak_full_hours_only"
        if int(op_start_hhmm[:2]) == int(op_end_hhmm[:2]):
            return None, "invalid_off_peak_window"
        period_dict[CONF_PERIOD_OFF_PEAK_PRICE] = float(op_price)
        period_dict[CONF_PERIOD_OFF_PEAK_START] = op_start_hhmm
        period_dict[CONF_PERIOD_OFF_PEAK_END] = op_end_hhmm

    try:
        period = PricePeriod.from_dict(period_dict)
    except ValueError:
        return None, "invalid_date"
    if period.end is not None and period.end < period.start:
        return None, "end_before_start"
    if any(period.overlaps(PricePeriod.from_dict(p)) for p in existing):
        return None, "overlap"
    return period_dict, None


def _sorted_periods(periods: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(periods, key=lambda p: p[CONF_PERIOD_START])


def _period_label(period: dict[str, Any]) -> str:
    start = date.fromisoformat(period[CONF_PERIOD_START]).strftime("%d.%m.%Y")
    end = (
        date.fromisoformat(period[CONF_PERIOD_END]).strftime("%d.%m.%Y")
        if period.get(CONF_PERIOD_END)
        else "…"
    )
    base = f"{start} – {end}: {period[CONF_PERIOD_PRICE]}"
    if period.get(CONF_PERIOD_OFF_PEAK_PRICE) is not None:
        base += (
            f" (NT {period[CONF_PERIOD_OFF_PEAK_START]}–"
            f"{period[CONF_PERIOD_OFF_PEAK_END]}: {period[CONF_PERIOD_OFF_PEAK_PRICE]})"
        )
    return base


class EnergyCostBackfillConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the initial setup."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._periods: list[dict[str, Any]] = []
        self._mode: str = "backfill"

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return EnergyCostBackfillOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose source and target statistic."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_SOURCE_STATISTIC] == user_input[CONF_COST_STATISTIC]:
                errors["base"] = "same_statistic"
            elif any(
                entry.unique_id == user_input[CONF_COST_STATISTIC]
                or entry.data.get(CONF_COST_STATISTIC) == user_input[CONF_COST_STATISTIC]
                for entry in self._async_current_entries()
            ):
                return self.async_abort(reason="already_configured")
            else:
                self._data.update(user_input)
                return await self.async_step_mode()

        source_options = await _async_statistic_options(self.hass, source=True)
        cost_options = await _async_statistic_options(self.hass, source=False)
        if not source_options:
            return self.async_abort(reason="no_statistics")

        is_de = (self.hass.config.language or "").lower().startswith("de")
        default_name = "Energiekosten nachtragen" if is_de else "Energy cost backfill"

        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=default_name): selector.TextSelector(),
                vol.Required(CONF_SOURCE_STATISTIC): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=source_options, mode=selector.SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Required(CONF_COST_STATISTIC): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=cost_options, mode=selector.SelectSelectorMode.DROPDOWN
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or self._data),
            errors=errors,
        )

    async def async_step_mode(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask whether the user wants to backfill missing history or fix an existing period."""
        first_source = await async_find_first_hour(self.hass, self._data[CONF_SOURCE_STATISTIC])
        first_cost = await async_find_first_hour(self.hass, self._data[CONF_COST_STATISTIC])
        return self.async_show_menu(
            step_id="mode",
            menu_options=["backfill", "fix", "user"],
            description_placeholders=_cutoff_placeholders(self.hass, first_source, first_cost),
        )

    async def async_step_backfill(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Backfill missing costs from the very beginning up to a cutoff."""
        self._mode = "backfill"
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_BACK):
                return await self.async_step_mode()
            raw_cutoff = user_input.get(CONF_CUTOFF)
            cutoff: str | None = None
            if not raw_cutoff or (cutoff := _parse_cutoff(raw_cutoff)) is None:
                errors[CONF_CUTOFF] = "invalid_date"
            elif _is_future(cutoff):
                errors[CONF_CUTOFF] = "future_date"
            if not errors:
                self._data[CONF_START] = None
                self._data[CONF_CUTOFF] = cutoff
                return await self.async_step_period()

        first_source = await async_find_first_hour(self.hass, self._data[CONF_SOURCE_STATISTIC])
        first_cost = await async_find_first_hour(self.hass, self._data[CONF_COST_STATISTIC])
        default = _cutoff_default(self._data.get(CONF_CUTOFF)) or (
            _cutoff_default(first_cost.isoformat()) if first_cost else None
        )
        schema = vol.Schema(
            {
                vol.Optional(CONF_CUTOFF): selector.DateTimeSelector(),
                vol.Optional(CONF_BACK, default=False): selector.BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="backfill",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                user_input if user_input is not None else ({CONF_CUTOFF: default} if default else {}),
            ),
            errors=errors,
            description_placeholders=_cutoff_placeholders(self.hass, first_source, first_cost),
        )

    async def async_step_fix(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Fix an existing period with explicit From and Until timestamps."""
        self._mode = "fix"
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_BACK):
                return await self.async_step_mode()
            raw_start = user_input.get(CONF_START)
            start: str | None = None
            if not raw_start or (start := _parse_cutoff(raw_start)) is None:
                errors[CONF_START] = "invalid_date"
            raw_cutoff = user_input.get(CONF_CUTOFF)
            cutoff: str | None = None
            if not raw_cutoff or (cutoff := _parse_cutoff(raw_cutoff)) is None:
                errors[CONF_CUTOFF] = "invalid_date"
            elif _is_future(cutoff):
                errors[CONF_CUTOFF] = "future_date"
            if not errors and start is not None and cutoff is not None and start >= cutoff:
                errors["base"] = "start_after_cutoff"
            if not errors:
                self._data[CONF_START] = start
                self._data[CONF_CUTOFF] = cutoff
                return await self.async_step_period()

        first_source = await async_find_first_hour(self.hass, self._data[CONF_SOURCE_STATISTIC])
        first_cost = await async_find_first_hour(self.hass, self._data[CONF_COST_STATISTIC])
        schema = vol.Schema(
            {
                vol.Optional(CONF_START): selector.DateTimeSelector(),
                vol.Optional(CONF_CUTOFF): selector.DateTimeSelector(),
                vol.Optional(CONF_BACK, default=False): selector.BooleanSelector(),
            }
        )
        suggested: dict[str, Any] = {}
        if start_val := _cutoff_default(self._data.get(CONF_START)):
            suggested[CONF_START] = start_val
        if cutoff_val := _cutoff_default(self._data.get(CONF_CUTOFF)):
            suggested[CONF_CUTOFF] = cutoff_val
        return self.async_show_form(
            step_id="fix",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input if user_input is not None else suggested
            ),
            errors=errors,
            description_placeholders=_cutoff_placeholders(self.hass, first_source, first_cost),
        )

    async def async_step_period(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Add price periods."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_BACK):
                if self._mode == "fix":
                    return await self.async_step_fix()
                return await self.async_step_backfill()
            period, error = _validate_period(user_input, self._periods)
            if error:
                errors["base"] = error
            else:
                self._periods.append(period)
                if not user_input.get(CONF_ADD_ANOTHER):
                    await self.async_set_unique_id(self._data[CONF_COST_STATISTIC])
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=self._data.pop(CONF_NAME),
                        data=self._data,
                        options={
                            CONF_START: self._data.get(CONF_START),
                            CONF_CUTOFF: self._data[CONF_CUTOFF],
                            CONF_PERIODS: _sorted_periods(self._periods),
                        },
                    )
                user_input = None

        suggested, placeholders = await _async_period_context(
            self.hass,
            self._data[CONF_SOURCE_STATISTIC],
            self._data[CONF_COST_STATISTIC],
            self._data.get(CONF_START),
            self._data.get(CONF_CUTOFF),
            self._periods,
            user_input,
        )
        schema = self.add_suggested_values_to_schema(
            _period_schema(include_add_another=True, include_back=True), suggested
        )
        return self.async_show_form(
            step_id="period",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                **placeholders,
                "periods": "\n".join(f"- {_period_label(p)}" for p in _sorted_periods(self._periods))
                or "-",
            },
        )


class EnergyCostBackfillOptionsFlow(OptionsFlow):
    """Manage price periods and cutoff."""

    def __init__(self) -> None:
        self._periods: list[dict[str, Any]] | None = None
        self._start: str | None = None
        self._cutoff: str | None = None
        self._edit_index: int | None = None

    def _ensure_loaded(self) -> None:
        if self._periods is None:
            self._periods = list(self.config_entry.options.get(CONF_PERIODS, []))
            self._start = self.config_entry.options.get(
                CONF_START, self.config_entry.data.get(CONF_START)
            )
            self._cutoff = self.config_entry.options.get(
                CONF_CUTOFF, self.config_entry.data.get(CONF_CUTOFF)
            )

    def _summary(self) -> dict[str, str]:
        assert self._periods is not None
        is_de = (self.hass.config.language or "").lower().startswith("de")
        start_dt = dt_util.parse_datetime(self._start) if self._start else None
        cutoff_dt = dt_util.parse_datetime(self._cutoff) if self._cutoff else None
        return {
            "source": self.config_entry.data[CONF_SOURCE_STATISTIC],
            "target": self.config_entry.data[CONF_COST_STATISTIC],
            "periods": "\n".join(f"- {_period_label(p)}" for p in _sorted_periods(self._periods))
            or "-",
            "start": _format_dt_local(start_dt) if start_dt else ("Beginn" if is_de else "Beginning"),
            "cutoff": _format_dt_local(cutoff_dt),
        }

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._ensure_loaded()
        menu = ["add_period", "cutoff", "save"]
        if self._periods:
            menu.insert(1, "edit_period")
            menu.insert(2, "remove_period")
        return self.async_show_menu(
            step_id="init", menu_options=menu, description_placeholders=self._summary()
        )

    async def async_step_add_period(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._ensure_loaded()
        assert self._periods is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_BACK):
                return await self.async_step_init()
            period, error = _validate_period(user_input, self._periods)
            if error:
                errors["base"] = error
            else:
                self._periods.append(period)
                return await self.async_step_init()
        suggested, placeholders = await _async_period_context(
            self.hass,
            self.config_entry.data[CONF_SOURCE_STATISTIC],
            self.config_entry.data[CONF_COST_STATISTIC],
            self._start,
            self._cutoff,
            self._periods,
            user_input,
        )
        return self.async_show_form(
            step_id="add_period",
            data_schema=self.add_suggested_values_to_schema(
                _period_schema(include_back=True), suggested
            ),
            errors=errors,
            description_placeholders={**self._summary(), **placeholders},
        )

    async def async_step_edit_period(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which price period to edit."""
        self._ensure_loaded()
        assert self._periods is not None
        sorted_periods = _sorted_periods(self._periods)
        if not sorted_periods:
            return await self.async_step_init()
        if len(sorted_periods) == 1 and user_input is None:
            self._edit_index = 0
            return await self.async_step_edit_period_item()

        if user_input is not None:
            if user_input.get(CONF_BACK):
                return await self.async_step_init()
            if (selected := user_input.get(CONF_EDIT)) is not None:
                self._edit_index = int(selected)
                return await self.async_step_edit_period_item()

        options = [
            selector.SelectOptionDict(value=str(i), label=_period_label(p))
            for i, p in enumerate(sorted_periods)
        ]
        return self.async_show_form(
            step_id="edit_period",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_EDIT, default="0"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options, mode=selector.SelectSelectorMode.DROPDOWN
                        )
                    ),
                    vol.Optional(CONF_BACK, default=False): selector.BooleanSelector(),
                }
            ),
        )

    async def async_step_edit_period_item(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit the selected price period."""
        self._ensure_loaded()
        assert self._periods is not None
        sorted_periods = _sorted_periods(self._periods)
        if self._edit_index is None or self._edit_index >= len(sorted_periods):
            return await self.async_step_init()

        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_BACK):
                return await self.async_step_init()
            others = [p for i, p in enumerate(sorted_periods) if i != self._edit_index]
            period, error = _validate_period(user_input, others)
            if error:
                errors["base"] = error
            else:
                assert period is not None
                sorted_periods[self._edit_index] = period
                self._periods = sorted_periods
                self._edit_index = None
                return await self.async_step_init()

        current = sorted_periods[self._edit_index]
        has_off_peak = current.get(CONF_PERIOD_OFF_PEAK_PRICE) is not None
        suggested: dict[str, Any]
        if user_input is not None:
            suggested = user_input
        else:
            suggested = {
                CONF_PERIOD_START: current[CONF_PERIOD_START],
                CONF_PERIOD_PRICE: current[CONF_PERIOD_PRICE],
            }
            if current.get(CONF_PERIOD_END):
                suggested[CONF_PERIOD_END] = current[CONF_PERIOD_END]
            if has_off_peak:
                suggested["off_peak"] = {
                    CONF_PERIOD_OFF_PEAK_PRICE: current[CONF_PERIOD_OFF_PEAK_PRICE],
                    CONF_PERIOD_OFF_PEAK_START: current[CONF_PERIOD_OFF_PEAK_START],
                    CONF_PERIOD_OFF_PEAK_END: current[CONF_PERIOD_OFF_PEAK_END],
                }

        return self.async_show_form(
            step_id="edit_period_item",
            data_schema=self.add_suggested_values_to_schema(
                _period_schema(include_back=True, off_peak_collapsed=not has_off_peak), suggested
            ),
            errors=errors,
            description_placeholders={"current": _period_label(current)},
        )

    async def async_step_remove_period(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._ensure_loaded()
        assert self._periods is not None
        if user_input is not None:
            if user_input.get(CONF_BACK):
                return await self.async_step_init()
            remove = set(user_input.get(CONF_REMOVE, []))
            self._periods = [
                p for i, p in enumerate(_sorted_periods(self._periods)) if str(i) not in remove
            ]
            return await self.async_step_init()
        options = [
            selector.SelectOptionDict(value=str(i), label=_period_label(p))
            for i, p in enumerate(_sorted_periods(self._periods))
        ]
        return self.async_show_form(
            step_id="remove_period",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_REMOVE, default=[]): selector.SelectSelector(
                        selector.SelectSelectorConfig(options=options, multiple=True)
                    ),
                    vol.Optional(CONF_BACK, default=False): selector.BooleanSelector(),
                }
            ),
        )

    async def async_step_cutoff(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._ensure_loaded()
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_BACK):
                return await self.async_step_init()
            raw_start = (user_input.get("advanced") or {}).get(CONF_START) or user_input.get(
                CONF_START
            )
            start: str | None = None
            if raw_start:
                start = _parse_cutoff(raw_start)
                if start is None:
                    errors[CONF_START] = "invalid_date"
            raw_cutoff = user_input.get(CONF_CUTOFF)
            cutoff: str | None = None
            if not raw_cutoff or (cutoff := _parse_cutoff(raw_cutoff)) is None:
                errors[CONF_CUTOFF] = "invalid_date"
            elif _is_future(cutoff):
                errors[CONF_CUTOFF] = "future_date"
            if not errors and start is not None and cutoff is not None and start >= cutoff:
                errors["base"] = "start_after_cutoff"
            if not errors:
                self._start = start
                self._cutoff = cutoff
                return await self.async_step_init()

        first_source = await async_find_first_hour(
            self.hass, self.config_entry.data[CONF_SOURCE_STATISTIC]
        )
        first_cost = await async_find_first_hour(
            self.hass, self.config_entry.data[CONF_COST_STATISTIC]
        )
        schema = vol.Schema(
            {
                vol.Optional(CONF_CUTOFF): selector.DateTimeSelector(),
                vol.Optional("advanced"): section(
                    vol.Schema({vol.Optional(CONF_START): selector.DateTimeSelector()}),
                    {"collapsed": self._start is None},
                ),
                vol.Optional(CONF_BACK, default=False): selector.BooleanSelector(),
            }
        )
        suggested: dict[str, Any] = {}
        if cutoff_val := _cutoff_default(self._cutoff):
            suggested[CONF_CUTOFF] = cutoff_val
        if start_val := _cutoff_default(self._start):
            suggested["advanced"] = {CONF_START: start_val}
        return self.async_show_form(
            step_id="cutoff",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input if user_input is not None else suggested
            ),
            errors=errors,
            description_placeholders=_cutoff_placeholders(self.hass, first_source, first_cost),
        )

    async def async_step_save(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._ensure_loaded()
        return self.async_create_entry(
            data={
                CONF_START: self._start,
                CONF_CUTOFF: self._cutoff,
                CONF_PERIODS: _sorted_periods(self._periods or []),
            }
        )
