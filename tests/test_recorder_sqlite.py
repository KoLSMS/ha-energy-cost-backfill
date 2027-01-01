"""Integration tests against a real SQLite Home Assistant Recorder database."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
import sqlite3
import tempfile
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from homeassistant import loader
from homeassistant.components.recorder import (
    CONFIG_SCHEMA as RECORDER_CONFIG_SCHEMA,
    async_setup as recorder_async_setup,
    get_instance,
)
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    async_import_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import async_initialize_recorder
from homeassistant.util import dt as dt_util

from custom_components.energy_cost_backfill.backfill import (
    ROUND_DIGITS,
    BackfillError,
    PricePeriod,
    async_backfill,
)


async def _create_hass_with_sqlite_recorder(tmp_dir: Path) -> tuple[HomeAssistant, Path]:
    """Initialize a real HomeAssistant instance backed by a temporary SQLite recorder."""
    db_path = tmp_dir / "home-assistant_v2.db"
    hass = HomeAssistant(str(tmp_dir))
    hass.config.language = "de"
    loader.async_setup(hass)
    hass.data.setdefault("preload_platforms", set())
    async_initialize_recorder(hass)
    ok = await recorder_async_setup(
        hass,
        RECORDER_CONFIG_SCHEMA(
            {
                "recorder": {
                    "db_url": f"sqlite:///{db_path}",
                    "commit_interval": 0,
                }
            }
        ),
    )
    assert ok is True
    await hass.async_start()
    instance = get_instance(hass)
    await asyncio.wait_for(instance.async_block_till_done(), timeout=15)
    return hass, db_path


def _read_sqlite_stats(db_path: Path, statistic_id: str) -> list[tuple[float, float | None, float | None]]:
    """Read (start_ts, state, sum) rows directly from SQLite statistics table."""
    with sqlite3.connect(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT s.start_ts, s.state, s.sum
            FROM statistics s
            JOIN statistics_meta m ON s.metadata_id = m.id
            WHERE m.statistic_id = ?
            ORDER BY s.start_ts ASC
            """,
            (statistic_id,),
        )
        return cur.fetchall()


