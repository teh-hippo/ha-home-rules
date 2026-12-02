# Copilot instructions for this repository

## Build, test, and lint commands

- Install/update dev dependencies: `uv sync --group dev`
- Full local preflight (mirrors CI lint/mypy/pytest+coverage): `bash scripts/check.sh`
- Lint only:
  - `uv run ruff check .`
  - `uv run ruff format --check .`
- Type-check only: `uv run mypy custom_components/home_rules tests`
- Test suite with coverage gate:
  - `uv run coverage run -m pytest tests/ -v --tb=short`
  - `uv run coverage report --include="custom_components/home_rules/*" --fail-under=80`
- Run a single test reliably from the full tests root:
  - `uv run pytest tests/ -k test_adjust_disabled_state -v --tb=short`

## High-level architecture

- **Home Assistant entry lifecycle** is in `custom_components/home_rules/__init__.py`:
  - `async_setup_entry` creates `HomeRulesCoordinator`, runs `async_config_entry_first_refresh()` (which executes `_async_setup()`), installs live state subscriptions after first refresh succeeds, stores the coordinator in `entry.runtime_data`, and forwards setup for all platforms.
  - `async_unload_entry` unloads platforms and calls `coordinator.async_quiesce_and_flush()` to unsubscribe listeners, shut down coordinator polling, and flush pending delayed storage saves.
- **Configuration flow and options** are in `custom_components/home_rules/config_flow.py`:
  - Initial setup is multi-step (`user -> solar -> comfort`).
  - `HomeRulesOptionsFlow` subclasses `OptionsFlowWithReload`, owns thresholds, delays, the direct Live Activity recipient list, aircon timer duration, and solar shading entities (`room_in_use_entity_id` accepts `binary_sensor`/`input_boolean`).
  - Entity selectors exclude Home Rules' own entities via `entity_registry`, and server-side validation resolves registry UUIDs, rejects own entities, and validates domains and power/`%` units.
- **Decision engine split**:
  - `custom_components/home_rules/rules.py` and `shade_rules.py` are pure policy engines with no Home Assistant I/O.
  - `custom_components/home_rules/coordinator.py` orchestrates lifecycle (`_async_setup`, `async_subscribe`, `async_quiesce_and_flush`), serialized evaluation, `Context`-tagged service calls, exact UTC timers (`aircon-timer`, `pending-action`), `zone.persons` arrival confirmation, delayed persistence (`Store.async_delay_save`), and non-churning repair issues.
  - `custom_components/home_rules/home_input.py` owns entity reads, availability fallbacks, unit normalization, time-weighted solar smoothing (keeping raw PV for `have_solar`), single occupancy parsing, and solar forecast enrichment.
  - `custom_components/home_rules/shade_controller.py` owns `sun.sun` shade evaluation, `astral` time-to-azimuth UI conversion, cover reconciliation, manual overrides, `binary_sensor` room-in-use deferral, and shade persistence.
  - `custom_components/home_rules/notification_controller.py` owns the single per-recipient Live Activity projector, tri-state `mobile_app` support/token adapter, dismissal state, and notification persistence.
- **Entity model**:
  - All entity descriptions and implementations live in `custom_components/home_rules/entities.py` using native HA entity IDs (no forced `_ENTITY_IDS`), `SensorDeviceClass.ENUM` (`mode`, `adjustment`, `shade_phase`) with translated states, `SensorDeviceClass.TIMESTAMP` (`timer_finishes_at`), and `HomeRulesDecisionSensor` with `_unrecorded_attributes = frozenset({MATCH_ALL})`.
  - Platform files (`sensor.py`, `switch.py`, etc.) are thin re-export shims that delegate setup to `entities.py`.
  - Full evaluation history is exposed via `diagnostics.py` rather than Recorder-logged entity attributes.
- **State persistence and timer model**:
  - Coordinator persists controls/session/history/parameter overrides via `homeassistant.helpers.storage.Store` (`async_delay_save` for routine updates, immediate `async_save` for pre-I/O checkpoints/rollbacks and unload flush).
  - Timer is integration-owned (`_aircon_timer_finishes_at`) with an exact UTC expiry callback and no `timer.*` helper entity required.

## Key conventions specific to this codebase

- **No migrations (direct cut-over):** This integration is exclusively for personal use and always assumes direct cut-over.  Do not add or keep config entry, entity registry, or storage migrations, legacy fallbacks, or retired-key cleanup shims.
- Prefer root-cause refactors over band-aid fixes. Do not patch a single function in isolation when the behavior spans config flow, coordinator, rules, entities, diagnostics, translations, and tests.
- Review changes holistically across lifecycle paths (startup refresh, poll evaluations, manual evaluate button, timer expiry callbacks, and options reload) before finalizing.
- Keep all Python Ruff-formatted and remove obsolete compatibility or migration shims rather than preserving them.
- Keep entity display metadata translation-driven:
  - Use `translation_key` in entity descriptions.
  - Do not hardcode names/icons in descriptions; icons come from `icons.json`, strings from `strings.json`/`translations/en.json`.
- Keep generation thresholds (`generation_cool_threshold`, `generation_dry_threshold`) as **options-only** values; number entities expose temperature thresholds and afternoon shade overlap.
- Manifest classification is enforced by tests: `integration_type` must stay `"service"` and `iot_class` must stay `"calculated"` (`tests/test_manifest.py`).
- Startup and runtime error handling has test-backed expectations:
  - Missing/unavailable required entities during first refresh should trigger setup retry behavior (not noisy runtime issues).
  - Runtime evaluation failures should create repair issues and raise `UpdateFailed`.
- Tests use Home Assistant's supported `pytest-homeassistant` package:
  - Imports are commonly inside test functions; follow this pattern when adding tests.
  - Reuse fixtures from `tests/conftest.py` (`coord_factory`, `mock_entry`, `loaded_entry`) instead of re-creating setup boilerplate.
- Releases are commit-message driven:
  - `release.yml` runs semantic-release after successful `Validate` on `master`.
  - Use Conventional Commit types recognized in `pyproject.toml` (`fix`, `feat`, `perf`, `docs`, `test`, etc.).
