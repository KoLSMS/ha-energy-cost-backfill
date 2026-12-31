"""Unit tests for Energy Dashboard v1 & v2 dual-schema price lookup."""

from __future__ import annotations

from types import SimpleNamespace

from custom_components.energy_cost_backfill.config_flow import (
    DEFAULT_PRICE_FALLBACK,
    _extract_energy_dashboard_price,
    _iter_energy_price_items,
)


class _FakeStates:
    def __init__(self, states: dict[str, str] | None = None) -> None:
        self._states = {k: SimpleNamespace(state=v) for k, v in (states or {}).items()}

    def get(self, entity_id: str) -> SimpleNamespace | None:
        return self._states.get(entity_id)


def _fake_hass(states: dict[str, str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(states=_FakeStates(states))


def test_v1_nested_grid_import_and_export() -> None:
    """Verify legacy nested v1 schema with flow_from and flow_to."""
    data = {
        "energy_sources": [
            {
                "type": "grid",
                "flow_from": [
                    {
                        "stat_energy_from": "sensor.grid_in",
                        "stat_cost": "sensor.grid_in_cost",
                        "number_energy_price": 0.307,
                    }
                ],
                "flow_to": [
                    {
                        "stat_energy_to": "sensor.grid_out",
                        "stat_compensation": "sensor.grid_out_comp",
                        "entity_energy_price": "input_number.feed_in_price",
                    },
                    {
                        "stat_energy_to": "sensor.grid_out2",
                        "stat_compensation": "sensor.grid_out2_comp",
                        "number_energy_price": 0.085,
                    },
                ],
            },
            {
                "type": "battery",
                "stat_energy_from": "sensor.bat_discharge",
                "stat_energy_to": "sensor.bat_charge",
            },
        ]
    }
    hass = _fake_hass({"input_number.feed_in_price": "0.082"})

    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.grid_in", "sensor.grid_in_cost")
        == 0.307
    )
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.grid_out", "sensor.grid_out_comp")
        == 0.082
    )
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.grid_out2", "sensor.grid_out2_comp")
        == 0.085
    )
    # Battery must not match
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.bat_discharge", "sensor.bat_cost")
        == DEFAULT_PRICE_FALLBACK
    )


def test_v1_flat_grid_import_and_export() -> None:
    """Verify flat v1 grid schema (e.g. HA 2026.12) without flow_from/flow_to."""
    data = {
        "energy_sources": [
            {
                "type": "grid",
                "stat_energy_from": "sensor.flat_in",
                "stat_cost": "sensor.flat_in_cost",
                "number_energy_price": 0.295,
                "stat_energy_to": "sensor.flat_out",
                "stat_compensation": "sensor.flat_out_comp",
                "entity_energy_price_export": "input_number.flat_export_price",
            }
        ]
    }
    hass = _fake_hass({"input_number.flat_export_price": "0.079"})

    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.flat_in", "sensor.flat_in_cost")
        == 0.295
    )
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.flat_out", "sensor.flat_out_comp")
        == 0.079
    )


def test_v1_gas_and_water() -> None:
    """Verify legacy v1 gas and water sources."""
    data = {
        "energy_sources": [
            {
                "type": "gas",
                "stat_energy_from": "sensor.gas_m3",
                "stat_cost": "sensor.gas_cost",
                "number_energy_price": 1.25,
            },
            {
                "type": "water",
                "stat_energy_from": "sensor.water_m3",
                "stat_cost": "sensor.water_cost",
                "entity_energy_price": "input_number.water_price",
            },
        ]
    }
    hass = _fake_hass({"input_number.water_price": "4.15"})

    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.gas_m3", "sensor.gas_cost") == 1.25
    )
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.water_m3", "sensor.water_cost")
        == 4.15
    )