def _read_sqlite_meta(db_path: Path, statistic_id: str) -> tuple[str | None, int | None, str | None]:
    """Read (unit_class, mean_type, unit_of_measurement) directly from statistics_meta."""
    with sqlite3.connect(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT unit_class, mean_type, unit_of_measurement
            FROM statistics_meta
            WHERE statistic_id = ?
            """,
            (statistic_id,),
        )
        row = cur.fetchone()
        assert row is not None, f"Missing statistics_meta row for {statistic_id}"
        return row


def test_sqlite_recorder_cost_and_compensation_lifecycle() -> None:
    """Test dry-run, cost write (4 kWh -> 1.20 EUR), compensation (0.32 EUR), shifting, and idempotency."""
    asyncio.run(_run_sqlite_recorder_cost_and_compensation_lifecycle())


async def _run_sqlite_recorder_cost_and_compensation_lifecycle() -> None:
    orig_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    with tempfile.TemporaryDirectory() as tmp:
        hass, db_path = await _create_hass_with_sqlite_recorder(Path(tmp))
        try:
            instance = get_instance(hass)
            t0 = datetime(2026, 3, 10, 10, 0, tzinfo=UTC)
            cutoff = datetime(2026, 3, 10, 13, 0, tzinfo=UTC)

            source_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Import",
                "source": "recorder",
                "statistic_id": "sensor.grid_import",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            }
            cost_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Import Cost",
                "source": "recorder",
                "statistic_id": "sensor.grid_import_cost",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }
            comp_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Export Compensation",
                "source": "energy",
                "statistic_id": "energy:grid_export_comp",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }
            export_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Export",
                "source": "recorder",
                "statistic_id": "sensor.grid_export",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            }

            # 3 hours before cutoff -> 0 + 1 + 3 = 4 kWh delta (4 * 0.30 = 1.20 EUR)
            async_import_statistics(
                hass,
                source_meta,
                [
                    {"start": t0, "state": 100.0, "sum": 100.0},
                    {"start": t0 + timedelta(hours=1), "state": 101.0, "sum": 101.0},
                    {"start": t0 + timedelta(hours=2), "state": 104.0, "sum": 104.0},
                    {"start": cutoff, "state": 105.0, "sum": 105.0},
                ],
            )
            # Cost statistic only has rows starting at cutoff (typical newly-configured price)
            async_import_statistics(
                hass,
                cost_meta,
                [
                    {"start": cutoff, "state": 0.30, "sum": 0.30},
                    {"start": cutoff + timedelta(hours=1), "state": 0.60, "sum": 0.60},
                ],
            )
            # Export: 4 kWh * 0.08 = 0.32 EUR into external statistic energy:grid_export_comp
            async_import_statistics(
                hass,
                export_meta,
                [
                    {"start": t0, "state": 10.0, "sum": 10.0},
                    {"start": t0 + timedelta(hours=1), "state": 12.0, "sum": 12.0},
                    {"start": t0 + timedelta(hours=2), "state": 14.0, "sum": 14.0},
                ],
            )
            async_add_external_statistics(
                hass,
                comp_meta,
                [{"start": cutoff, "state": 0.08, "sum": 0.08}],
            )
            await instance.async_block_till_done()

            # 1. Dry-run must NOT modify SQLite statistics
            periods = [PricePeriod(start=date(2026, 3, 1), end=None, price=0.30)]
            dry = await async_backfill(
                hass,
                source_statistic="sensor.grid_import",
                cost_statistic="sensor.grid_import_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=True,
            )
            assert round(dry.cost, ROUND_DIGITS) == 1.2
            assert dry.rows_after_cutoff is True
            assert len(_read_sqlite_stats(db_path, "sensor.grid_import_cost")) == 2

            # 2. Actual write -> 3 backfilled rows + 2 shifted rows = 5 rows total
            written = await async_backfill(
                hass,
                source_statistic="sensor.grid_import",
                cost_statistic="sensor.grid_import_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert round(written.cost, ROUND_DIGITS) == 1.2
            assert written.adjustment == 1.2

            db_rows = _read_sqlite_stats(db_path, "sensor.grid_import_cost")
            assert len(db_rows) == 5
            assert [round(r[2], 6) for r in db_rows] == [0.0, 0.3, 1.2, 1.5, 1.8]
            unit_class, mean_type, unit = _read_sqlite_meta(db_path, "sensor.grid_import_cost")
            assert unit == "EUR"
            assert mean_type == StatisticMeanType.NONE.value
            assert unit_class is None

            # 3. Repeated identical run -> idempotent (adjustment == 0, sums unchanged)
            repeat = await async_backfill(
                hass,
                source_statistic="sensor.grid_import",
                cost_statistic="sensor.grid_import_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert repeat.adjustment == 0.0
            db_rows_after = _read_sqlite_stats(db_path, "sensor.grid_import_cost")
            assert [round(r[2], 6) for r in db_rows_after] == [0.0, 0.3, 1.2, 1.5, 1.8]

            # 4. External compensation statistic (4 kWh * 0.08 = 0.32 EUR)
            comp_res = await async_backfill(
                hass,
                source_statistic="sensor.grid_export",
                cost_statistic="energy:grid_export_comp",
                cutoff=cutoff,
                periods=[PricePeriod(start=date(2026, 3, 1), end=None, price=0.08)],
                dry_run=False,
            )
            assert round(comp_res.cost, ROUND_DIGITS) == 0.32
            comp_rows = _read_sqlite_stats(db_path, "energy:grid_export_comp")
            assert [round(r[2], 6) for r in comp_rows] == [0.0, 0.16, 0.32, 0.40]
            _, ext_mean_type, ext_unit = _read_sqlite_meta(db_path, "energy:grid_export_comp")
            assert ext_unit == "EUR"
            assert ext_mean_type == StatisticMeanType.NONE.value
        finally:
            await hass.async_stop()
            dt_util.set_default_time_zone(orig_tz)


def test_sqlite_recorder_existing_costs_heat_dst_and_errors() -> None:
    """Test existing cost overwrite, MWh district heating normalization, DST, and error handling."""
    asyncio.run(_run_sqlite_recorder_existing_costs_heat_dst_and_errors())


async def _run_sqlite_recorder_existing_costs_heat_dst_and_errors() -> None:
    orig_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    with tempfile.TemporaryDirectory() as tmp:
        hass, db_path = await _create_hass_with_sqlite_recorder(Path(tmp))
        try:
            instance = get_instance(hass)
            # Across DST spring-forward on 2026-03-29 (00:00 UTC = 01:00 CET, 01:00 UTC = 03:00 CEST)
            t0 = datetime(2026, 3, 28, 23, 0, tzinfo=UTC)  # 2026-03-29 00:00 CET (NT)
            t1 = datetime(2026, 3, 29, 0, 0, tzinfo=UTC)   # 2026-03-29 01:00 CET (NT)
            t2 = datetime(2026, 3, 29, 1, 0, tzinfo=UTC)   # 2026-03-29 03:00 CEST (NT)
            t3 = datetime(2026, 3, 29, 5, 0, tzinfo=UTC)   # 2026-03-29 07:00 CEST (HT)
            cutoff = datetime(2026, 3, 29, 6, 0, tzinfo=UTC)

            heat_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "District Heating",
                "source": "recorder",
                "statistic_id": "sensor.heat_mwh",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.MEGA_WATT_HOUR,
            }
            heat_cost_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "District Heating Cost",
                "source": "recorder",
                "statistic_id": "sensor.heat_cost",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }

            # 0.001 MWh = 1 kWh per step -> 3 kWh total (2 kWh NT @ 0.10 + 1 kWh HT @ 0.15 = 0.35 EUR)
            async_import_statistics(
                hass,
                heat_meta,
                [
                    {"start": t0, "state": 1.000, "sum": 1.000},
                    {"start": t1, "state": 1.001, "sum": 1.001},
                    {"start": t2, "state": 1.002, "sum": 1.002},
                    {"start": t3, "state": 1.003, "sum": 1.003},
                ],
            )
            # Pre-existing wrong cost rows (old wrong sum before cutoff = 1.00, after cutoff = 2.00)
            async_import_statistics(
                hass,
                heat_cost_meta,
                [
                    {"start": t0, "state": 0.0, "sum": 0.0},
                    {"start": t1, "state": 0.5, "sum": 0.5},
                    {"start": t2, "state": 1.0, "sum": 1.0},
                    {"start": cutoff, "state": 2.0, "sum": 2.0},
                ],
            )
            await instance.async_block_till_done()

            periods = [
                PricePeriod(
                    start=date(2026, 3, 1),
                    end=None,
                    price=0.15,
                    off_peak_price=0.10,
                    off_peak_start="00:00",
                    off_peak_end="06:00",
                )
            ]

            # Uncovered period error must leave DB untouched
            with pytest.raises(BackfillError, match="no price period"):
                await async_backfill(
                    hass,
                    source_statistic="sensor.heat_mwh",
                    cost_statistic="sensor.heat_cost",
                    cutoff=cutoff,
                    periods=[],
                    dry_run=False,
                )
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.heat_cost")] == [
                0.0,
                0.5,
                1.0,
                2.0,
            ]

            res = await async_backfill(
                hass,
                source_statistic="sensor.heat_mwh",
                cost_statistic="sensor.heat_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert round(res.cost, ROUND_DIGITS) == 0.35
            # old_sum_before_cutoff was 1.0, new_total is 0.35 -> adjustment = -0.65
            assert res.adjustment == -0.65

            rows = _read_sqlite_stats(db_path, "sensor.heat_cost")
            assert [round(r[2], 6) for r in rows] == [0.0, 0.1, 0.2, 0.35, 1.35]

            # Also verify HA's get_metadata and statistics_during_period see consistent data
            meta = await instance.async_add_executor_job(
                partial(get_metadata, hass, statistic_ids={"sensor.heat_cost"})
            )
            assert "sensor.heat_cost" in meta
            ha_stats = await instance.async_add_executor_job(
                statistics_during_period,
                hass,
                t0,
                cutoff + timedelta(hours=1),
                {"sensor.heat_cost"},
                "hour",
                None,
                {"sum"},
            )
            assert [round(r["sum"], 6) for r in ha_stats["sensor.heat_cost"]] == [
                0.0,
                0.1,
                0.2,
                0.35,
                1.35,
            ]
        finally:
            await hass.async_stop()
            dt_util.set_default_time_zone(orig_tz)


def _read_sqlite_short_term_stats(
    db_path: Path, statistic_id: str
) -> list[tuple[float, float | None, float | None]]:
    """Read (start_ts, state, sum) rows directly from SQLite statistics_short_term."""
    with sqlite3.connect(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT s.start_ts, s.state, s.sum
            FROM statistics_short_term s
            JOIN statistics_meta m ON s.metadata_id = m.id
            WHERE m.statistic_id = ?
            ORDER BY s.start_ts ASC
            """,
            (statistic_id,),
        )
        return cur.fetchall()


