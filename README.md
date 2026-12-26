<p align="center">
  <img src="custom_components/energy_cost_backfill/brand/icon.png" alt="Energy Cost Backfill &amp; Fix" width="128" />
</p>

<h1 align="center">Energy Cost Backfill &amp; Fix for Home Assistant</h1>

<p align="center">
  <a href="https://www.home-assistant.io/"><img src="https://img.shields.io/badge/Home%20Assistant-Marketplace-41BDF5.svg" alt="Marketplace" /></a>
  <a href="https://github.com/KoLSMS/ha-energy-cost-backfill/actions/workflows/validate.yml"><img src="https://github.com/KoLSMS/ha-energy-cost-backfill/actions/workflows/validate.yml/badge.svg" alt="Validate" /></a>
  <a href="https://github.com/KoLSMS/ha-energy-cost-backfill/releases"><img src="https://img.shields.io/github/downloads/KoLSMS/ha-energy-cost-backfill/total.svg" alt="Downloads" /></a>
  <a href="https://ko-fi.com/kolsms"><img src="https://img.shields.io/badge/Buy%20me%20a%20coffee-Ko--fi-FF5E5B.svg?logo=ko-fi&logoColor=white" alt="Buy me a coffee" /></a>
</p>

<p align="center">
  Backfill missing historic costs or fix incorrect prices for <strong>electricity, gas, and water</strong> in the Home Assistant <strong>energy dashboard</strong> — without manual database edits.
</p>

<p align="center">
  <a href="https://kolsms.info/projekte/ha-energy-cost-backfill.html">Project website</a>
</p>

> [!NOTE]
> **Inspiration & Special Thanks:**  
> This integration would not exist without [simon42](https://www.youtube.com/@simon42). I have been following his channel for years and watched every single one of his videos. It was [this specific video](https://www.youtube.com/watch?v=v6iW8YGtaz4) that finally sparked my motivation to build a clean, UI-based solution myself — and that is how **Energy Cost Backfill & Fix** was born. Thank you for all the incredible Home Assistant content you have created over the years!

## Why?

This integration solves two common problems in the Home Assistant Energy Dashboard — for **electricity (consumption & feed-in), gas, and water**:

1. **You forgot to configure a price:** When you finally enter a price per kWh or m³, Home Assistant creates a cost statistic (e.g. `sensor.grid_consumption_cost`), but all months or years before that show no costs.
2. **You entered a wrong price or missed a tariff change:** If you accidentally entered the wrong price per kWh or m³ or forgot to update the Energy Dashboard when your utility contract changed, you can cleanly recalculate and overwrite any past period.

## Features

- **Multiple price periods & HT/NT:** Define as many fixed-price date ranges as you need (e.g. old contract in 2025, new contract in 2026), optionally with a daily time-of-day **off-peak (HT/NT)** tariff per period.
- **Smart defaults:** Automatically reads the price currently configured in your Energy Dashboard, detects the first available energy data, and pre-fills any uncovered date gaps.
- **Safe dry-run preview & breakdowns:** Always test with **Calculate preview** first — nothing is written to the database, and you get a per-period breakdown in the notification plus a monthly breakdown (`monthly_breakdown`) in the sensor attributes.
- **Write protection:** **Write costs** refuses to write if any hour before the cutoff is not covered by a price period, preventing accidental overwriting with `0`.
- **Seamless continuity:** All existing cost rows from the cutoff onwards are shifted by the difference so the Energy Dashboard shows no jump or negative spike.
- **English & German UI:** Automatically uses German when Home Assistant is set to German, and English for all other languages.

## Screenshots

<table>
  <tr>
    <td align="center"><strong>1. Mode selection</strong></td>
    <td align="center"><strong>2. Price periods</strong></td>
    <td align="center"><strong>3. Device page &amp; preview</strong></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/mode-selection.png" alt="Mode selection dialog" width="280" /></td>
    <td><img src="docs/screenshots/price-period.png" alt="Price period dialog" width="280" /></td>
    <td><img src="docs/screenshots/device-overview.png" alt="Device overview cards" width="240" /></td>
  </tr>
</table>

> [!IMPORTANT]
> **Not for dynamic tariffs**
> This integration is designed exclusively for **fixed prices per date range** (one price per kWh/m³ for each configured period). It is **not** suitable for dynamic or spot-market tariffs (such as Tibber, aWATTar, Nord Pool, or Octopus Agile) where prices change every hour or 15 minutes.
>
> *Switched from a fixed tariff to a dynamic tariff later?* You **can** still backfill or fix the earlier fixed-price period by setting the end timestamp (`Recalculate until`) to the exact time your dynamic tariff started — all dynamic cost entries from that point onwards are preserved and shifted seamlessly.

## How it works

1. It reads the hourly long-term statistics of your energy meter up to a **cutoff** (normalised to kWh or m³).
2. It multiplies each hour by the price that was valid on that day.
3. It writes the running total as hourly rows into the cost statistic (`…_cost` or `…_compensation`).
4. All existing rows from the cutoff onwards are shifted by the difference between the new total and the previous total before the cutoff.

Running it more than once is safe: if the prices are unchanged, the adjustment on the second run is `0`.

## Installation

### Home Assistant Marketplace (recommended)

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=KoLSMS&repository=ha-energy-cost-backfill&category=integration)

