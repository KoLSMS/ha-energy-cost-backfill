"""Core logic: recalculate historic cost statistics from energy statistics.

How it works
------------
The energy dashboard computes the costs of a period as the difference of the
``sum`` column of the cost statistic (e.g. ``sensor.grid_consumption_cost``).
Before a price was configured this statistic simply did not exist.

For every hour *before* the configured cutoff we

1. take the hourly energy delta of the source statistic (in kWh / m³),
2. multiply it with the price that was valid on that (local) day,
3. write a running total as new ``sum`` into the cost statistic.

All already existing rows of the cost statistic starting at the cutoff are
shifted by ``new_total - old_sum_before_cutoff`` so that the statistic stays
continuous and the first real hour does not show a negative/huge jump.

Because the cutoff is fixed, running the backfill again is idempotent:
already imported hours are overwritten with the same values and the
adjustment becomes ``0`` (or the difference, if prices were changed).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import partial
import logging
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    async_import_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_PERIOD_END,
    CONF_PERIOD_OFF_PEAK_END,
    CONF_PERIOD_OFF_PEAK_PRICE,
    CONF_PERIOD_OFF_PEAK_START,
    CONF_PERIOD_PRICE,
    CONF_PERIOD_START,
)

_LOGGER = logging.getLogger(__name__)

# Long-term statistics cannot be older than this anyway.
EPOCH = datetime(2000, 1, 1, tzinfo=dt_util.UTC)

# Energy is normalised to kWh, gas/water to m³ so that prices are per kWh/m³.
SOURCE_UNITS: dict[str, str] = {
    "energy": UnitOfEnergy.KILO_WATT_HOUR,
    "volume": UnitOfVolume.CUBIC_METERS,
}

ROUND_DIGITS = 6
PENDING_STORAGE_KEY = "energy_cost_backfill.pending_adjustments"
PENDING_STORAGE_VERSION = 1
_SUM_TOLERANCE = 1e-4


class BackfillError(HomeAssistantError):
    """Raised when the backfill cannot be performed."""


def _get_pending_store(hass: HomeAssistant) -> Store[dict[str, dict[str, Any]]] | None:
    """Return a HA Store for pending post-cutoff adjustments, or None for minimal mocks."""
    if not hasattr(hass, "data") or not hasattr(hass.config, "path"):
        return None
    return Store(hass, PENDING_STORAGE_VERSION, PENDING_STORAGE_KEY)


async def _load_pending_adjustment(
    hass: HomeAssistant, cost_statistic: str
) -> dict[str, Any] | None:
    store = _get_pending_store(hass)
    if store is None:
        return None
    data = await store.async_load() or {}
    return data.get(cost_statistic)


async def _save_pending_adjustment(
    hass: HomeAssistant, cost_statistic: str, payload: dict[str, Any] | None
) -> None:
    store = _get_pending_store(hass)
    if store is None:
        return
    data = dict(await store.async_load() or {})
    if payload is None:
        if cost_statistic not in data:
            return
        data.pop(cost_statistic, None)
    else:
        data[cost_statistic] = payload
    await store.async_save(data)


async def _block_recorder(instance: Any, hass: HomeAssistant) -> None:
    if hasattr(instance, "async_block_till_done"):
        await instance.async_block_till_done()
    else:  # pragma: no cover - older recorder versions
        await hass.async_add_executor_job(instance.block_till_done)


async def _write_statistics(
    hass: HomeAssistant,
    cost_statistic: str,
    cost_meta: dict[str, Any],
    statistics: list[dict[str, Any]],
) -> None:
    if ":" in cost_statistic:
        async_add_external_statistics(hass, cost_meta, statistics)
    else:
        async_import_statistics(hass, cost_meta, statistics)


async def _verify_post_cutoff_shifted(
    hass: HomeAssistant,
    cost_statistic: str,
    checks: list[dict[str, Any]],
    adjustment: float,
) -> bool:
    """Return True if all recorded post-cutoff sample rows reflect the expected shift."""
    for check in checks:
        start = dt_util.parse_datetime(check["start"])
        if start is None:
            return False
        rows = await _async_sums(
            hass,
            cost_statistic,
            start,
            start + timedelta(seconds=1),
            period=check["period"],
        )
        if not rows:
            return False
        expected = round(float(check["old_sum"]) + adjustment, ROUND_DIGITS)
        if abs(rows[0][1] - expected) > _SUM_TOLERANCE:
            return False
    return True


def _parse_hour_minute(value: str) -> tuple[int, int]:
    """Return (hour, minute) from 'HH:MM' or 'HH:MM:SS'."""
    parts = value.split(":", maxsplit=2)
    return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0


@dataclass(frozen=True, slots=True)
class PricePeriod:
    """A price that was valid between two dates (both inclusive), with optional HT/NT."""

    start: date
    end: date | None
    price: float
    off_peak_price: float | None = None
    off_peak_start: str | None = None
    off_peak_end: str | None = None

    def covers(self, day: date) -> bool:
        """Return True if the period covers the given local day."""
        return self.start <= day and (self.end is None or day <= self.end)

    def is_off_peak(self, local_hour: int) -> bool:
        """Return True if local_hour falls into the configured off-peak (NT) window."""
        if (
            self.off_peak_price is None
            or not self.off_peak_start
            or not self.off_peak_end
        ):
            return False
        start_h, start_m = _parse_hour_minute(self.off_peak_start)
        end_h, end_m = _parse_hour_minute(self.off_peak_end)
        if start_m != 0 or end_m != 0:
            raise BackfillError(
                "Off-peak times must be on full hours (HH:00) because Home Assistant "
                f"statistics are hourly (got '{self.off_peak_start}'–'{self.off_peak_end}')."
            )
        if start_h == end_h:
            return False
        if start_h < end_h:
            return start_h <= local_hour < end_h
        return local_hour >= start_h or local_hour < end_h

    def price_for_hour(self, local_dt: datetime) -> tuple[float, bool]:
        """Return (effective_price, is_off_peak) for a local datetime."""
        if self.is_off_peak(local_dt.hour):
            assert self.off_peak_price is not None
            return self.off_peak_price, True
        return self.price, False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PricePeriod:
        """Create from stored config entry data."""
        end = data.get(CONF_PERIOD_END)
        off_peak_price = data.get(CONF_PERIOD_OFF_PEAK_PRICE)
        return cls(
            start=date.fromisoformat(data[CONF_PERIOD_START]),
            end=date.fromisoformat(end) if end else None,
            price=float(data[CONF_PERIOD_PRICE]),
            off_peak_price=float(off_peak_price) if off_peak_price is not None else None,
            off_peak_start=data.get(CONF_PERIOD_OFF_PEAK_START) or None,
            off_peak_end=data.get(CONF_PERIOD_OFF_PEAK_END) or None,
        )

    def label(self) -> str:
        """Return a human-readable date range label."""
        end_str = self.end.strftime("%d.%m.%Y") if self.end else "…"
        return f"{self.start.strftime('%d.%m.%Y')}–{end_str}"

    def overlaps(self, other: PricePeriod) -> bool:
        """Return True if both periods share at least one day."""
        self_end = self.end or date.max
        other_end = other.end or date.max
        return self.start <= other_end and other.start <= self_end


@dataclass(slots=True)
class BackfillResult:
    """Result of a (simulated) backfill run."""

    dry_run: bool
    source_statistic: str
    cost_statistic: str
    cutoff: datetime
    executed_at: datetime
    start: datetime | None = None
    unit: str | None = None
    first_hour: datetime | None = None
    last_hour: datetime | None = None
    hours: int = 0
    hours_without_price: int = 0
    energy: float = 0.0
    energy_without_price: float = 0.0
    cost: float = 0.0
    previous_sum_before_cutoff: float = 0.0
    adjustment: float = 0.0
    neutralised_rows: int = 0
    rows_after_cutoff: bool = False
    period_breakdown: list[dict[str, Any]] = field(default_factory=list)
    monthly_breakdown: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON serialisable representation."""
        return {
            "dry_run": self.dry_run,
            "source_statistic": self.source_statistic,
            "cost_statistic": self.cost_statistic,
            "start": self.start.isoformat() if self.start else None,
            "cutoff": self.cutoff.isoformat(),
            "executed_at": self.executed_at.isoformat(),
            "unit": self.unit,
            "first_hour": self.first_hour.isoformat() if self.first_hour else None,
            "last_hour": self.last_hour.isoformat() if self.last_hour else None,
            "hours": self.hours,
            "hours_without_price": self.hours_without_price,
            "energy": round(self.energy, 3),
            "energy_without_price": round(self.energy_without_price, 3),
            "cost": round(self.cost, 2),
            "previous_sum_before_cutoff": round(self.previous_sum_before_cutoff, 2),
            "adjustment": round(self.adjustment, 2),
            "neutralised_rows": self.neutralised_rows,
            "rows_after_cutoff": self.rows_after_cutoff,
            "period_breakdown": self.period_breakdown,
            "monthly_breakdown": self.monthly_breakdown,
        }