def test_sqlite_recorder_short_term_stats_and_partial_write_protection() -> None:
    """Test 5-minute stats after cutoff (no hourly stats yet) and error-injection atomicity."""
    asyncio.run(_run_sqlite_recorder_short_term_stats_and_partial_write_protection())


async def _run_sqlite_recorder_short_term_stats_and_partial_write_protection() -> None:
    orig_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    with tempfile.TemporaryDirectory() as tmp:
        hass, db_path = await _create_hass_with_sqlite_recorder(Path(tmp))
        try:
            instance = get_instance(hass)
            t0 = datetime(2026, 3, 10, 10, 0, tzinfo=UTC)
            cutoff = datetime(2026, 3, 10, 13, 0, tzinfo=UTC)

            source_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Import",
                "source": "recorder",
                "statistic_id": "sensor.st_grid_import",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            }
            cost_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Import Cost",
                "source": "recorder",
                "statistic_id": "sensor.st_grid_cost",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }

            # 4 kWh before cutoff -> +1.20 EUR @ 0.30 EUR/kWh
            async_import_statistics(
                hass,
                source_meta,
                [
                    {"start": t0, "state": 10.0, "sum": 10.0},
                    {"start": t0 + timedelta(hours=1), "state": 12.0, "sum": 12.0},
                    {"start": t0 + timedelta(hours=2), "state": 14.0, "sum": 14.0},
                ],
            )
            # Last hourly cost row before cutoff is 0.0 EUR; NO hourly rows >= cutoff yet!
            async_import_statistics(
                hass,
                cost_meta,
                [{"start": t0 + timedelta(hours=2), "state": 0.0, "sum": 0.0}],
            )
            await instance.async_block_till_done()

            # Insert 5-minute short-term statistics >= cutoff (0.10 and 0.20 EUR)
            with sqlite3.connect(db_path) as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id FROM statistics_meta WHERE statistic_id = ?",
                    ("sensor.st_grid_cost",),
                )
                meta_id = cur.fetchone()[0]
                for offset_min, val in ((0, 0.10), (5, 0.20)):
                    ts = (cutoff + timedelta(minutes=offset_min)).timestamp()
                    cur.execute(
                        """
                        INSERT INTO statistics_short_term (metadata_id, created_ts, start_ts, state, sum)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (meta_id, ts, ts, val, val),
                    )
                conn.commit()

            periods = [PricePeriod(start=date(2026, 3, 1), end=None, price=0.30)]

            # 1. Error injection during import must NOT shift short-term statistics
            with (
                patch(
                    "custom_components.energy_cost_backfill.backfill.async_import_statistics",
                    side_effect=RuntimeError("simulated import failure"),
                ),
                pytest.raises(BackfillError, match="simulated import failure"),
            ):
                await async_backfill(
                    hass,
                    source_statistic="sensor.st_grid_import",
                    cost_statistic="sensor.st_grid_cost",
                    cutoff=cutoff,
                    periods=periods,
                    dry_run=False,
                )
            await instance.async_block_till_done()
            assert [round(r[2], 6) for r in _read_sqlite_short_term_stats(db_path, "sensor.st_grid_cost")] == [
                0.10,
                0.20,
            ]
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.st_grid_cost")] == [0.0]

            # 2. Normal write must detect short-term stats and shift 0.10, 0.20 -> 1.30, 1.40
            res = await async_backfill(
                hass,
                source_statistic="sensor.st_grid_import",
                cost_statistic="sensor.st_grid_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert res.rows_after_cutoff is True
            assert res.adjustment == 1.2
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.st_grid_cost")] == [
                0.0,
                0.6,
                1.2,
            ]
            assert [round(r[2], 6) for r in _read_sqlite_short_term_stats(db_path, "sensor.st_grid_cost")] == [
                1.30,
                1.40,
            ]

            # 3. Repeated identical run must be idempotent (adjustment == 0.0, no double shift)
            repeat = await async_backfill(
                hass,
                source_statistic="sensor.st_grid_import",
                cost_statistic="sensor.st_grid_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert repeat.adjustment == 0.0
            assert [round(r[2], 6) for r in _read_sqlite_short_term_stats(db_path, "sensor.st_grid_cost")] == [
                1.30,
                1.40,
            ]
        finally:
            await hass.async_stop()
            dt_util.set_default_time_zone(orig_tz)


def test_sqlite_recorder_adjust_failure_rollback_and_restart_recovery() -> None:
    """Verify rollback on missed/failed offset and idempotent recovery after restart between import and offset."""
    asyncio.run(_run_sqlite_recorder_adjust_failure_rollback_and_restart_recovery())


async def _run_sqlite_recorder_adjust_failure_rollback_and_restart_recovery() -> None:
    orig_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        t0 = datetime(2026, 3, 10, 10, 0, tzinfo=UTC)
        cutoff = datetime(2026, 3, 10, 13, 0, tzinfo=UTC)
        periods = [PricePeriod(start=date(2026, 3, 1), end=None, price=0.30)]

        # --- Phase 1: Missed async_adjust_statistics (no-op) must roll back and raise ---
        hass1, db_path = await _create_hass_with_sqlite_recorder(tmp_dir)
        try:
            instance1 = get_instance(hass1)
            source_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Import",
                "source": "recorder",
                "statistic_id": "sensor.rec_grid_import",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            }
            cost_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Import Cost",
                "source": "recorder",
                "statistic_id": "sensor.rec_grid_cost",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }

            async_import_statistics(
                hass1,
                source_meta,
                [
                    {"start": t0, "state": 10.0, "sum": 10.0},
                    {"start": t0 + timedelta(hours=1), "state": 12.0, "sum": 12.0},
                    {"start": t0 + timedelta(hours=2), "state": 14.0, "sum": 14.0},
                ],
            )
            async_import_statistics(
                hass1,
                cost_meta,
                [{"start": cutoff, "state": 0.0, "sum": 0.0}],
            )
            await instance1.async_block_till_done()

            # Simulate async_adjust_statistics silently doing nothing
            with (
                patch.object(instance1, "async_adjust_statistics", lambda *_args, **_kwargs: None),
                pytest.raises(BackfillError, match="rolled back"),
            ):
                await async_backfill(
                    hass1,
                    source_statistic="sensor.rec_grid_import",
                    cost_statistic="sensor.rec_grid_cost",
                    cutoff=cutoff,
                    periods=periods,
                    dry_run=False,
                )

            # Pre-cutoff rows were originally missing -> rollback must delete them, leaving only cutoff row
            rows_after_rollback = _read_sqlite_stats(db_path, "sensor.rec_grid_cost")
            assert [(r[0], round(r[1], 6), round(r[2], 6)) for r in rows_after_rollback] == [
                (cutoff.timestamp(), 0.0, 0.0)
            ]

            # Recovery run succeeds cleanly (1.20 EUR pre-cutoff + 1.20 EUR post-cutoff)
            recovered = await async_backfill(
                hass1,
                source_statistic="sensor.rec_grid_import",
                cost_statistic="sensor.rec_grid_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert recovered.adjustment == 1.2
            rows_ok = _read_sqlite_stats(db_path, "sensor.rec_grid_cost")
            assert [(round(r[1], 6), round(r[2], 6)) for r in rows_ok] == [
                (0.0, 0.0),
                (0.6, 0.6),
                (1.2, 1.2),
                (0.0, 1.2),
            ]
        finally:
            await hass1.async_stop()

        # --- Phase 2: Simulated restart between Import commit and Offset execution ---
        hass2, db_path = await _create_hass_with_sqlite_recorder(tmp_dir)
        try:
            instance2 = get_instance(hass2)
            # Add a new 4-kWh window on a fresh cost statistic where import commits 1.20 EUR,
            # but we simulate an abrupt restart before async_adjust_statistics runs.
            source_meta2 = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Import 2",
                "source": "recorder",
                "statistic_id": "sensor.rec2_import",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            }
            cost_meta2 = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Import Cost 2",
                "source": "recorder",
                "statistic_id": "sensor.rec2_cost",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }
            async_import_statistics(
                hass2,
                source_meta2,
                [
                    {"start": t0, "state": 10.0, "sum": 10.0},
                    {"start": t0 + timedelta(hours=1), "state": 12.0, "sum": 12.0},
                    {"start": t0 + timedelta(hours=2), "state": 14.0, "sum": 14.0},
                ],
            )
            async_import_statistics(
                hass2,
                cost_meta2,
                [{"start": cutoff, "state": 0.0, "sum": 0.0}],
            )
            await instance2.async_block_till_done()

            # Simulate crash right after import: import commits [0.0, 0.6, 1.2], pending marker stays on disk,
            # and post-cutoff row remains 0.0 (offset did not run).
            from custom_components.energy_cost_backfill.backfill import _save_pending_adjustment

            async_import_statistics(
                hass2,
                cost_meta2,
                [
                    {"start": t0, "state": 0.0, "sum": 0.0},
                    {"start": t0 + timedelta(hours=1), "state": 0.6, "sum": 0.6},
                    {"start": t0 + timedelta(hours=2), "state": 1.2, "sum": 1.2},
                ],
            )
            await instance2.async_block_till_done()
            await _save_pending_adjustment(
                hass2,
                "sensor.rec2_cost",
                {
                    "cutoff": cutoff.isoformat(),
                    "expected_last_hour": (t0 + timedelta(hours=2)).isoformat(),
                    "expected_pre_cutoff_sum": 1.2,
                    "adjustment": 1.2,
                    "unit": "EUR",
                    "checks": [{"period": "hour", "start": cutoff.isoformat(), "old_sum": 0.0}],
                },
            )
        finally:
            await hass2.async_stop()

        # Brand-new HA instance after restart: must detect unapplied +1.20 EUR and recover idempotently
        hass3, db_path = await _create_hass_with_sqlite_recorder(tmp_dir)
        try:
            dry_after_restart = await async_backfill(
                hass3,
                source_statistic="sensor.rec2_import",
                cost_statistic="sensor.rec2_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=True,
            )
            assert dry_after_restart.adjustment == 1.2

            fixed_after_restart = await async_backfill(
                hass3,
                source_statistic="sensor.rec2_import",
                cost_statistic="sensor.rec2_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert fixed_after_restart.adjustment == 1.2
            rows_after_restart = _read_sqlite_stats(db_path, "sensor.rec2_cost")
            assert [round(r[2], 6) for r in rows_after_restart] == [0.0, 0.6, 1.2, 1.2]

            # Third run must be idempotent (no double-counting)
            repeat_after_restart = await async_backfill(
                hass3,
                source_statistic="sensor.rec2_import",
                cost_statistic="sensor.rec2_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert repeat_after_restart.adjustment == 0.0
            rows_final = _read_sqlite_stats(db_path, "sensor.rec2_cost")
            assert [round(r[2], 6) for r in rows_final] == [0.0, 0.6, 1.2, 1.2]
        finally:
            await hass3.async_stop()

        # --- Phase 3: Crash AFTER saving pending marker, BEFORE import (must NOT double-count 2.40) ---
        hass4, db_path = await _create_hass_with_sqlite_recorder(tmp_dir)
        try:
            instance4 = get_instance(hass4)
            source_meta4 = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Import 4",
                "source": "recorder",
                "statistic_id": "sensor.rec4_import",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            }
            cost_meta4 = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Import Cost 4",
                "source": "recorder",
                "statistic_id": "sensor.rec4_cost",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }
            async_import_statistics(
                hass4,
                source_meta4,
                [
                    {"start": t0, "state": 10.0, "sum": 10.0},
                    {"start": t0 + timedelta(hours=1), "state": 12.0, "sum": 12.0},
                    {"start": t0 + timedelta(hours=2), "state": 14.0, "sum": 14.0},
                ],
            )
            async_import_statistics(
                hass4,
                cost_meta4,
                [{"start": cutoff, "state": 0.0, "sum": 0.0}],
            )
            await instance4.async_block_till_done()

            # Marker saved, but import did NOT commit
            await _save_pending_adjustment(
                hass4,
                "sensor.rec4_cost",
                {
                    "cutoff": cutoff.isoformat(),
                    "expected_last_hour": (t0 + timedelta(hours=2)).isoformat(),
                    "expected_pre_cutoff_sum": 1.2,
                    "adjustment": 1.2,
                    "unit": "EUR",
                    "checks": [{"period": "hour", "start": cutoff.isoformat(), "old_sum": 0.0}],
                },
            )
        finally:
            await hass4.async_stop()

        hass5, db_path = await _create_hass_with_sqlite_recorder(tmp_dir)
        try:
            dry_pre_import_crash = await async_backfill(
                hass5,
                source_statistic="sensor.rec4_import",
                cost_statistic="sensor.rec4_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=True,
            )
            assert dry_pre_import_crash.adjustment == 1.2

            res_pre_import_crash = await async_backfill(
                hass5,
                source_statistic="sensor.rec4_import",
                cost_statistic="sensor.rec4_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert res_pre_import_crash.adjustment == 1.2
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.rec4_cost")] == [
                0.0,
                0.6,
                1.2,
                1.2,
            ]

            # --- Phase 4: Crash AFTER successful offset BEFORE journal deletion ---
            await _save_pending_adjustment(
                hass5,
                "sensor.rec4_cost",
                {
                    "cutoff": cutoff.isoformat(),
                    "expected_last_hour": (t0 + timedelta(hours=2)).isoformat(),
                    "expected_pre_cutoff_sum": 1.2,
                    "adjustment": 1.2,
                    "unit": "EUR",
                    "checks": [{"period": "hour", "start": cutoff.isoformat(), "old_sum": 0.0}],
                },
            )
            res_post_offset_crash = await async_backfill(
                hass5,
                source_statistic="sensor.rec4_import",
                cost_statistic="sensor.rec4_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert res_post_offset_crash.adjustment == 0.0
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.rec4_cost")] == [
                0.0,
                0.6,
                1.2,
                1.2,
            ]

            # --- Phase 5: Silently swallowed import (no-op) must raise and NOT shift post-cutoff ---
            with (
                patch(
                    "custom_components.energy_cost_backfill.backfill.async_import_statistics",
                    lambda *_args, **_kwargs: None,
                ),
                pytest.raises(BackfillError, match="not persisted"),
            ):
                await async_backfill(
                    hass5,
                    source_statistic="sensor.rec4_import",
                    cost_statistic="sensor.rec4_cost",
                    cutoff=cutoff,
                    periods=[PricePeriod(start=date(2026, 3, 1), end=None, price=0.50)],
                    dry_run=False,
                )
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.rec4_cost")] == [
                0.0,
                0.6,
                1.2,
                1.2,
            ]
        finally:
            await hass5.async_stop()
            dt_util.set_default_time_zone(orig_tz)


def test_sqlite_recorder_repeated_crash_null_rollback_and_both_tables() -> None:
    """Test repeated crash with changed tariff, changed cutoff initial_cost_sum, NULL rollback, and both tables."""
    asyncio.run(_run_sqlite_recorder_repeated_crash_null_rollback_and_both_tables())


async def _run_sqlite_recorder_repeated_crash_null_rollback_and_both_tables() -> None:
    orig_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        t0 = datetime(2026, 3, 10, 10, 0, tzinfo=UTC)
        cutoff = datetime(2026, 3, 10, 15, 0, tzinfo=UTC)

        # --- Case 1: Repeated crash during recovery with changed tariff (1.20 -> 2.40) ---
        hass1, db_path = await _create_hass_with_sqlite_recorder(tmp_dir)
        try:
            instance1 = get_instance(hass1)
            source_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Rep",
                "source": "recorder",
                "statistic_id": "sensor.rep_import",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            }
            cost_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Grid Rep Cost",
                "source": "recorder",
                "statistic_id": "sensor.rep_cost",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }
            # 1 kWh/h for 4 hours (11:00..14:00) = 4 kWh total -> 1.20 @ 0.30, 2.40 @ 0.60
            async_import_statistics(
                hass1,
                source_meta,
                [
                    {"start": t0, "state": 10.0, "sum": 10.0},
                    {"start": t0 + timedelta(hours=1), "state": 11.0, "sum": 11.0},
                    {"start": t0 + timedelta(hours=2), "state": 12.0, "sum": 12.0},
                    {"start": t0 + timedelta(hours=3), "state": 13.0, "sum": 13.0},
                    {"start": t0 + timedelta(hours=4), "state": 14.0, "sum": 14.0},
                ],
            )
            # Two post-cutoff hourly rows (0.0, 0.0)
            async_import_statistics(
                hass1,
                cost_meta,
                [
                    {"start": cutoff, "state": 0.0, "sum": 0.0},
                    {"start": cutoff + timedelta(hours=1), "state": 0.0, "sum": 0.0},
                ],
            )
            # Simulate Run 1 (0.30 EUR/kWh -> 1.20 EUR) committed pre-cutoff, crashed before offset
            async_import_statistics(
                hass1,
                cost_meta,
                [
                    {"start": t0, "state": 0.0, "sum": 0.0},
                    {"start": t0 + timedelta(hours=1), "state": 0.3, "sum": 0.3},
                    {"start": t0 + timedelta(hours=2), "state": 0.6, "sum": 0.6},
                    {"start": t0 + timedelta(hours=3), "state": 0.9, "sum": 0.9},
                    {"start": t0 + timedelta(hours=4), "state": 1.2, "sum": 1.2},
                ],
            )
            await instance1.async_block_till_done()

            from custom_components.energy_cost_backfill.backfill import _save_pending_adjustment

            # Simulate Run 2 (changed tariff 0.60 -> 2.40) saving new marker & crashing BEFORE import
            await _save_pending_adjustment(
                hass1,
                "sensor.rep_cost",
                {
                    "cutoff": cutoff.isoformat(),
                    "base_adjustment": 1.2,
                    "base_checks": [
                        {"period": "hour", "start": cutoff.isoformat(), "old_sum": 0.0},
                        {
                            "period": "hour",
                            "start": (cutoff + timedelta(hours=1)).isoformat(),
                            "old_sum": 0.0,
                        },
                    ],
                    "expected_last_hour": (t0 + timedelta(hours=4)).isoformat(),
                    "expected_pre_cutoff_sum": 2.4,
                    "adjustment": 1.2,
                    "unit": "EUR",
                    "checks": [
                        {"period": "hour", "start": cutoff.isoformat(), "old_sum": 0.0},
                        {
                            "period": "hour",
                            "start": (cutoff + timedelta(hours=1)).isoformat(),
                            "old_sum": 0.0,
                        },
                    ],
                },
            )
        finally:
            await hass1.async_stop()

        hass2, db_path = await _create_hass_with_sqlite_recorder(tmp_dir)
        try:
            new_periods = [PricePeriod(start=date(2026, 3, 1), end=None, price=0.60)]
            dry = await async_backfill(
                hass2,
                source_statistic="sensor.rep_import",
                cost_statistic="sensor.rep_cost",
                cutoff=cutoff,
                periods=new_periods,
                dry_run=True,
            )
            assert dry.adjustment == 2.4

            res = await async_backfill(
                hass2,
                source_statistic="sensor.rep_import",
                cost_statistic="sensor.rep_cost",
                cutoff=cutoff,
                periods=new_periods,
                dry_run=False,
            )
            assert res.adjustment == 2.4
            rows = _read_sqlite_stats(db_path, "sensor.rep_cost")
            assert [round(r[2], 6) for r in rows] == [0.0, 0.6, 1.2, 1.8, 2.4, 2.4, 2.4]

            # --- Case 2: Rollback preserves NULL state and NULL sum rows + deletes missing rows ---
            instance2 = get_instance(hass2)
            null_src_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Null Src",
                "source": "recorder",
                "statistic_id": "sensor.null_src",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            }
            null_cost_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Null Cost",
                "source": "recorder",
                "statistic_id": "sensor.null_cost",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }
            async_import_statistics(
                hass2,
                null_src_meta,
                [
                    {"start": t0, "state": 10.0, "sum": 10.0},
                    {"start": t0 + timedelta(hours=1), "state": 11.0, "sum": 11.0},
                    {"start": t0 + timedelta(hours=2), "state": 12.0, "sum": 12.0},
                ],
            )
            # Post-cutoff has BOTH an hourly row AND a 5-minute row
            null_cutoff = t0 + timedelta(hours=3)
            async_import_statistics(
                hass2,
                null_cost_meta,
                [
                    {"start": t0, "state": 0.0, "sum": 1.0},
                    {"start": t0 + timedelta(hours=1), "state": 0.0, "sum": 1.0},
                    {"start": null_cutoff, "state": 0.0, "sum": 0.0},
                ],
            )
            await instance2.async_block_till_done()

            # Set t0 to state=NULL, sum=1.0 and t1 to state=NULL, sum=NULL directly in SQLite
            with sqlite3.connect(db_path) as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id FROM statistics_meta WHERE statistic_id = ?",
                    ("sensor.null_cost",),
                )
                meta_id = cur.fetchone()[0]
                cur.execute(
                    "UPDATE statistics SET state = NULL, sum = 1.0 WHERE metadata_id = ? AND start_ts = ?",
                    (meta_id, t0.timestamp()),
                )
                cur.execute(
                    "UPDATE statistics SET state = NULL, sum = NULL WHERE metadata_id = ? AND start_ts = ?",
                    (meta_id, (t0 + timedelta(hours=1)).timestamp()),
                )
                for offset_min, val in ((0, 0.10), (5, 0.20)):
                    ts = (null_cutoff + timedelta(minutes=offset_min)).timestamp()
                    cur.execute(
                        """
                        INSERT INTO statistics_short_term (metadata_id, created_ts, start_ts, state, sum)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (meta_id, ts, ts, val, val),
                    )
                conn.commit()

            # Missed offset -> rollback must restore (None, 1.0), (None, None), delete t2, keep post-cutoff
            with (
                patch.object(instance2, "async_adjust_statistics", lambda *_args, **_kwargs: None),
                pytest.raises(BackfillError, match="rolled back"),
            ):
                await async_backfill(
                    hass2,
                    source_statistic="sensor.null_src",
                    cost_statistic="sensor.null_cost",
                    cutoff=null_cutoff,
                    periods=[PricePeriod(start=date(2026, 3, 1), end=None, price=0.75)],
                    dry_run=False,
                )

            restored = _read_sqlite_stats(db_path, "sensor.null_cost")
            assert restored == [
                (t0.timestamp(), None, 1.0),
                ((t0 + timedelta(hours=1)).timestamp(), None, None),
                (null_cutoff.timestamp(), 0.0, 0.0),
            ]
            assert [round(r[2], 6) for r in _read_sqlite_short_term_stats(db_path, "sensor.null_cost")] == [
                0.10,
                0.20,
            ]

            # Normal run shifts BOTH hourly (0.0 -> 0.80) and 5-minute (0.10, 0.20 -> 0.90, 1.00)
            both_res = await async_backfill(
                hass2,
                source_statistic="sensor.null_src",
                cost_statistic="sensor.null_cost",
                cutoff=null_cutoff,
                periods=[PricePeriod(start=date(2026, 3, 1), end=None, price=0.90)],
                dry_run=False,
            )
            assert both_res.adjustment == 0.8
            assert [
                round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.null_cost")
            ] == [0.0, 0.9, 1.8, 0.8]
            assert [
                round(r[2], 6) for r in _read_sqlite_short_term_stats(db_path, "sensor.null_cost")
            ] == [0.90, 1.00]
        finally:
            await hass2.async_stop()
            dt_util.set_default_time_zone(orig_tz)


