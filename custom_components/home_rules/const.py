from enum import StrEnum
from logging import Logger, getLogger

from homeassistant.const import Platform as Plat

LOGGER: Logger = getLogger(__package__)
DOMAIN = "home_rules"


class ControlMode(StrEnum):
    DISABLED = "disabled"
    MONITOR = "monitor"
    AUTOMATIC = "automatic"


class PowerPolicy(StrEnum):
    SOLAR_ONLY = "solar_only"
    ALLOW_BATTERY_GRID = "allow_battery_grid"


PLATFORMS: list[Plat] = [
    Plat.SWITCH,
    Plat.SELECT,
    Plat.SENSOR,
    Plat.BINARY_SENSOR,
    Plat.BUTTON,
    Plat.NUMBER,
    Plat.TIME,
]

CONF_CLIMATE_ENTITY_ID = "climate_entity_id"
CONF_GENERATION_ENTITY_ID = "generation_entity_id"
CONF_GRID_ENTITY_ID, CONF_TEMPERATURE_ENTITY_ID = "grid_entity_id", "temperature_entity_id"
CONF_HUMIDITY_ENTITY_ID, CONF_GENERATION_COOL_THRESHOLD = "humidity_entity_id", "generation_cool_threshold"
CONF_GENERATION_DRY_THRESHOLD = "generation_dry_threshold"
CONF_DRY_MODE_ENABLED = "dry_mode_enabled"
CONF_POWER_POLICY = "power_policy"
CONF_TEMPERATURE_THRESHOLD = "temperature_threshold"
CONF_GRID_USAGE_DELAY = "grid_usage_delay"
CONF_TEMPERATURE_COOL = "temperature_cool"
CONF_REACTIVATE_DELAY_MINUTES = "reactivate_delay_minutes"
CONF_SOLAR_RUN_ON_MINUTES = "solar_run_on_minutes"
CONF_EVAL_INTERVAL, CONF_AIRCON_TIMER_DURATION = "eval_interval", "aircon_timer_duration"
CONF_NOTIFICATION_SERVICE, CONF_SMOOTHING_WINDOW = "notification_service", "smoothing_window"
CONF_COMFORT_NOTIFICATION_SERVICE = "comfort_notification_service"
CONF_FULL_STATUS_NOTIFICATION_SERVICES = "full_status_notification_services"
CONF_MANUAL_COOLING_BEHAVIOUR = "manual_cooling_behaviour"
CONF_STOP_AT_COMFORT_TEMPERATURE = "stop_at_comfort_temperature"
CONF_AUTOMATIC_TARGET_NOTIFICATIONS = "automatic_target_notifications"
EVENT_MOBILE_APP_ACTION = "mobile_app_notification_action"
ACTION_COMFORT_COOL, ACTION_COMFORT_DISMISS = "home_rules_comfort_cool", "home_rules_comfort_dismiss"
ACTION_TIMER_EXTEND = "home_rules_timer_extend"
NOTIFICATION_TAG_COMFORT = "home_rules_comfort_prompt"
NOTIFICATION_TAG_PENDING, NOTIFICATION_TAG_TIMER = "home_rules_pending_action", "home_rules_aircon_timer"
TIMER_EXTENSION_MINUTES, TIMER_COMPLETION_MINUTES = 15, 5
NOTIFICATION_RECONCILE_MINUTES = 15
CONF_GRID_INVERT = "grid_invert"
CONF_BATTERY_POWER_ENTITY_ID = "battery_power_entity_id"
CONF_BATTERY_SOC_ENTITY_ID = "battery_soc_entity_id"
CONF_BATTERY_INVERT = "battery_invert"
CONF_ONLY_COOL_WHEN_HOME = "only_cool_when_home"
CONF_OCCUPANCY_ENTITY_ID = "occupancy_entity_id"
CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID = "solar_recovery_forecast_config_entry_id"
CONF_SHADE_SECTION = "solar_shading"
CONF_SHADE_MORNING_COVER_ENTITY_ID = "morning_cover_entity_id"
CONF_SHADE_AFTERNOON_COVER_ENTITY_ID = "afternoon_cover_entity_id"
CONF_SHADE_ROOM_IN_USE_ENTITY_ID = "room_in_use_entity_id"
CONF_SHADE_ENABLED = "automatic_sun_shading"
CONF_SHADE_MORNING_AZIMUTH = "morning_shade_azimuth"
CONF_SHADE_AFTERNOON_AZIMUTH = "afternoon_shade_azimuth"
CONF_SHADE_EVENING_AZIMUTH = "evening_shade_azimuth"
CONF_SHADE_OVERLAP_MINUTES = "afternoon_shade_overlap"
SERVICE_APPLY_SHADE = "apply_shade"
HOME_ZONE_ENTITY_ID = "zone.home"
SUN_ENTITY_ID = "sun.sun"
OPTIONAL_ENTITY_KEYS = (CONF_BATTERY_POWER_ENTITY_ID, CONF_BATTERY_SOC_ENTITY_ID, CONF_OCCUPANCY_ENTITY_ID)
SHADE_ENTITY_KEYS = (
    CONF_SHADE_MORNING_COVER_ENTITY_ID,
    CONF_SHADE_AFTERNOON_COVER_ENTITY_ID,
    CONF_SHADE_ROOM_IN_USE_ENTITY_ID,
)
BATTERY_DISCHARGE_TOLERANCE = 100.0
PERSISTED_PARAMETER_KEYS = frozenset(
    {
        CONF_TEMPERATURE_THRESHOLD,
        CONF_TEMPERATURE_COOL,
    }
)

DEFAULT_GENERATION_COOL_THRESHOLD, DEFAULT_GENERATION_DRY_THRESHOLD = 5500.0, 3500.0
MIN_TEMPERATURE, MAX_TEMPERATURE = 16.0, 32.0
DEFAULT_TEMPERATURE_THRESHOLD, DRY_MODE_HUMIDITY_CUTOFF = 24.0, 65.0
DEFAULT_GRID_USAGE_DELAY = 2
DEFAULT_TEMPERATURE_COOL, DEFAULT_EVAL_INTERVAL, DEFAULT_AIRCON_TIMER_DURATION = 22.0, 180, 60
DEFAULT_REACTIVATE_DELAY_MINUTES = 15.0
DEFAULT_OCCUPANCY_CONFIRMATION_MINUTES = 1.0
DEFAULT_SOLAR_RUN_ON_MINUTES = 60
DEFAULT_SMOOTHING_WINDOW = 5
DEFAULT_SHADE_MORNING_AZIMUTH = 87.0
DEFAULT_SHADE_AFTERNOON_AZIMUTH = 315.0
DEFAULT_SHADE_EVENING_AZIMUTH = 264.55
DEFAULT_SHADE_OVERLAP_MINUTES = 30.0
DEFAULT_SHADE_MORNING_ELEVATION = 20.0

MAX_RECENT_EVALUATIONS, STORAGE_VERSION = 50, 1
EVENT_EVALUATION = "home_rules_evaluation"
DEHUMIDIFIER_TANK_ENTITY_ID = "binary_sensor.dehumidifier_tank_full"
ISSUE_DEHUMIDIFIER_TANK_FULL = "dehumidifier_tank_full"
ISSUE_RUNTIME, ISSUE_ENTITY_MISSING, ISSUE_ENTITY_UNAVAILABLE = "runtime_error", "entity_missing", "entity_unavailable"
ISSUE_INVALID_UNIT, ISSUE_NOTIFICATION_SERVICE = "invalid_unit", "notification_service"
