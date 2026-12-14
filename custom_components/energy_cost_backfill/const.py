"""Constants for Energy Cost Backfill."""

from __future__ import annotations

DOMAIN = "energy_cost_backfill"

CONF_SOURCE_STATISTIC = "source_statistic"
CONF_COST_STATISTIC = "cost_statistic"
CONF_START = "start"
CONF_CUTOFF = "cutoff"
CONF_PERIODS = "periods"

CONF_PERIOD_START = "start"
CONF_PERIOD_END = "end"
CONF_PERIOD_PRICE = "price"
CONF_PERIOD_OFF_PEAK_PRICE = "off_peak_price"
CONF_PERIOD_OFF_PEAK_START = "off_peak_start"
CONF_PERIOD_OFF_PEAK_END = "off_peak_end"
CONF_ADD_ANOTHER = "add_another"
CONF_BACK = "back"
CONF_EDIT = "edit"
CONF_REMOVE = "remove"

SERVICE_RUN = "run"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_DRY_RUN = "dry_run"


def signal_result_updated(entry_id: str) -> str:
    """Return the dispatcher signal for a finished calculation."""
    return f"{DOMAIN}_result_updated_{entry_id}"