def test_sqlite_recorder_purged_ambiguous_checks_and_cutoff_change_preview() -> None:
    """Test purged check rows, partial/ambiguous post-cutoff abort, and changed-cutoff dry-run parity."""
    asyncio.run(_run_sqlite_recorder_purged_ambiguous_checks_and_cutoff_change_preview())


async def _run_sqlite_recorder_purged_ambiguous_checks_and_cutoff_change_preview() -> None:
    orig_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        t0 = datetime(2026, 3, 10, 10, 0, tzinfo=UTC)
        cutoff = datetime(2026, 3, 10, 13, 0, tzinfo=UTC)
        periods = [PricePeriod(start=date(2026, 3, 1), end=None, price=0.30)]

        hass, db_path = await _create_hass_with_sqlite_recorder(tmp_dir)
        try:
            instance = get_instance(hass)
            from custom_components.energy_cost_backfill.backfill import _save_pending_adjustment

            src_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Purge Src",
                "source": "recorder",
                "statistic_id": "sensor.purge_src",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            }
            cost_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Purge Cost",
                "source": "recorder",
                "statistic_id": "sensor.purge_cost",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }
            # 1 kWh/h for 11:00..15:00
            async_import_statistics(
                hass,
                src_meta,
                [
                    {"start": t0, "state": 10.0, "sum": 10.0},
                    {"start": t0 + timedelta(hours=1), "state": 12.0, "sum": 12.0},
                    {"start": t0 + timedelta(hours=2), "state": 14.0, "sum": 14.0},
                    {"start": cutoff, "state": 15.0, "sum": 15.0},
                    {"start": cutoff + timedelta(hours=1), "state": 16.0, "sum": 16.0},
                ],
            )
            # Pre-cutoff 1.20 EUR already committed, post-cutoff 13:00 already shifted to 1.20 EUR,
            # while a 5-minute check row at 13:00 was purged -> must NOT re-shift to 2.40!
            async_import_statistics(
                hass,
                cost_meta,
                [
                    {"start": t0, "state": 0.0, "sum": 0.0},
                    {"start": t0 + timedelta(hours=1), "state": 0.6, "sum": 0.6},
                    {"start": t0 + timedelta(hours=2), "state": 1.2, "sum": 1.2},
                    {"start": cutoff, "state": 0.0, "sum": 1.2},
                ],
            )
            await instance.async_block_till_done()

            checks_with_purged_5min = [
                {"period": "hour", "start": cutoff.isoformat(), "old_sum": 0.0},
                {"period": "5minute", "start": cutoff.isoformat(), "old_sum": 0.1},
            ]
            await _save_pending_adjustment(
                hass,
                "sensor.purge_cost",
                {
                    "cutoff": cutoff.isoformat(),
                    "base_adjustment": 0.0,
                    "base_checks": checks_with_purged_5min,
                    "expected_last_hour": (t0 + timedelta(hours=2)).isoformat(),
                    "expected_pre_cutoff_sum": 1.2,
                    "adjustment": 1.2,
                    "unit": "EUR",
                    "checks": checks_with_purged_5min,
                },
            )

            dry_purged = await async_backfill(
                hass,
                source_statistic="sensor.purge_src",
                cost_statistic="sensor.purge_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=True,
            )
            assert dry_purged.adjustment == 0.0

            res_purged = await async_backfill(
                hass,
                source_statistic="sensor.purge_src",
                cost_statistic="sensor.purge_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert res_purged.adjustment == 0.0
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.purge_cost")] == [
                0.0,
                0.6,
                1.2,
                1.2,
            ]

            # --- Case 2: Missing check row while remaining row is UNSHIFTED -> abort without mutation ---
            await _save_pending_adjustment(
                hass,
                "sensor.purge_cost",
                {
                    "cutoff": cutoff.isoformat(),
                    "base_adjustment": 0.0,
                    "base_checks": checks_with_purged_5min,
                    "expected_last_hour": (t0 + timedelta(hours=2)).isoformat(),
                    "expected_pre_cutoff_sum": 1.2,
                    "adjustment": 1.2,
                    "unit": "EUR",
                    "checks": [
                        {"period": "hour", "start": cutoff.isoformat(), "old_sum": 1.2},  # unshifted!
                        {"period": "5minute", "start": cutoff.isoformat(), "old_sum": 0.1},  # missing!
                    ],
                },
            )
            with pytest.raises(BackfillError, match="Ambiguous post-cutoff state"):
                await async_backfill(
                    hass,
                    source_statistic="sensor.purge_src",
                    cost_statistic="sensor.purge_cost",
                    cutoff=cutoff,
                    periods=periods,
                    dry_run=False,
                )
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.purge_cost")] == [
                0.0,
                0.6,
                1.2,
                1.2,
            ]

            # --- Case 3: Partially shifted rows (13:00=1.20 shifted, 14:00=0.0 unshifted) -> abort ---
            async_import_statistics(
                hass,
                cost_meta,
                [{"start": cutoff + timedelta(hours=1), "state": 0.0, "sum": 0.0}],
            )
            await instance.async_block_till_done()
            partial_checks = [
                {"period": "hour", "start": cutoff.isoformat(), "old_sum": 0.0},
                {"period": "hour", "start": (cutoff + timedelta(hours=1)).isoformat(), "old_sum": 0.0},
            ]
            await _save_pending_adjustment(
                hass,
                "sensor.purge_cost",
                {
                    "cutoff": cutoff.isoformat(),
                    "base_adjustment": 0.0,
                    "base_checks": partial_checks,
                    "expected_last_hour": (t0 + timedelta(hours=2)).isoformat(),
                    "expected_pre_cutoff_sum": 1.2,
                    "adjustment": 1.2,
                    "unit": "EUR",
                    "checks": partial_checks,
                },
            )
            with pytest.raises(BackfillError, match="Ambiguous post-cutoff state"):
                await async_backfill(
                    hass,
                    source_statistic="sensor.purge_src",
                    cost_statistic="sensor.purge_cost",
                    cutoff=cutoff,
                    periods=periods,
                    dry_run=False,
                )
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.purge_cost")] == [
                0.0,
                0.6,
                1.2,
                1.2,
                0.0,
            ]

            # --- Case 4: Dry-run parity with changed start/cutoff & pending unapplied recovery ---
            # Set 13:00=0.0, 14:00=0.5, 15:00=0.8 (all unshifted) with pending +1.20 at 13:00
            async_import_statistics(
                hass,
                cost_meta,
                [
                    {"start": cutoff, "state": 0.0, "sum": 0.0},
                    {"start": cutoff + timedelta(hours=1), "state": 0.5, "sum": 0.5},
                    {"start": cutoff + timedelta(hours=2), "state": 0.8, "sum": 0.8},
                ],
            )
            await instance.async_block_till_done()
            await _save_pending_adjustment(
                hass,
                "sensor.purge_cost",
                {
                    "cutoff": cutoff.isoformat(),
                    "base_adjustment": 0.0,
                    "base_checks": [
                        {"period": "hour", "start": cutoff.isoformat(), "old_sum": 0.0},
                        {"period": "hour", "start": (cutoff + timedelta(hours=1)).isoformat(), "old_sum": 0.5},
                        {"period": "hour", "start": (cutoff + timedelta(hours=2)).isoformat(), "old_sum": 0.8},
                    ],
                    "expected_last_hour": (t0 + timedelta(hours=2)).isoformat(),
                    "expected_pre_cutoff_sum": 1.2,
                    "adjustment": 1.2,
                    "unit": "EUR",
                    "checks": [
                        {"period": "hour", "start": cutoff.isoformat(), "old_sum": 0.0},
                        {"period": "hour", "start": (cutoff + timedelta(hours=1)).isoformat(), "old_sum": 0.5},
                        {"period": "hour", "start": (cutoff + timedelta(hours=2)).isoformat(), "old_sum": 0.8},
                    ],
                },
            )

            # Preview for [14:00, 15:00): after healing 13:00 (+1.20), initial_cost_sum=1.20,
            # previous_sum_before_cutoff=1.70, 1 kWh*0.30=0.30 -> new_total=1.50, adjustment=-0.20
            dry_changed = await async_backfill(
                hass,
                source_statistic="sensor.purge_src",
                cost_statistic="sensor.purge_cost",
                start=cutoff + timedelta(hours=1),
                cutoff=cutoff + timedelta(hours=2),
                periods=periods,
                dry_run=True,
            )
            assert dry_changed.adjustment == -0.2
            # Dry-run must NOT mutate DB
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.purge_cost")] == [
                0.0,
                0.6,
                1.2,
                0.0,
                0.5,
                0.8,
            ]

            written_changed = await async_backfill(
                hass,
                source_statistic="sensor.purge_src",
                cost_statistic="sensor.purge_cost",
                start=cutoff + timedelta(hours=1),
                cutoff=cutoff + timedelta(hours=2),
                periods=periods,
                dry_run=False,
            )
            assert written_changed.adjustment == dry_changed.adjustment == -0.2
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.purge_cost")] == [
                0.0,
                0.6,
                1.2,
                1.2,
                1.5,
                1.8,
            ]
        finally:
            await hass.async_stop()
            dt_util.set_default_time_zone(orig_tz)


