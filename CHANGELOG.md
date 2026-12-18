# Changelog

All notable changes to **Energy Cost Backfill & Fix** are documented in this file.

## [1.4.2] - 2026-12-18

### Security
- Restricted the `energy_cost_backfill.run` action to administrators via `async_register_admin_service`.

## [1.4.1] - 2026-12-15

### Added
- Enabled `zip_release` (`energy_cost_backfill.zip`) in `hacs.json` and added `.github/workflows/release.yml` to attach a release zip asset automatically so Marketplace downloads are counted.
- Added GitHub Downloads badge to `README.md`.

## [1.4.0] - 2026-12-14

### Added
- Optional time-of-day **HT/NT (off-peak)** tariff support per price period (`off_peak_price`, `off_peak_start`, `off_peak_end`).
- **Per-period breakdown** in preview/write notifications (`period_breakdown` attribute and formatted lines).
- **Monthly cost breakdown** (`monthly_breakdown`) in the `calculated_historic_costs` sensor attributes.
- Display of **Source** and **Target** statistics directly in the integration's settings menu.

## [1.3.5] - 2026-12-01

### Changed
- Split the single combined diagnostic period sensor (`recalculation_period`) into two dedicated sensors: **Recalculate from** (`Berechnen ab`) and **Recalculate until** (`Berechnen bis`) so labels and timestamps never wrap or truncate.

### Added
- English UI screenshots, Ko-fi header badge, and simon42 inspiration credit in `README.md`.

## [1.3.4] - 2026-12-01

### Changed
- Renamed the German execute button, service name, and preview notification references from *Kosten nachtragen* to **Kosten schreiben** (matching English *Write costs*) to fit both backfilling and fixing existing periods.

## [1.3.3] - 2026-12-01

### Fixed
- Disallowed future end timestamps (`cutoff`) in both the config/options flows and `async_backfill` with a localized error message.

## [1.3.2] - 2026-12-01

### Changed
- Renamed the `price_periods` diagnostic sensor to **Configured prices** (*Hinterlegte Preise*) and replaced the `-` empty state with **No prices configured** (*Keine Preise hinterlegt*).
- Localized the missing-prices validation error in German and English.

## [1.3.1] - 2026-12-01

### Added
- Back navigation across all setup flow steps (*Back to statistic selection* in the mode menu, and a *Back to previous step* toggle in the backfill, fix, and price period forms) while preserving previous inputs.

## [1.3.0] - 2026-12-01

### Changed
- Redesigned the setup flow with an explicit mode selection after choosing statistics: **Backfill missing costs** (single end timestamp) vs. **Fix existing period** (explicit *From* and *Until* timestamps), with automatic recommendations based on whether a gap exists before the first cost entry.

## [1.2.7] - 2026-11-30

### Changed
- Unified terminology (*First consumption data* / *Erste Verbrauchsdaten*), added the selected end timestamp to the price period dialog, and standardized displayed timestamps to `DD.MM.YYYY HH:MM`.

## [1.2.6] - 2026-11-30

### Changed
- Replaced technical `(exclusive)` / `(inclusive)` wording with clearer labels and added direct `data_description` helper text beneath the cutoff field.

## [1.2.5] - 2026-11-30

### Fixed
- Show *None (no consumption data before cutoff)* when no hours exist before the cutoff, and format single-day gaps as a single date instead of repeating the same date.

## [1.2.4] - 2026-11-30

### Fixed
- Deferred `unique_id` registration until entry creation while keeping the immediate `already_configured` check in step 1, preventing stuck `already_in_progress` setup dialogs.

## [1.2.3] - 2026-11-30

### Changed
- Displayed the first consumption date alongside the first cost value in the cutoff step, added a note when both start together, and moved the optional Start date into a collapsible section.
- Generalized the dynamic tariffs note in `README.md`.

## [1.2.2] - 2026-11-29

### Changed
- Renamed the `recalculation_period` diagnostic sensor to **Period to recalculate** (*Zeitraum für Neuberechnung*).

## [1.2.1] - 2026-11-29

### Added
- Diagnostic sensors on the device page showing the configured calculation period and price periods.

## [1.2.0] - 2026-11-29

### Added
- **Edit price period** option in the integration settings.

## [1.1.2] - 2026-11-29

### Changed
- Updated brand icons (`icon.png`, `icon@2x.png`) for electricity, gas, and water.

## [1.1.1] - 2026-11-29

### Changed
- Highlighted support for electricity, gas, and water across `README.md` and the UI.

## [1.1.0] - 2026-11-29

### Added
- Optional **Start** date/time to recalculate and fix specific past date windows while leaving earlier statistics untouched.

## [1.0.6] - 2026-11-29

### Changed
- Renamed integration display name to **Energy Cost Backfill & Fix** and expanded `README.md`.

## [1.0.5] - 2026-11-29

### Added
- Automatic detection and pre-filling of uncovered date gaps in the price period forms.

## [1.0.4] - 2026-11-29

### Added
- **Back to menu (discard changes)** toggle on all options flow subpages.

## [1.0.3] - 2026-11-29

### Added
- German UI and notification localization with English fallback.

## [1.0.2] - 2026-11-29

### Changed
- Clarified the preview notification footer when **Write costs** is blocked due to uncovered hours.

## [1.0.1] - 2026-11-29

### Added
- Safety check refusing to write costs when any hour before the cutoff lacks a configured price period.

## [1.0.0] - 2026-11-29

### Added
- Initial stable release of **Energy Cost Backfill** for Home Assistant: UI config/options flow, dry-run preview (`Calculate preview`), cost backfill (`Write costs`), `energy_cost_backfill.run` action, seamless shifting of later cost rows, and Marketplace/Hassfest validation.