def _to_datetime(value: float | datetime) -> datetime:
    """Statistic rows contain timestamps (new HA) or datetimes (old HA)."""
    if isinstance(value, datetime):
        return dt_util.as_utc(value)
    return dt_util.utc_from_timestamp(value)


def floor_to_hour(value: datetime) -> datetime:
    """Return the start of the UTC hour (statistics are UTC hour aligned)."""
    return dt_util.as_utc(value).replace(minute=0, second=0, microsecond=0)


async def _async_get_metadata(hass: HomeAssistant, statistic_id: str) -> dict[str, Any]:
    """Return the stored metadata of a statistic."""
    metadata = await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass, statistic_ids={statistic_id})
    )
    if statistic_id not in metadata:
        raise BackfillError(f"No long-term statistics found for '{statistic_id}'")
    return dict(metadata[statistic_id][1])


async def _async_sums(
    hass: HomeAssistant,
    statistic_id: str,
    start: datetime,
    end: datetime,
    *,
    period: str = "hour",
    units: dict[str, str] | None = None,
) -> list[tuple[datetime, float]]:
    """Return (start, sum) tuples for start <= row.start < end."""
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        period,
        units,
        {"sum"},
    )
    rows: list[tuple[datetime, float]] = []
    for row in stats.get(statistic_id, []):
        if (value := row.get("sum")) is None:
            continue
        rows.append((_to_datetime(row["start"]), float(value)))
    return rows