def test_sqlite_recorder_partial_offset_rollback_journal_retention_and_concurrency() -> None:
    """Test partial offset rollback across both tables, journal retention on failed restore, and concurrent journal saves."""
    asyncio.run(_run_sqlite_recorder_partial_offset_rollback_journal_retention_and_concurrency())


async def _run_sqlite_recorder_partial_offset_rollback_journal_retention_and_concurrency() -> None:
    orig_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        t0 = datetime(2026, 3, 10, 10, 0, tzinfo=UTC)
        cutoff = datetime(2026, 3, 10, 13, 0, tzinfo=UTC)
        periods = [PricePeriod(start=date(2026, 3, 1), end=None, price=0.30)]

        hass, db_path = await _create_hass_with_sqlite_recorder(tmp_dir)
        try:
            instance = get_instance(hass)
            from custom_components.energy_cost_backfill.backfill import (
                _load_pending_adjustment,
                _save_pending_adjustment,
            )

            src_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Partial Src",
                "source": "recorder",
                "statistic_id": "sensor.part_src",
                "unit_class": "energy",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            }
            cost_meta = {
                "has_mean": False,
                "mean_type": StatisticMeanType.NONE,
                "has_sum": True,
                "name": "Partial Cost",
                "source": "recorder",
                "statistic_id": "sensor.part_cost",
                "unit_class": None,
                "unit_of_measurement": "EUR",
            }
            async_import_statistics(
                hass,
                src_meta,
                [
                    {"start": t0, "state": 10.0, "sum": 10.0},
                    {"start": t0 + timedelta(hours=1), "state": 12.0, "sum": 12.0},
                    {"start": t0 + timedelta(hours=2), "state": 14.0, "sum": 14.0},
                ],
            )
            async_import_statistics(
                hass,
                cost_meta,
                [
                    {"start": cutoff, "state": 0.0, "sum": 0.0},
                    {"start": cutoff + timedelta(hours=1), "state": 0.0, "sum": 0.0},
                ],
            )
            await instance.async_block_till_done()

            with sqlite3.connect(db_path) as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id FROM statistics_meta WHERE statistic_id = ?",
                    ("sensor.part_cost",),
                )
                meta_id = cur.fetchone()[0]
                for offset_min, val in ((0, 0.10), (5, 0.20)):
                    ts = (cutoff + timedelta(minutes=offset_min)).timestamp()
                    cur.execute(
                        """
                        INSERT INTO statistics_short_term (metadata_id, created_ts, start_ts, state, sum)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (meta_id, ts, ts, val, val),
                    )
                conn.commit()

            def _partial_adjust(_stat_id, start_time, adjustment, _unit):
                # Shift ONLY the first row in each table, leaving the second unshifted!
                with sqlite3.connect(db_path) as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "UPDATE statistics SET sum = sum + ? WHERE metadata_id = ? AND start_ts = ?",
                        (adjustment, meta_id, start_time.timestamp()),
                    )
                    cur.execute(
                        "UPDATE statistics_short_term SET sum = sum + ? WHERE metadata_id = ? AND start_ts = ?",
                        (adjustment, meta_id, start_time.timestamp()),
                    )
                    conn.commit()

            # 1. Partial offset -> must restore BOTH pre-cutoff (deleted) AND post-cutoff (0.0, 0.0 / 0.10, 0.20)
            with (
                patch.object(instance, "async_adjust_statistics", _partial_adjust),
                pytest.raises(BackfillError, match="restored"),
            ):
                await async_backfill(
                    hass,
                    source_statistic="sensor.part_src",
                    cost_statistic="sensor.part_cost",
                    cutoff=cutoff,
                    periods=periods,
                    dry_run=False,
                )

            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.part_cost")] == [
                0.0,
                0.0,
            ]
            assert [
                round(r[2], 6) for r in _read_sqlite_short_term_stats(db_path, "sensor.part_cost")
            ] == [0.10, 0.20]
            assert await _load_pending_adjustment(hass, "sensor.part_cost") is None

            # 2. Regular retry after clean restore -> 1.20/1.20 and 1.30/1.40 (NEVER 2.40/1.20)
            ok_res = await async_backfill(
                hass,
                source_statistic="sensor.part_src",
                cost_statistic="sensor.part_cost",
                cutoff=cutoff,
                periods=periods,
                dry_run=False,
            )
            assert ok_res.adjustment == 1.2
            assert [round(r[2], 6) for r in _read_sqlite_stats(db_path, "sensor.part_cost")] == [
                0.0,
                0.6,
                1.2,
                1.2,
                1.2,
            ]
            assert [
                round(r[2], 6) for r in _read_sqlite_short_term_stats(db_path, "sensor.part_cost")
            ] == [1.30, 1.40]

            # 3. If post-cutoff restore itself fails on partial offset, journal MUST be retained
            #    and subsequent retry must abort as ambiguous instead of blindly shifting again.
            with (
                patch.object(instance, "async_adjust_statistics", _partial_adjust),
                patch(
                    "custom_components.energy_cost_backfill.backfill._restore_post_cutoff_rows",
                    side_effect=RuntimeError("restore blocked"),
                ),
                pytest.raises(BackfillError, match="journal was retained"),
            ):
                await async_backfill(
                    hass,
                    source_statistic="sensor.part_src",
                    cost_statistic="sensor.part_cost",
                    cutoff=cutoff,
                    periods=[PricePeriod(start=date(2026, 3, 1), end=None, price=0.50)],
                    dry_run=False,
                )

            assert await _load_pending_adjustment(hass, "sensor.part_cost") is not None
            with pytest.raises(BackfillError, match="Ambiguous post-cutoff state"):
                await async_backfill(
                    hass,
                    source_statistic="sensor.part_src",
                    cost_statistic="sensor.part_cost",
                    cutoff=cutoff,
                    periods=[PricePeriod(start=date(2026, 3, 1), end=None, price=0.50)],
                    dry_run=False,
                )

            # 4. Concurrent journal saves for two different statistics must not overwrite each other
            await asyncio.gather(
                _save_pending_adjustment(hass, "sensor.concurrent_a", {"adjustment": 1.0}),
                _save_pending_adjustment(hass, "sensor.concurrent_b", {"adjustment": 2.0}),
            )
            assert (await _load_pending_adjustment(hass, "sensor.concurrent_a")) == {
                "adjustment": 1.0
            }
            assert (await _load_pending_adjustment(hass, "sensor.concurrent_b")) == {
                "adjustment": 2.0
            }
        finally:
            await hass.async_stop()
            dt_util.set_default_time_zone(orig_tz)
