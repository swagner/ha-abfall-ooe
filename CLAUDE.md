# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Home Assistant custom integration (`custom_components/abfall_ooe`, domain `abfall_ooe`) that scrapes waste pickup dates for Upper Austrian addresses from ooe-umweltverbaende.at (umweltprofis.at until late 2026) and exposes one date sensor per waste type, a "next pickup" sensor and a calendar entity.

## Commands

The Home Assistant test harness imports `fcntl` and does **not** run on Windows. Run tests in WSL (Ubuntu) using the Linux venv at `~/.venvs/abfall_ooe` (Python 3.14, `pytest-homeassistant-custom-component`):

```powershell
wsl.exe -d Ubuntu --cd /mnt/e/dev/HA/abfall_ooe -- /home/simon/.venvs/abfall_ooe/bin/python -m pytest -q -p no:cacheprovider
# single test
wsl.exe -d Ubuntu --cd /mnt/e/dev/HA/abfall_ooe -- /home/simon/.venvs/abfall_ooe/bin/python -m pytest -q -p no:cacheprovider tests/test_sensor.py::test_calendar
```

Call `wsl.exe` from PowerShell, not Git Bash: Git Bash rewrites `/mnt/...` paths and expands `$VARS` before WSL sees them. Use the absolute `/home/simon/...` path: PowerShell expands `~` to the Windows profile. To recreate the venv: `uv venv ~/.venvs/abfall_ooe --python 3.14 && uv pip install --python ~/.venvs/abfall_ooe/bin/python -r requirements_test.txt`, then repeat the install with `-c ~/.venvs/abfall_ooe/lib/python3.14/site-packages/homeassistant/package_constraints.txt`.

Live check against the real website (no Home Assistant needed; arguments are substring matches on the dropdown labels):

```powershell
wsl.exe -d Ubuntu --cd /mnt/e/dev/HA/abfall_ooe -- /home/simon/.venvs/abfall_ooe/bin/python scripts/live_check.py Perg Perg Aisthofen 1 "4-wöchentlich"
```

hassfest (Home Assistant's manifest/translation validator, also run in CI) uses a shallow HA core checkout at `~/.cache/ha-core-2026.10.1` in WSL. Run it from inside that checkout with the venv's `bin` on `PATH` (it needs `ruff`): `python -m script.hassfest --integration-path /mnt/e/dev/HA/abfall_ooe/custom_components/abfall_ooe`.

CI (`.github/workflows/validate.yml`) runs the HACS action (with the `brands` check ignored), hassfest and pytest. GitHub disables the whole workflow, pushes included, after 60 days without repo activity because it has a `schedule` trigger; if no run starts, `gh workflow enable validate.yml`.

`.github/workflows/live.yml` runs `scripts/live_check.py` against the real website every Monday; it fails if a sample address (Perg) has no upcoming dates. It has a `schedule` trigger too, so the same 60-day rule applies.

`requirements_test.txt` pins only the harness, which pins the HA version. The harness doesn't pin HA's own dependencies, so CI installs a second time with the `package_constraints.txt` shipped in the installed `homeassistant` package. Dependabot (`.github/dependabot.yml`) opens grouped monthly PRs for the harness and the GitHub Actions.

## Release / HACS

Published as a HACS custom repository at `swagner/ha-abfall-ooe`. To release, bump `version` in `manifest.json` and publish a GitHub release tagged `v<version>`. `hacs.json` declares the minimum HA version (2025.8, needed for `OptionsFlowWithReload`).

## How the site works (no public API)

ooe-umweltverbaende.at is a TYPO3/Extbase site. `api.py` replays the browser flow:

1. GET the calendar page (`CALENDAR_PAGE`, the Linz-Land page, which works for every district). It contains the `ajax*Url` lookup endpoints as inline JS variables, signed with a `cHash`. They are read from the page at runtime rather than hardcoded.
2. Lookups (`ajaxGetCities`/`Streets`/`HouseNumbers`) take the parent ID as a **POST** field (`tx_ecxumweltprofis_pi2[district|city|street]`) and return JSON `[{"uid", "title"}]`. Districts come from the `#district-selector` dropdown on the page.
3. POST the IDs to the `#choose-location-form` action together with all hidden Extbase fields (`__referrer`, `__trustedProperties`). The location is stored in the **server-side session** (`fe_typo_user` cookie). The response may be `redirect: <url>`, which is followed. Unknown IDs get **HTTP 400** (`AbfallOoeLocationError`). The form is posted to the domain the page was finally served from, because a redirected POST loses its body.
4. GET the calendar again. Rows are parallel `div`s `row1-N` (type name + `waste-type-tNNN` + `interval-type-oNNN` classes), `row2-N` (date `DD.MM.YYYY`) and `row3-N` (interval label).

Consequences:
- Every client needs its **own cookie jar** (`create_client` in `__init__.py`); never use HA's shared session.
- **Interval filtering** (`parser.filter_pickups`): types with several schedules (usually Restabfall: weekly, 2-, 4- or 6-weekly) list a row for every variant. Each type's `#type-selector-tNNN` dropdown says which `oNNN` intervals it offers. Rows are kept only for the user's interval; single-schedule types are left untouched.
- The `oNNN` interval IDs and the city/street/house-number UIDs are database keys that change when the operator imports new data (the address UIDs all did in the 2026 domain move). The entry therefore stores the labels too (`<key>_name`, including `interval_name`). `filter_pickups` falls back to matching the interval by label. If the site rejects the IDs or a fetch returns no pickups, `AbfallOoeCoordinator._async_relocate` looks the address up again by name and updates the entry data and unique ID.
- Linz, Wels and Steyr return streets but no calendar rows. The config flow aborts with `no_pickups`.

## Code layout

- `parser.py`: pure regex parsing, no HA/aiohttp imports (keeps it unit-testable and importable by `scripts/live_check.py`, which loads the package without running `__init__.py`).
- `api.py`: aiohttp client; raises `AbfallOoeConnectionError` / `AbfallOoeParseError`.
- `coordinator.py`: `DataUpdateCoordinator[list[Pickup]]`, refreshed every 12 h; stored in `entry.runtime_data`. The last good calendar is cached **unfiltered** in `.storage/abfall_ooe.<entry_id>`. If a fetch fails or returns no pickups while the cache still has future dates, the cached dates are used, so `last_update_success` stays true; `last_success` tells the real age. It then retries every 3 h and raises the `stale_data` repair issue after 3 days. The interval comes from `entry.options` first (options flow), then `entry.data`. `entry.data` is rewritten at runtime by `_async_relocate`, so don't add a config-entry update listener: it would reload the entry mid-refresh. The options flow is an `OptionsFlowWithReload` instead.
- `__init__.py`: also schedules `async_update_listeners()` at midnight and at the `switch_time` option so the "next" dates roll over without a refetch. Sensors count from `coordinator.first_day()` (tomorrow once `switch_time` has passed); the calendar entity always uses today.
- `sensor.py`: waste-type sensors are created dynamically from the data (unique ID `<entry_id>_<tNNN>`); new types appearing later are added via a coordinator listener.
- `config_flow.py`: steps `user` (district) → `city` → `street` → `house_number` → `interval` (skipped if none). Unique ID is the house-number UID. Entry data stores IDs plus `<key>_name` labels and the available `intervals` map, which the options flow uses.

Translations: `strings.json` is the source; keep `translations/en.json` identical to it and update `translations/de.json` alongside.
