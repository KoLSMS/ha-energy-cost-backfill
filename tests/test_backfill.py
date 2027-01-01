"""Unit tests for backfill calculation, tariff changes, HT/NT, DST, and recorder writes."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from homeassistant.util import dt as dt_util

from custom_components.energy_cost_backfill.backfill import (
    ROUND_DIGITS,
    BackfillError,
    PricePeriod,
    async_backfill,
)
from custom_components.energy_cost_backfill.config_flow import _validate_period


class _FakeInstance:
    def __init__(self) -> None:
        self.async_adjust_statistics = MagicMock()

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    async def async_block_till_done(self) -> None:
        return None


def _fake_hass() -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(language="de"))


def test_price_period_ht_nt_and_overlap() -> None:
    """Verify PricePeriod coverage, same-day & overnight HT/NT windows, and overlaps."""
    overnight = PricePeriod(
        start=date(2026, 1, 1),
        end=date(2026, 1, 31),
        price=0.35,
        off_peak_price=0.22,
        off_peak_start="22:00",
        off_peak_end="06:00",
    )
    daytime = PricePeriod(
        start=date(2026, 2, 1),
        end=None,
        price=0.30,
        off_peak_price=0.20,
        off_peak_start="01:00",
        off_peak_end="05:00",
    )

    assert overnight.covers(date(2026, 1, 15))
    assert not overnight.covers(date(2026, 2, 1))
    assert daytime.covers(date(2026, 12, 31))
    assert not overnight.overlaps(daytime)

    # Overnight NT: 22..23 and 00..05 are off-peak; 06..21 are peak
    assert overnight.price_for_hour(datetime(2026, 1, 10, 22, 0)) == (0.22, True)
    assert overnight.price_for_hour(datetime(2026, 1, 10, 5, 0)) == (0.22, True)
    assert overnight.price_for_hour(datetime(2026, 1, 10, 6, 0)) == (0.35, False)
    assert overnight.price_for_hour(datetime(2026, 1, 10, 21, 0)) == (0.35, False)

    # Same-day NT: 01..04 are off-peak; 00 and 05 are peak
    assert daytime.price_for_hour(datetime(2026, 2, 10, 1, 0)) == (0.20, True)
    assert daytime.price_for_hour(datetime(2026, 2, 10, 5, 0)) == (0.30, False)

    # Non-zero minutes (e.g. 22:30) must be rejected transparently
    non_hourly = PricePeriod(
        start=date(2026, 1, 1),
        end=None,
        price=0.35,
        off_peak_price=0.22,
        off_peak_start="22:30",
        off_peak_end="06:00",
    )
    with pytest.raises(BackfillError, match="full hours"):
        non_hourly.is_off_peak(22)

    _, err = _validate_period(
        {
            "start": "2026-01-01",
            "price": 0.35,
            "off_peak": {
                "off_peak_price": 0.22,
                "off_peak_start": "22:30:00",
                "off_peak_end": "06:00:00",
            },
        },
        [],
    )
    assert err == "off_peak_full_hours_only"

    period_ok, err_ok = _validate_period(
        {
            "start": "2026-01-01",
            "price": 0.35,
            "off_peak": {
                "off_peak_price": 0.22,
                "off_peak_start": "22:00:00",
                "off_peak_end": "06:00:00",
            },
        },
        [],
    )
    assert err_ok is None
    assert period_ok is not None


def test_backfill_tariff_transition_and_rounding() -> None:
    """Verify multi-period tariff transition, HT/NT breakdown, and 6-digit rounding."""
    asyncio.run(_run_backfill_tariff_transition_and_rounding())


async def _run_backfill_tariff_transition_and_rounding() -> None:
    orig_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    try:
        # 2026-03-15 21:00 UTC = 22:00 CET (NT), 22:00 UTC = 23:00 CET (NT),
        # 23:00 UTC = 2026-03-16 00:00 CET (new period!)
        t0 = datetime(2026, 3, 15, 20, 0, tzinfo=UTC)
        source_rows = [
            {"start": t0.timestamp(), "sum": 100.0},  # baseline (delta 0)
            {"start": (t0 + timedelta(hours=1)).timestamp(), "sum": 101.123456},  # 15.03 22:00 CET (NT)
            {"start": (t0 + timedelta(hours=2)).timestamp(), "sum": 102.123456},  # 15.03 23:00 CET (NT)
            {"start": (t0 + timedelta(hours=3)).timestamp(), "sum": 104.123456},  # 16.03 00:00 CET (flat)
        ]
        cutoff = datetime(2026, 3, 16, 0, 0, tzinfo=UTC)

        periods = [
            PricePeriod(
                start=date(2026, 3, 1),
                end=date(2026, 3, 15),
                price=0.40,
                off_peak_price=0.20,
                off_peak_start="22:00",
                off_peak_end="06:00",
            ),
            PricePeriod(
                start=date(2026, 3, 16),
                end=None,
                price=0.31,
            ),
        ]

        fake_instance = _FakeInstance()

        def fake_stats(_hass, start, _end, stat_ids, _period, _units, _types):
            stat_id = next(iter(stat_ids))
            if stat_id == "sensor.grid_kwh":
                return {"sensor.grid_kwh": source_rows}
            if start >= cutoff:
                return {"sensor.grid_cost": [{"start": cutoff.timestamp(), "sum": 5.0}]}
            return {"sensor.grid_cost": [{"start": t0.timestamp(), "sum": 0.1}]}

        fake_meta = {
            "sensor.grid_kwh": (1, {"statistic_id": "sensor.grid_kwh", "unit_of_measurement": "kWh"}),
            "sensor.grid_cost": (2, {"statistic_id": "sensor.grid_cost", "unit_of_measurement": "EUR"}),
        }

        import_mock = MagicMock()
        external_mock = MagicMock()

        with (
            patch("custom_components.energy_cost_backfill.backfill.get_instance", return_value=fake_instance),
            patch("custom_components.energy_cost_backfill.backfill.get_metadata", return_value=fake_meta),
            patch("custom_components.energy_cost_backfill.backfill.statistics_during_period", side_effect=fake_stats),
            patch("custom_components.energy_cost_backfill.backfill.async_import_statistics", import_mock),
            patch("custom_components.energy_cost_backfill.backfill.async_add_external_statistics", external_mock),
        ):
            dry = await async_backfill(
                _fake_hass(),
                source_statistic="sensor.grid_kwh",
                cost_statistic="sensor.grid_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=True,
            )

            expected_cost = round(1.123456 * 0.20 + 1.0 * 0.20 + 2.0 * 0.31, ROUND_DIGITS)
            assert dry.dry_run is True
            assert dry.hours == 4
            assert dry.hours_without_price == 0
            assert round(dry.cost, ROUND_DIGITS) == expected_cost
            assert dry.rows_after_cutoff is True
            assert dry.adjustment == round(expected_cost - 0.1, ROUND_DIGITS)
            assert dry.monthly_breakdown == {"2026-03": round(expected_cost, 2)}
            assert len(dry.period_breakdown) == 3
            assert [b.get("tariff") for b in dry.period_breakdown] == ["HT", "NT", None]
            import_mock.assert_not_called()
            fake_instance.async_adjust_statistics.assert_not_called()

            written = await async_backfill(
                _fake_hass(),
                source_statistic="sensor.grid_kwh",
                cost_statistic="sensor.grid_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )

            assert written.dry_run is False
            fake_instance.async_adjust_statistics.assert_called_once_with(
                "sensor.grid_cost", cutoff, written.adjustment, "EUR"
            )
            import_mock.assert_called_once()
            external_mock.assert_not_called()
            written_rows = import_mock.call_args[0][2]
            assert written_rows[-1]["sum"] == expected_cost
    finally:
        dt_util.set_default_time_zone(orig_tz)


def test_backfill_dst_transitions_and_idempotency() -> None:
    """Verify 23h spring-forward and 25h fall-back DST days and idempotent re-run."""
    asyncio.run(_run_backfill_dst_transitions_and_idempotency())


async def _run_backfill_dst_transitions_and_idempotency() -> None:
    orig_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    try:
        # 2026-03-29 in Europe/Berlin: clocks jump 02:00 CET -> 03:00 CEST (23h day)
        # 00:00 UTC = 01:00 CET, 01:00 UTC = 03:00 CEST
        dst_spring = datetime(2026, 3, 29, 0, 0, tzinfo=UTC)
        # 2026-10-25 in Europe/Berlin: clocks fall back 03:00 CEST -> 02:00 CET (25h day)
        # 00:00 UTC = 02:00 CEST, 01:00 UTC = 02:00 CET
        dst_fall = datetime(2026, 10, 25, 0, 0, tzinfo=UTC)

        source_rows = [
            {"start": (dst_spring - timedelta(hours=1)).timestamp(), "sum": 10.0},  # 00:00 CET (NT)
            {"start": dst_spring.timestamp(), "sum": 11.0},                         # 01:00 CET (NT)
            {"start": (dst_spring + timedelta(hours=1)).timestamp(), "sum": 12.0},  # 03:00 CEST (NT)
            {"start": (dst_fall - timedelta(hours=1)).timestamp(), "sum": 13.0},    # 01:00 CEST (NT)
            {"start": dst_fall.timestamp(), "sum": 14.0},                           # 02:00 CEST (NT)
            {"start": (dst_fall + timedelta(hours=1)).timestamp(), "sum": 15.0},    # 02:00 CET (NT)
            {"start": (dst_fall + timedelta(hours=5)).timestamp(), "sum": 16.0},    # 06:00 CET (HT)
        ]
        cutoff = dst_fall + timedelta(hours=6)

        periods = [
            PricePeriod(
                start=date(2026, 1, 1),
                end=None,
                price=0.40,
                off_peak_price=0.20,
                off_peak_start="00:00",
                off_peak_end="06:00",
            )
        ]

        # 5 NT kWh (0.20) + 1 HT kWh (0.40) = 1.40
        expected_total = 1.4
        fake_instance = _FakeInstance()

        def fake_stats(_hass, start, _end, stat_ids, _period, _units, _types):
            stat_id = next(iter(stat_ids))
            if stat_id == "sensor.grid_kwh":
                return {"sensor.grid_kwh": source_rows}
            if start >= cutoff:
                return {"energy:grid_cost": [{"start": cutoff.timestamp(), "sum": 10.0}]}
            # Existing cost already equals expected_total -> idempotent run
            return {"energy:grid_cost": [{"start": dst_fall.timestamp(), "sum": expected_total}]}

        fake_meta = {
            "sensor.grid_kwh": (1, {"statistic_id": "sensor.grid_kwh", "unit_of_measurement": "kWh"}),
            "energy:grid_cost": (2, {"statistic_id": "energy:grid_cost", "unit_of_measurement": "EUR"}),
        }

        external_mock = MagicMock()

        with (
            patch("custom_components.energy_cost_backfill.backfill.get_instance", return_value=fake_instance),
            patch("custom_components.energy_cost_backfill.backfill.get_metadata", return_value=fake_meta),
            patch("custom_components.energy_cost_backfill.backfill.statistics_during_period", side_effect=fake_stats),
            patch("custom_components.energy_cost_backfill.backfill.async_add_external_statistics", external_mock),
        ):
            res = await async_backfill(
                _fake_hass(),
                source_statistic="sensor.grid_kwh",
                cost_statistic="energy:grid_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )

        assert res.hours == 7
        assert round(res.cost, ROUND_DIGITS) == expected_total
        assert res.adjustment == 0.0
        fake_instance.async_adjust_statistics.assert_not_called()
        external_mock.assert_called_once()
    finally:
        dt_util.set_default_time_zone(orig_tz)


def test_backfill_validation_errors() -> None:
    """Verify future cutoff and missing price coverage raise BackfillError."""
    asyncio.run(_run_backfill_validation_errors())


async def _run_backfill_validation_errors() -> None:
    future = dt_util.utcnow() + timedelta(days=2)
    with pytest.raises(BackfillError, match="future"):
        await async_backfill(
            _fake_hass(),
            source_statistic="sensor.grid_kwh",
            cost_statistic="sensor.grid_cost",
            cutoff=future,
            periods=[],
            dry_run=True,
        )

    t0 = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    cutoff = datetime(2026, 3, 10, 14, 0, tzinfo=UTC)
    fake_instance = _FakeInstance()
    fake_meta = {
        "sensor.grid_kwh": (1, {"statistic_id": "sensor.grid_kwh", "unit_of_measurement": "kWh"}),
        "sensor.grid_cost": (2, {"statistic_id": "sensor.grid_cost", "unit_of_measurement": "EUR"}),
    }

    with (
        patch("custom_components.energy_cost_backfill.backfill.get_instance", return_value=fake_instance),
        patch("custom_components.energy_cost_backfill.backfill.get_metadata", return_value=fake_meta),
        patch(
            "custom_components.energy_cost_backfill.backfill.statistics_during_period",
            return_value={"sensor.grid_kwh": [{"start": t0.timestamp(), "sum": 1.0}]},
        ),
    ):
        with pytest.raises(BackfillError, match="no price period"):
            await async_backfill(
                _fake_hass(),
                source_statistic="sensor.grid_kwh",
                cost_statistic="sensor.grid_cost",
                cutoff=cutoff,
                periods=[],
                dry_run=False,
            )
