<p align="center">
  <img src="custom_components/energy_cost_backfill/brand/icon.png" alt="Energy Cost Backfill" width="128" />
</p>

<h1 align="center">Energy Cost Backfill for Home Assistant</h1>

<p align="center">
  <a href="https://www.home-assistant.io/"><img src="https://img.shields.io/badge/Home%20Assistant-Marketplace-41BDF5.svg" alt="Marketplace" /></a>
  <a href="https://github.com/KoLSMS/ha-energy-cost-backfill/actions/workflows/validate.yml"><img src="https://github.com/KoLSMS/ha-energy-cost-backfill/actions/workflows/validate.yml/badge.svg" alt="Validate" /></a>
</p>

<p align="center">
  Fills in the costs (or feed-in compensation) in the <strong>energy dashboard</strong> for the time before a price per kWh was configured.
</p>

## Why?

When you set a price in the energy dashboard, Home Assistant creates a cost statistic (e.g. `sensor.grid_consumption_cost`). For the time before that, there are no cost values. If you forgot to set the price for years, the dashboard shows no costs for all that time. Until now, the only fix was to correct the statistics by hand.

## How it works

1. It reads the hourly long-term statistics of your energy meter up to a **cutoff** (normalised to kWh or m³).
2. It multiplies each hour by the price that was valid on that day. You can define multiple **price periods**, e.g. when your tariff changed.
3. It writes the running total as hourly rows into the cost statistic.
4. All existing rows from the cutoff onwards are shifted by the calculated total. This way the dashboard shows no jump and no negative value.

Running it more than once is safe: if the prices are unchanged, the adjustment on the second run is 0. Values entered **manually** before the cutoff are overwritten or neutralised.

## Installation

### Home Assistant Marketplace (recommended)

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=KoLSMS&repository=ha-energy-cost-backfill&category=integration)

1. Click the button above (or go to *Settings → Marketplace* → ⋮ → *Custom repositories* and add `https://github.com/KoLSMS/ha-energy-cost-backfill` with type *Integration*).
2. Install **Energy Cost Backfill** and restart Home Assistant.

### Manual

Copy `custom_components/energy_cost_backfill` to `/config/custom_components/` and restart Home Assistant.

## Configuration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=energy_cost_backfill)

*Settings → Devices & services → Add integration → Energy Cost Backfill*

1. **Source:** your energy statistic (grid consumption, return to grid, gas, …).
2. **Target:** the cost statistic created by the energy dashboard (`…_cost` or `…_compensation`).
3. **Cutoff:** the point in time from which Home Assistant records the costs correctly by itself, usually when you entered the price.
4. **Price periods:** price per kWh/m³ with "valid from" and an optional "valid until".

Create one entry per energy source (e.g. consumption *and* return to grid). You can change prices and the cutoff later via **Configure**.

> [!NOTE]
> **Just configured the price in the energy dashboard?**
> Home Assistant only creates the first long-term statistics entry for `…_cost` / `…_compensation` at the next statistics run (at the latest on the next full hour). Wait until that first entry exists before setting up this integration – then the target statistic will appear in the dropdown and the cutoff is detected automatically.

## Usage

| Entity | Purpose |
|---|---|
| `button.…_calculate_preview` | Only calculates and shows the result as a notification. Nothing is written. |
| `button.…_write_costs` | Writes the values to the database. |
| `sensor.…_calculated_historic_costs` | Result of the last run, with details as attributes. |

There is also the action `energy_cost_backfill.run` (with `dry_run: true/false` and response data).

> [!CAUTION]
> This integration modifies long-term statistics in the recorder database. **Create a backup first** and check the preview.

## Limitations

- Only fixed prices per period, no dynamic tariffs. The base fee is not included, just like in the energy dashboard itself.
- The first hour of the source statistic is counted as zero consumption.
- Hours without a matching price period are calculated with 0 and reported as a warning in the preview.

## Support

If this integration saved you hours of manual statistics editing and you'd like to buy me a coffee:

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/kolsms)

## License

[MIT](LICENSE)