1. Click the button above (or open *Settings → Marketplace* in Home Assistant and search for **Energy Cost Backfill & Fix**).
2. Install the integration and restart Home Assistant.

### Manual

Copy `custom_components/energy_cost_backfill` to `/config/custom_components/` and restart Home Assistant.

## Configuration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=energy_cost_backfill)

*Settings → Devices & services → Add integration → Energy Cost Backfill & Fix*

1. **Source:** your electricity, gas, or water statistic (grid consumption, return to grid, gas, water, … — volume units like liters are automatically converted to m³).
2. **Target:** the cost statistic created by the energy dashboard (`…_cost` or `…_compensation`).
3. **Mode & time range:** Choose **Backfill missing costs** (from your very first consumption data up to the detected first cost entry) or **Fix existing period** (explicit **From** and **Until** timestamps). Everything before **From** stays untouched, and everything from **Until** onwards is kept and only shifted by the difference.
4. **Price periods:** price per kWh/m³ with "valid from", an optional "valid until", and an optional off-peak (HT/NT) time window.

Create one entry per energy source (e.g. consumption *and* return to grid). You can adjust price periods and the cutoff anytime via **Configure**.

> [!NOTE]
> **Just configured the price in the energy dashboard?**
> Home Assistant only creates the first long-term statistics entry for `…_cost` / `…_compensation` at the next statistics run (at the latest on the next full hour). Wait until that first entry exists before setting up this integration – then the target statistic will appear in the dropdown and the cutoff is detected automatically.

## Usage

| Entity | Purpose |
|---|---|
| `button.…_calculate_preview` | Only calculates and shows the result as a notification. Nothing is written. |
| `button.…_write_costs` | Writes the values to the database (blocked if any hours before cutoff lack a price). |
| `sensor.…_calculated_historic_costs` | Result of the last run, with `period_breakdown` and `monthly_breakdown` as attributes. |
| `sensor.…_configured_prices` | Diagnostic overview of your configured price periods (incl. HT/NT). |
| `sensor.…_recalculate_from` | Diagnostic start timestamp (`Beginning` or custom start). |
| `sensor.…_recalculate_until` | Diagnostic end timestamp (`cutoff`). |

There is also the admin-only action `energy_cost_backfill.run` (with `dry_run: true/false` and response data).

> [!CAUTION]
> This integration modifies long-term statistics in the recorder database. **Create a backup first** and check the preview.

## Limitations

- **No dynamic / hourly spot tariffs:** only fixed prices per date period are supported (though an earlier fixed-price phase before switching to a dynamic tariff can still be recalculated).
- **No base fees:** fixed base fees are not included here — if you also want to track & backfill daily, monthly, or yearly fixed base fees in the Energy Dashboard, check out the companion integration [Energy Base Fee](https://github.com/KoLSMS/ha-energy-base-fee) (available in the Home Assistant Marketplace).
- **No built-in undo:** changes are written directly to recorder statistics, so always create a backup first and verify with **Calculate preview**.
- **First hour:** the very first hour of the source statistic is counted as zero consumption.

## Support

If this integration saved you hours of manual statistics editing and you'd like to buy me a coffee:

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/kolsms)

## License

[MIT](LICENSE)