async def async_find_first_hour(hass: HomeAssistant, statistic_id: str) -> datetime | None:
    """Return the first hour for which the statistic has data."""
    now = dt_util.utcnow()
    monthly = await _async_sums(hass, statistic_id, EPOCH, now, period="month")
    if not monthly:
        return None
    month_start = monthly[0][0]
    hourly = await _async_sums(
        hass, statistic_id, month_start - timedelta(days=1), month_start + timedelta(days=33)
    )
    return hourly[0][0] if hourly else month_start


def _price_for(
    local_dt: datetime, periods: Iterable[PricePeriod]
) -> tuple[PricePeriod | None, float | None, bool]:
    day = local_dt.date()
    for period in periods:
        if period.covers(day):
            price, is_off_peak = period.price_for_hour(local_dt)
            return period, price, is_off_peak
    return None, None, False


async def async_backfill(
    hass: HomeAssistant,
    *,
    source_statistic: str,
    cost_statistic: str,
    cutoff: datetime,
    periods: list[PricePeriod],
    dry_run: bool,
    start: datetime | None = None,
) -> BackfillResult:
    """Calculate and (unless dry_run) write the historic cost statistics."""
    cutoff = floor_to_hour(cutoff)
    if cutoff > dt_util.utcnow():
        raise BackfillError("End time must not be in the future")
    start_bound = floor_to_hour(start) if start is not None else None
    if start_bound is not None and start_bound >= cutoff:
        raise BackfillError("Start date must be before the cutoff")

    result = BackfillResult(
        dry_run=dry_run,
        source_statistic=source_statistic,
        cost_statistic=cost_statistic,
        start=start_bound,
        cutoff=cutoff,
        executed_at=dt_util.utcnow(),
    )

    await _async_get_metadata(hass, source_statistic)
    cost_meta = await _async_get_metadata(hass, cost_statistic)
    result.unit = cost_meta.get("unit_of_measurement")

    query_start = start_bound if start_bound is not None else EPOCH

    # --- 1. Baseline sums before start_bound (if recalculating a window) ----
    previous_sum: float | None = None
    initial_cost_sum = 0.0
    if start_bound is not None:
        pre_source = await _async_sums(
            hass, source_statistic, EPOCH, start_bound, units=SOURCE_UNITS
        )
        if pre_source:
            previous_sum = pre_source[-1][1]
        pre_cost = await _async_sums(hass, cost_statistic, EPOCH, start_bound)
        if pre_cost:
            initial_cost_sum = pre_cost[-1][1]

    # --- 2. Energy per hour in [query_start, cutoff) -------------------------
    source_rows = await _async_sums(
        hass, source_statistic, query_start, cutoff, units=SOURCE_UNITS
    )
    if not source_rows:
        raise BackfillError(
            f"'{source_statistic}' has no statistics in the selected period"
        )

    cumulative = initial_cost_sum
    # start -> cumulative cost after this hour
    new_sums: dict[datetime, float] = {}
    period_stats: dict[tuple[date, date | None, bool, float], dict[str, Any]] = {}
    monthly_costs: dict[str, float] = defaultdict(float)
    for row_start, value in source_rows:
        if row_start >= cutoff:
            break
        # The very first row in the database has no predecessor -> zero consumption.
        delta = 0.0 if previous_sum is None else value - previous_sum
        previous_sum = value

        local_dt = dt_util.as_local(row_start)
        matched_period, price, is_off_peak = _price_for(local_dt, periods)
        if price is None or matched_period is None:
            result.hours_without_price += 1
            result.energy_without_price += delta
        else:
            hour_cost = delta * price
            cumulative += hour_cost
            monthly_costs[local_dt.strftime("%Y-%m")] += hour_cost
            key = (matched_period.start, matched_period.end, is_off_peak, price)
            bucket = period_stats.get(key)
            if bucket is None:
                has_off_peak = matched_period.off_peak_price is not None
                tariff = ("NT" if is_off_peak else "HT") if has_off_peak else None
                bucket = {
                    "_sort": (matched_period.start, 1 if is_off_peak else 0),
                    "period": matched_period.label(),
                    "tariff": tariff,
                    "price": price,
                    "energy": 0.0,
                    "cost": 0.0,
                    "hours": 0,
                }
                period_stats[key] = bucket
            bucket["energy"] += delta
            bucket["cost"] += hour_cost
            bucket["hours"] += 1

        result.hours += 1
        result.energy += delta
        new_sums[row_start] = round(cumulative, ROUND_DIGITS)

    result.first_hour = source_rows[0][0]
    result.last_hour = max(new_sums) if new_sums else None
    result.cost = cumulative - initial_cost_sum
    result.period_breakdown = [
        {
            "period": b["period"],
            **({"tariff": b["tariff"]} if b["tariff"] is not None else {}),
            "price": b["price"],
            "energy": round(b["energy"], 3),
            "cost": round(b["cost"], 2),
            "hours": b["hours"],
        }
        for b in sorted(period_stats.values(), key=lambda item: item["_sort"])
    ]
    result.monthly_breakdown = {
        month: round(cost, 2) for month, cost in sorted(monthly_costs.items())
    }

    # --- 3. Existing cost rows in [query_start, cutoff) ----------------------
    existing_in_window = await _async_sums(hass, cost_statistic, query_start, cutoff)
    result.previous_sum_before_cutoff = (
        existing_in_window[-1][1] if existing_in_window else initial_cost_sum
    )

    # Rows that exist (e.g. from a former manual import) at hours where the
    # source has no data would cause spikes -> give them the running total.
    sorted_new = sorted(new_sums.items())
    for row_start, _ in existing_in_window:
        if row_start in new_sums:
            continue
        carried = initial_cost_sum
        for new_start, new_value in sorted_new:
            if new_start > row_start:
                break
            carried = new_value
        new_sums[row_start] = carried
        result.neutralised_rows += 1

    after_end = dt_util.utcnow() + timedelta(hours=1)
    after_hour = await _async_sums(hass, cost_statistic, cutoff, after_end, period="hour")
    after_short = (
        []
        if after_hour
        else await _async_sums(hass, cost_statistic, cutoff, after_end, period="5minute")
    )
    result.rows_after_cutoff = bool(after_hour or after_short)
    result.adjustment = round(cumulative - result.previous_sum_before_cutoff, ROUND_DIGITS)

    pending = await _load_pending_adjustment(hass, cost_statistic)
    unapplied_pending_adj = 0.0
    if pending is not None:
        pending_checks = pending.get("checks") or []
        pending_adj = float(pending.get("adjustment", 0.0))
        if pending_checks and not await _verify_post_cutoff_shifted(
            hass, cost_statistic, pending_checks, pending_adj
        ):
            unapplied_pending_adj = pending_adj
            result.rows_after_cutoff = True
            result.adjustment = round(result.adjustment + unapplied_pending_adj, ROUND_DIGITS)
        elif not dry_run:
            await _save_pending_adjustment(hass, cost_statistic, None)

    _LOGGER.debug("Backfill result for %s: %s", cost_statistic, result.as_dict())

    if dry_run:
        return result

    if result.hours_without_price > 0:
        raise BackfillError(
            f"{result.hours_without_price} hours before {cutoff.isoformat()} have no price "
            "period configured. Add price periods covering the full range before writing."
        )

    # --- 3. Write ------------------------------------------------------------
    instance = get_instance(hass)
    has_real_store = _get_pending_store(hass) is not None

    if unapplied_pending_adj != 0.0 and pending is not None:
        after_checks: list[dict[str, Any]] = list(pending.get("checks") or [])
    else:
        after_checks = []
        if after_hour:
            after_checks.append(
                {
                    "period": "hour",
                    "start": after_hour[0][0].isoformat(),
                    "old_sum": after_hour[0][1],
                }
            )
        if after_short:
            after_checks.append(
                {
                    "period": "5minute",
                    "start": after_short[0][0].isoformat(),
                    "old_sum": after_short[0][1],
                }
            )

    existing_map = dict(existing_in_window)
    rollback_statistics = [
        {
            "start": start,
            "sum": existing_map.get(start, initial_cost_sum),
            "state": existing_map.get(start, initial_cost_sum),
        }
        for start in sorted(new_sums)
    ]

    if result.rows_after_cutoff and result.adjustment != 0:
        await _save_pending_adjustment(
            hass,
            cost_statistic,
            {
                "cutoff": cutoff.isoformat(),
                "adjustment": result.adjustment,
                "unit": result.unit,
                "checks": after_checks,
            },
        )

    statistics = [
        {"start": start, "sum": value, "state": value}
        for start, value in sorted(new_sums.items())
    ]
    try:
        await _write_statistics(hass, cost_statistic, cost_meta, statistics)
        await _block_recorder(instance, hass)
    except Exception as err:
        if unapplied_pending_adj == 0.0:
            await _save_pending_adjustment(hass, cost_statistic, None)
        raise BackfillError(f"Failed to import statistics for '{cost_statistic}': {err}") from err

    if result.rows_after_cutoff and result.adjustment != 0:
        adjust_failed = False
        adjust_error: Exception | None = None
        try:
            instance.async_adjust_statistics(
                cost_statistic, cutoff, result.adjustment, result.unit
            )
            await _block_recorder(instance, hass)
        except Exception as err:  # pragma: no cover - defensive
            adjust_failed = True
            adjust_error = err

        if not adjust_failed and has_real_store and after_checks:
            if not await _verify_post_cutoff_shifted(
                hass, cost_statistic, after_checks, result.adjustment
            ):
                adjust_failed = True

        if adjust_failed:
            if unapplied_pending_adj == 0.0 and rollback_statistics:
                await _write_statistics(hass, cost_statistic, cost_meta, rollback_statistics)
                await _block_recorder(instance, hass)
                await _save_pending_adjustment(hass, cost_statistic, None)
            raise BackfillError(
                f"Post-cutoff adjustment for '{cost_statistic}' did not complete; "
                "pre-cutoff statistics were rolled back."
            ) from adjust_error

    await _save_pending_adjustment(hass, cost_statistic, None)

    _LOGGER.info(
        "Backfilled %s hours (%.2f %s) into %s, adjusted later rows by %.2f",
        len(statistics),
        result.cost,
        result.unit,
        cost_statistic,
        result.adjustment,
    )
    return result