def test_v2_flat_grid_import_and_export() -> None:
    """Verify HA 2027.1 v2 flat meter source for both import and export."""
    data = {
        "sources": [
            {
                "resource": "electricity",
                "type": "meter",
                "stat_energy_from": "sensor.smart_energy_250_energie",
                "stat_cost": "sensor.smart_energy_250_energie_cost",
                "number_energy_price": 0.315,
                "stat_energy_to": "sensor.smart_energy_250_export",
                "stat_compensation": "sensor.smart_energy_250_export_comp",
                "entity_energy_price_export": "input_number.export_tariff",
            },
            {
                "resource": "electricity",
                "type": "meter",
                "stat_energy_from": "sensor.grid2_in",
                "stat_cost": "sensor.grid2_in_cost",
                "entity_energy_price": "input_number.import_tariff",
                "stat_energy_to": "sensor.grid2_out",
                "stat_compensation": "sensor.grid2_out_comp",
                "number_energy_price_export": 0.075,
            },
        ]
    }
    hass = _fake_hass(
        {
            "input_number.export_tariff": "0.081",
            "input_number.import_tariff": "0.289",
        }
    )

    assert (
        _extract_energy_dashboard_price(
            hass, data, "sensor.smart_energy_250_energie", "sensor.smart_energy_250_energie_cost"
        )
        == 0.315
    )
    assert (
        _extract_energy_dashboard_price(
            hass, data, "sensor.smart_energy_250_export", "sensor.smart_energy_250_export_comp"
        )
        == 0.081
    )
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.grid2_in", "sensor.grid2_in_cost")
        == 0.289
    )
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.grid2_out", "sensor.grid2_out_comp")
        == 0.075
    )


def test_v2_gas_water_heat_and_ignored_sources() -> None:
    """Verify v2 gas/water/heat meters work while home, storage, production, fixed_costs are ignored."""
    data = {
        "sources": [
            {
                "resource": "gas",
                "type": "meter",
                "stat_energy_from": "sensor.gas_total",
                "stat_cost": "sensor.gas_total_cost",
                "number_energy_price": 1.18,
            },
            {
                "resource": "water",
                "type": "meter",
                "stat_energy_from": "sensor.water_total",
                "stat_cost": "sensor.water_total_cost",
                "entity_energy_price": "input_number.water",
            },
            {
                "resource": "heat",
                "type": "meter",
                "stat_energy_from": "sensor.heat_total",
                "stat_cost": "sensor.heat_total_cost",
                "number_energy_price": 0.15,
            },
            {
                "resource": "electricity",
                "type": "home",
                "stat_energy_from": "sensor.home_total",
                "stat_cost": "sensor.home_total_cost",
                "number_energy_price": 0.30,
            },
            {
                "resource": "electricity",
                "type": "storage",
                "stat_energy_from": "sensor.bat_out",
                "stat_energy_to": "sensor.bat_in",
                "number_energy_price": 0.99,
            },
            {
                "resource": "electricity",
                "type": "production",
                "stat_energy_from": "sensor.solar",
            },
        ],
        "fixed_costs": [
            {
                "id": "fc1",
                "resource": "electricity",
                "name": "Base fee",
                "number_amount": 10.0,
                "period": "month",
            }
        ],
    }
    hass = _fake_hass({"input_number.water": "3.85"})

    assert len(_iter_energy_price_items(data)) == 3
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.gas_total", "sensor.gas_total_cost")
        == 1.18
    )
    assert (
        _extract_energy_dashboard_price(
            hass, data, "sensor.water_total", "sensor.water_total_cost"
        )
        == 3.85
    )
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.heat_total", "sensor.heat_total_cost")
        == 0.15
    )
    # Ignored sources and native fixed_costs must fall back
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.home_total", "sensor.home_total_cost")
        == DEFAULT_PRICE_FALLBACK
    )
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.bat_out", "sensor.bat_cost")
        == DEFAULT_PRICE_FALLBACK
    )
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.solar", "sensor.solar_cost")
        == DEFAULT_PRICE_FALLBACK
    )
    assert (
        _extract_energy_dashboard_price(hass, data, "sensor.fc1", "fc1")
        == DEFAULT_PRICE_FALLBACK
    )


def test_fallbacks() -> None:
    """Verify fallback when data is empty or entity state is unavailable."""
    hass = _fake_hass({"input_number.broken": "unavailable"})
    data = {
        "sources": [
            {
                "resource": "electricity",
                "type": "meter",
                "stat_energy_from": "sensor.e",
                "stat_cost": "sensor.e_cost",
                "entity_energy_price": "input_number.broken",
            }
        ]
    }
    assert _extract_energy_dashboard_price(hass, None, "sensor.e", "sensor.e_cost") == -10.0
    assert _extract_energy_dashboard_price(hass, {}, "sensor.e", "sensor.e_cost") == -10.0
    assert _extract_energy_dashboard_price(hass, data, "sensor.e", "sensor.e_cost") == -10.0
