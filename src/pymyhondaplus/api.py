"""
Unofficial Honda Connect Europe API client.

Tested on Honda e. Should work with other Honda Connect Europe vehicles
(e:Ny1, ZR-V, CR-V, Civic, HR-V, Jazz 2020+) but these are untested.
"""

import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import requests
from urllib3.util.retry import Retry

from .http import DEFAULT_REQUEST_TIMEOUT, TimeoutAdapter

if TYPE_CHECKING:
    from .storage import SecretStorage

logger = logging.getLogger(__name__)

API_BASE = "https://mobile-api.connected.honda-eu.com"

DEFAULT_HEADERS = {
    "user-agent": "okhttp/4.12.0",
    "accept-encoding": "gzip",
    "x-app-device-os": "android",
    "x-app-device-osversion": "26",
    "x-app-device-model": "HomeAssistant",
}

DEFAULT_TOKEN_FILE = Path(os.environ.get(
    "HONDA_TOKEN_FILE",
    Path.home() / ".honda_tokens.json",
))


def _safe_float(value, default: float = 0.0) -> float:
    """Convert a numeric-looking value to float, returning default on bad input."""
    try:
        if isinstance(value, str):
            value = value.strip()
        return float(value)
    except (ValueError, TypeError):
        return default


def _check_temperature_value(temperature: float) -> None:
    """Raise ValueError unless temperature is a finite number."""
    if (
        isinstance(temperature, bool)
        or not isinstance(temperature, (int, float))
        or not math.isfinite(temperature)
    ):
        raise ValueError("temperature must be a number")


def _safe_optional_float(value) -> float | None:
    """Return value as a finite float, or None when it's missing or non-numeric."""
    if isinstance(value, bool):
        return None
    number = _safe_float(value, math.nan)
    return number if math.isfinite(number) else None


def _safe_positive_float(value) -> float | None:
    """Return value as a finite float above zero, or None when it isn't one."""
    if isinstance(value, bool):
        return None
    number = _safe_float(value, math.nan)
    return number if math.isfinite(number) and number > 0 else None


def _safe_int(value, default: int = 0) -> int:
    """Convert a numeric-looking value to int, tolerating float-like strings."""
    return int(_safe_float(value, float(default)))


def _require_command_id(command_id: str) -> str:
    """Return command_id, or raise when Honda accepted a request without one.

    Climate settings and schedule return "" only when there's nothing to
    send, so a sent request must never return "".
    """
    if not command_id:
        raise HondaAPIError(200, "Honda accepted the request but returned no command ID")
    return command_id


def _safe_optional_int(value) -> int | None:
    """Return value as an int, or None when it's missing or non-numeric."""
    if isinstance(value, bool):
        return None
    number = _safe_float(value, math.nan)
    return int(number) if math.isfinite(number) else None


def _format_hhmm(raw: str) -> str:
    """Format an HHMM-ish string as HH:MM, falling back to 00:00."""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) < 4:
        digits = digits.zfill(4)
    return f"{digits[:2]}:{digits[2:4]}"


def _dms_to_decimal(dms: str) -> float:
    """Convert a DMS-with-commas string (e.g. '43,33,11.902') to decimal degrees."""
    if not dms:
        return 0.0
    try:
        parts = dms.split(",")
        if len(parts) != 3:
            return float(dms)
        deg, minutes, seconds = parts
        sign = -1 if deg.startswith("-") else 1
        return sign * (abs(float(deg)) + float(minutes) / 60 + float(seconds) / 3600)
    except (ValueError, IndexError):
        return 0.0


# Climate values the dashboard reports, read the way the My Honda+ app reads
# them: an exact lookup, so any other value means "not reported".
_CLIMATE_PRESETS = {"cool": "cooler", "normal": "normal", "warm": "hotter"}
_MAX_CLIMATE_TEMPERATURE_VALUES = 1000
_CLIMATE_PRESET_CODES = {"cooler": "05", "normal": "04", "hotter": "03"}
# -1 stands for "not specified", as in the app.
_CLIMATE_DURATIONS = {"10": 10, "20": 20, "30": 30, "not specified": -1}
_CLIMATE_TOTAL_TIMES = {"not specified": -1, "10": 10, "20": 20}
_CLIMATE_EXTENSION_STATES = ("enabled", "disabled", "unsupported")
# Seconds a successful start or stop overrides the reported running state on
# vehicles with the remote_engine capability.
_CLIMATE_FLAG_SECONDS = {"climateStart": 20, "climateStop": 30}
# Day numbers the app uses for climate schedules, Sunday first.
_SCHEDULE_DAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
_SCHEDULE_MIN_GAP_MINUTES = 40


def _lookup_key(value) -> str | None:
    """Return value as an object key the way JavaScript converts it, or None."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _js_truthy(value) -> bool:
    """Return whether value is truthy in JavaScript terms."""
    if value is None or value == "":
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0 and not math.isnan(value)
    return bool(value)


def _normalize_climate_temp(raw) -> str:
    """Return the climate preset (cooler, normal, hotter) or "unknown".

    Only "cool", "normal" and "warm" are presets. Vehicles with numeric
    climate control report a step code in acTempVal, so they get "unknown";
    EVStatus exposes their setpoint in degrees as climate_target_temp.
    """
    return _CLIMATE_PRESETS.get(_lookup_key(raw) or "", "unknown")


def _parse_climate_duration(raw) -> int | None:
    """Return 10, 20, 30, -1 for "not specified", or None when there's none."""
    return _CLIMATE_DURATIONS.get(_lookup_key(raw) or "")


def _parse_climate_total_time(raw) -> int | None:
    """Return 10, 20, -1 for "not specified", or None for anything else."""
    if not isinstance(raw, str):
        return None
    return _CLIMATE_TOTAL_TIMES.get(raw.lower())


def _js_parse_int(text: str) -> int | None:
    """Parse a leading integer like JavaScript's parseInt, or return None."""
    text = text.lstrip()
    sign = 1
    if text[:1] in ("+", "-"):
        sign = -1 if text[0] == "-" else 1
        text = text[1:]
    digits = ""
    for ch in text:
        if ch not in "0123456789":
            break
        digits += ch
    return sign * int(digits) if digits else None


# Raw API chargeStatus values -> canonical enum values exposed on EVStatus.
# Downstream consumers (e.g. the Home Assistant integration) declare ENUM
# sensors against the canonical set, so unexpected raw values collapse to
# "unknown" rather than leaking through.
_CHARGE_STATUS_MAP = {
    "running": "charging",
    "stopped": "stopped",
    "unavailable": "unknown",
    "unknown": "unknown",
}


_DISTANCE_UNIT_MAP = {
    "km": "km",
    "kms": "km",
    "kilometer": "km",
    "kilometers": "km",
    "kilometre": "km",
    "kilometres": "km",
    "mi": "miles",
    "mile": "miles",
    "miles": "miles",
}


def _normalize_distance_unit(raw: str | None, default: str = "km") -> str:
    """Normalize Honda's distance unit aliases to a canonical form.

    Honda returns "mile" (singular) for UK accounts; we canonicalize to
    "miles" so downstream consumers can pick a single shape.
    """
    if not isinstance(raw, str):
        return default
    return _DISTANCE_UNIT_MAP.get(raw.strip().lower(), default)


_SPEED_UNIT_ALIASES = {
    "kph": "km/h",
    "kmh": "km/h",
    "kmph": "km/h",
    "mph": "miles/h",
}


def _normalize_speed_unit(raw: str, distance_unit: str) -> str:
    """Normalize Honda's speed unit aliases to "<distance>/h".

    Honda only ships per-hour speeds. The dashboard uses "km/h" or
    "mile/h"; the car-location endpoint uses "kph"; locale-specific
    aliases like "mph" / "kmh" / "mi/h" may also surface. Everything
    collapses to a canonical "<distance>/h".
    """
    if isinstance(raw, str) and raw.strip():
        normalized = raw.strip().lower()
        if normalized in _SPEED_UNIT_ALIASES:
            return _SPEED_UNIT_ALIASES[normalized]
        head = normalized.split("/", 1)[0]
        unit = _normalize_distance_unit(head, default="")
        if unit:
            return f"{unit}/h"
    return f"{distance_unit}/h"


def consumption_unit_for(fuel_type: str, distance_unit: str) -> str:
    """Return the canonical consumption unit for a vehicle.

    Honda reports per-trip consumption in whatever unit matches the
    account's locale: L/100km or kWh/100km for metric, mpg or mi/kWh
    for imperial. The CLI and library agree on a single mapping here.
    """
    is_imperial = _normalize_distance_unit(distance_unit) == "miles"
    if fuel_type == "E":
        return "mi/kWh" if is_imperial else "kWh/100km"
    return "mpg" if is_imperial else "L/100km"


def _normalize_charge_status(raw) -> str:
    """Normalize a raw chargeStatus API value to a canonical enum value."""
    if not isinstance(raw, str):
        if raw is not None:
            logger.warning(
                "Unexpected chargeStatus type %s (%r); treating as unknown",
                type(raw).__name__, raw,
            )
        return "unknown"
    key = raw.strip().lower()
    if key in _CHARGE_STATUS_MAP:
        return _CHARGE_STATUS_MAP[key]
    logger.warning("Unexpected chargeStatus value %r; treating as unknown", raw)
    return "unknown"


@dataclass
class AuthTokens:
    access_token: str = ""
    refresh_token: str = ""
    expires_at: float = 0
    personal_id: str = ""
    user_id: str = ""
    vehicles: list = field(default_factory=list)  # list[Vehicle]
    # Per-VIN climate state kept between sessions, as the app keeps it:
    # {"last_temperature": float, "flags": {"climateStart": ts, "climateStop": ts}}
    climate: dict = field(default_factory=dict)

    @property
    def default_vin(self) -> str:
        """Return the VIN if exactly one vehicle is stored, else empty string."""
        return self.vehicles[0]["vin"] if len(self.vehicles) == 1 else ""

    def resolve_vin(self, identifier: str) -> str:
        """Resolve a VIN, nickname, or plate to a VIN. Returns empty string if no match."""
        id_lower = identifier.lower()
        for v in self.vehicles:
            if v["vin"].lower() == id_lower:
                return v["vin"]
            if v.get("name", "").lower() == id_lower:
                return v["vin"]
            if v.get("plate", "").lower() == id_lower:
                return v["vin"]
        return ""

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at - 60  # 1 min buffer

    def to_dict(self) -> dict:
        """Serialize to a dict for storage."""
        data = {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "personal_id": self.personal_id,
            "user_id": self.user_id,
        }
        if self.vehicles:
            data["vehicles"] = [
                v.to_dict() if isinstance(v, Vehicle) else v
                for v in self.vehicles
            ]
        if self.climate:
            data["climate"] = json.loads(json.dumps(self.climate))
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "AuthTokens":
        """Deserialize from a dict."""
        fields = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        if "vehicles" in fields:
            fields["vehicles"] = [
                Vehicle.from_dict(v) if isinstance(v, dict) else v
                for v in fields["vehicles"]
            ]
        if not isinstance(fields.get("climate", {}), dict):
            fields["climate"] = {}
        return cls(**fields)


@dataclass
class CommandResult:
    """Parsed result of an async command poll."""
    complete: bool
    status: str  # "pending", "success", or server-provided status
    timed_out: bool = False
    reason: str | None = None
    command_id: str = ""
    feature: str = ""
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_poll(cls, status_code: int, data: dict) -> "CommandResult":
        if status_code != 200:
            return cls(complete=False, status="pending", raw=data)
        output = data.get("output") or {}
        return cls(
            complete=True,
            status=output.get("RequestStatus", "unknown"),
            timed_out=output.get("functionTimedOut", False),
            reason=output.get("StatusReason"),
            command_id=output.get("RequestId", ""),
            feature=output.get("NotificationFeature", ""),
            raw=data,
        )

    @classmethod
    def pending_timeout(cls) -> "CommandResult":
        return cls(complete=False, status="pending", timed_out=True)

    @property
    def success(self) -> bool:
        return self.complete and self.status == "success" and not self.timed_out


@dataclass
class CarLocation:
    """Fresh car location from a ``/tsp/car-location`` command result.

    The endpoint wakes the TCU and returns the location *only* via the
    async-command-status response — it does not update
    ``/tsp/dashboard-latest``. Use :meth:`from_command_result` to extract
    typed location data from a :meth:`HondaAPI.wait_for_command` result.
    """
    latitude: float = 0.0
    longitude: float = 0.0
    timestamp: str = ""
    speed: float = 0.0
    speed_unit: str = "km/h"
    course_heading: float = 0.0
    ignition: str = ""

    @classmethod
    def from_command_result(cls, result: CommandResult) -> "CarLocation | None":
        output = (result.raw or {}).get("output") or {}
        content = output.get("Content")
        if content is None:
            return None
        try:
            data = json.loads(content) if isinstance(content, str) else content
        except (json.JSONDecodeError, TypeError):
            return None
        gps = (data or {}).get("gpsData") or {}
        coord = gps.get("coordinate") or {}
        velocity = gps.get("velocity") or {}
        # Coordinates from this endpoint come as integer milliarcseconds.
        speed_unit = _normalize_speed_unit(velocity.get("unit", "kph"), "km")
        # Normalize ignition: API returns "ignitionOn" / "ignitionOff" here,
        # but the dashboard's igStatus field uses "ON" / "OFF". Collapse to a
        # canonical lowercase "on" / "off" so downstream display logic can
        # translate via existing keys.
        ignition_raw = str(data.get("ignition", "")).lower()
        if ignition_raw.endswith("on"):
            ignition = "on"
        elif ignition_raw.endswith("off"):
            ignition = "off"
        elif ignition_raw:
            ignition = ignition_raw
        else:
            ignition = "unknown"
        return cls(
            latitude=float(coord.get("latitude", 0)) / 3_600_000,
            longitude=float(coord.get("longitude", 0)) / 3_600_000,
            timestamp=gps.get("dtTime", ""),
            speed=float(velocity.get("value", 0)),
            speed_unit=speed_unit,
            course_heading=float(gps.get("courseHeading", 0)),
            ignition=ignition,
        )


class VehicleCapabilities:
    """Feature capabilities reported by the Honda API for a vehicle.

    Every capability Honda returns (active or not) is preserved in ``raw``.
    Known capabilities are also exposed as boolean attributes for ergonomic
    access — ``caps.remote_lock`` is equivalent to checking
    ``caps.raw["telematicsRemoteLockUnlock"]["featureStatus"] == "active"``.
    Future flags Honda adds stay accessible via ``caps.raw`` without a
    library update; add an entry to ``_CAPABILITY_FIELD_TO_API_KEY`` when
    a new Python attribute name is desired for a known API key.

    Construction forms:
    - ``VehicleCapabilities(raw=cap_map)`` — pass the API dict directly.
    - ``VehicleCapabilities(remote_lock=True, digital_key=True)`` — set
      individual flags by Python attribute name (useful in tests).
    - Both combined.
    """

    __slots__ = ("raw",)

    def __init__(self, raw: dict | None = None, **flags: bool) -> None:
        self.raw = {} if raw is None else dict(raw)
        for field_name, value in flags.items():
            api_key = _CAPABILITY_FIELD_TO_API_KEY.get(field_name)
            if api_key is None:
                raise TypeError(
                    f"VehicleCapabilities got an unknown capability flag: "
                    f"{field_name!r}"
                )
            self.raw[api_key] = {
                "featureStatus": "active" if value else "notSupported"
            }

    def __repr__(self) -> str:
        return f"VehicleCapabilities({len(self.raw)} flags)"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, VehicleCapabilities):
            return NotImplemented
        return self.raw == other.raw

    def __getattr__(self, name: str) -> bool:
        # __getattr__ is only called after normal attribute lookup fails,
        # so ``raw`` (a real attribute) never routes here. Known field
        # names resolve to a boolean derived from ``raw``; unknown names
        # raise AttributeError so ``hasattr`` / ``getattr(..., default)``
        # behave predictably for callers.
        if name.startswith("_"):
            raise AttributeError(name)
        api_key = _CAPABILITY_FIELD_TO_API_KEY.get(name)
        if api_key is None:
            raise AttributeError(
                f"{type(self).__name__!r} object has no attribute {name!r}"
            )
        entry = self.raw.get(api_key, {})
        return isinstance(entry, dict) and entry.get("featureStatus") == "active"

    @classmethod
    def from_api(cls, cap_map: dict) -> "VehicleCapabilities":
        """Parse the vehicleCapability map from the API."""
        return cls(raw=cap_map.get("capabilities", {}))

    def to_dict(self) -> dict:
        # Keep per-field booleans alongside ``raw`` for forward/backward
        # compatibility with token caches read by other library versions.
        data: dict = {"raw": self.raw}
        for field_name in _CAPABILITY_FIELD_TO_API_KEY:
            data[field_name] = getattr(self, field_name)
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "VehicleCapabilities":
        if not data:
            return cls()
        raw = data.get("raw")
        if raw:
            return cls(raw=raw)
        # Tokens serialized by pymyhondaplus <= 5.8.0 shipped per-field
        # booleans without raw. Synthesize a minimal raw dict so known
        # active capabilities survive the upgrade; a subsequent
        # ``pymyhondaplus list`` call refreshes the cache with a full raw.
        synthesized = {
            api_key: {"featureStatus": "active"}
            for field_name, api_key in _CAPABILITY_FIELD_TO_API_KEY.items()
            if data.get(field_name)
        }
        return cls(raw=synthesized)

    def active_api_keys(self) -> list[str]:
        """Return sorted Honda API keys for capabilities reported as active."""
        return sorted(
            api_key for api_key, entry in self.raw.items()
            if isinstance(entry, dict) and entry.get("featureStatus") == "active"
        )

    def not_supported_api_keys(self) -> list[str]:
        """Return sorted Honda API keys for capabilities reported as notSupported."""
        return sorted(
            api_key for api_key, entry in self.raw.items()
            if isinstance(entry, dict) and entry.get("featureStatus") == "notSupported"
        )


# Registry of Python attribute names → Honda camelCase API keys for known
# capabilities. Not authoritative over what Honda returns — ``raw`` is the
# single source of truth for that. This map exists so ``caps.remote_lock``
# is a valid attribute access and so tokens serialized by versions that
# didn't persist ``raw`` can still be deserialized into a usable form.
_CAPABILITY_FIELD_TO_API_KEY = {
    "remote_lock": "telematicsRemoteLockUnlock",
    "remote_climate": "telematicsRemoteClimate",
    "remote_charge": "telematicsRemoteCharge",
    "remote_horn": "telematicsRemoteHorn",
    "digital_key": "digitalKey",
    "charge_schedule": "telematicsRemoteChargeSchedule",
    "climate_schedule": "telematicsRemoteClimateSchedule",
    "max_charge": "telematicsMaxChargeSettings",
    "car_finder": "telematicsRemoteCarFinder",
    "journey_history": "telematicsJourneyHistory",
    "send_poi": "telematicsSendPoi",
    "geo_fence": "telematicsGeoFence",
    "specific_temperature": "useSpecificTemperatureControl",
    "climate_adjusted_range": "useClimateAdjustedRange",
    "display_phev_range": "displayPhevRange",
    "smart_charge": "smartCharge",
    "remote_engine": "telematicsUseRemoteEngineApi",
    "care_assistance": "telematicsCareAssistance",
    "digital_key_lock_unlock": "digitalKeyLockUnlock",
    "digital_key_open_charge_lid": "digitalKeyOpenChargeLid",
    "digital_key_close_power_windows": "digitalKeyClosePowerWindows",
    "digital_key_open_power_windows": "digitalKeyOpenPowerWindows",
    "digital_key_stop_power_windows": "digitalKeyStopPowerWindows",
    "digital_key_power_on_guidance": "digitalKeyPowerOnGuidance",
    "digital_key_power_on_guidance_manual": "digitalKeyPowerOnGuidanceManual",
    "digital_key_start_authentication": "digitalKeyStartAuthentication",
    "digital_key_leave_notifications": "digitalKeyLeaveNotifications",
    "suppress_lid_open_warning": "suppressLidOpenWarning",
    "hide_open_charge_lid_button": "hideOpenChargeLidButton",
    "telematics": "telematics",
    "hpa": "hpa",
}


@dataclass
class SubscriptionService:
    """A service included in a subscription package."""
    code: str = ""
    description: str = ""

    def to_dict(self) -> dict:
        return {"code": self.code, "description": self.description}

    @classmethod
    def from_dict(cls, data: dict) -> "SubscriptionService":
        return cls(code=data.get("code", ""), description=data.get("description", ""))


@dataclass
class Subscription:
    """Subscription package info for a vehicle."""
    package_name: str = ""
    status: str = ""
    package_type: str = ""
    price: float = 0.0
    currency: str = ""
    payment_term: str = ""
    term: int = 0
    trial_term: int = 0
    renewal: bool = False
    start_date: str = ""
    end_date: str = ""
    next_payment_date: str = ""
    services: list[SubscriptionService] = field(default_factory=list)

    @classmethod
    def from_api(cls, packages: list) -> "Subscription | None":
        """Parse the first active packageInfo entry."""
        if not packages:
            return None
        p = packages[0]
        services = [
            SubscriptionService(code=s.get("code", ""), description=s.get("description", ""))
            for s in p.get("services", [])
        ]
        return cls(
            package_name=p.get("description", ""),
            status=p.get("billStatus", ""),
            package_type=p.get("packageType", ""),
            price=float(p.get("price", 0)),
            currency=p.get("currency1", ""),
            payment_term=p.get("paymentTerm", ""),
            term=int(p.get("term", 0)),
            trial_term=int(p.get("trialTerm", 0)),
            renewal=p.get("renewal", False),
            start_date=p.get("startDate", "").split("T")[0] if p.get("startDate") else "",
            end_date=p.get("endDate", "").split("T")[0] if p.get("endDate") else "",
            next_payment_date=p.get("nextPaymentDate", "").split("T")[0] if p.get("nextPaymentDate") else "",
            services=services,
        )

    def to_dict(self) -> dict:
        d: dict = {
            "package_name": self.package_name,
            "status": self.status,
            "package_type": self.package_type,
            "price": self.price,
            "currency": self.currency,
            "payment_term": self.payment_term,
            "term": self.term,
            "trial_term": self.trial_term,
            "renewal": self.renewal,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "next_payment_date": self.next_payment_date,
            "services": [s.to_dict() for s in self.services],
        }
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "Subscription":
        if not data:
            return cls()
        services = [SubscriptionService.from_dict(s) for s in data.get("services", [])]
        fields = {k: v for k, v in data.items() if k in cls.__dataclass_fields__ and k != "services"}
        return cls(**fields, services=services)


@dataclass
class UIConfiguration:
    """UI display hints from Honda for a vehicle."""
    hide_window_status: bool = False
    hide_rear_door_status: bool = False
    hide_internal_temperature: bool = False
    hide_climate_settings: bool = False
    show_plugin_warning_climate_schedule: bool = False
    climate_temp_min: float | None = None
    climate_temp_max: float | None = None
    climate_temp_step: float | None = None
    climate_temp_default: float | None = None

    def climate_temperature_values(self) -> list[float]:
        """Return the temperatures the app offers for this vehicle.

        The list starts at the minimum and adds the step while the value
        doesn't exceed the maximum, so the maximum is included only if the
        steps reach it. A limit the vehicle doesn't report counts as 0, and a
        step of 0, or one that would give more than 1000 values, gives only
        the minimum.
        """
        low = self.climate_temp_min or 0.0
        high = self.climate_temp_max or 0.0
        step = self.climate_temp_step or 0.0
        # A step that can't advance, or would give an absurd number of
        # values, counts as 0 instead of looping without end.
        if step <= 0 or (high - low) / step > _MAX_CLIMATE_TEMPERATURE_VALUES:
            return [low]
        values = []
        value = low
        while value <= high:
            values.append(value)
            value += step
        return values

    def climate_temperature_limit(self, temperature: float) -> str | None:
        """Return "low" or "high" where the app shows "Lo" or "Hi" instead of a value.

        The app labels a temperature at or below the minimum "Lo", and one at
        or above the maximum "Hi". A limit the vehicle doesn't report, or
        reports as 0, isn't checked; the minimum is checked first.
        """
        if self.climate_temp_min and temperature <= self.climate_temp_min:
            return "low"
        if self.climate_temp_max and temperature >= self.climate_temp_max:
            return "high"
        return None

    def validate_climate_temperature(self, temperature: float) -> None:
        """Raise ValueError unless temperature is one of climate_temperature_values()."""
        _check_temperature_value(temperature)
        values = self.climate_temperature_values()
        # Repeated float additions drift for steps such as 0.1, so allow a
        # rounding error instead of comparing exactly.
        if not any(abs(temperature - value) < 1e-9 for value in values):
            low = self.climate_temp_min or 0.0
            high = self.climate_temp_max or 0.0
            step = self.climate_temp_step or 0.0
            raise ValueError(
                f"temperature must be {low} plus a multiple of {step}, "
                f"up to {high}"
            )

    @classmethod
    def from_api(cls, cfg: dict) -> "UIConfiguration":
        temp_range = cfg.get("airConditioningTemperature")
        if not isinstance(temp_range, dict):
            temp_range = {}
        return cls(
            hide_window_status=cfg.get("hideWindowStatus", False),
            hide_rear_door_status=cfg.get("hideRearDoorStatus", False),
            hide_internal_temperature=cfg.get("shouldHideInternalTemperature", False),
            hide_climate_settings=cfg.get("shouldHideClimateSettingsButton", False),
            show_plugin_warning_climate_schedule=cfg.get("shouldDisplayPluginWarningForClimateSchedule", False),
            climate_temp_min=_safe_positive_float(temp_range.get("minimum")),
            climate_temp_max=_safe_positive_float(temp_range.get("maximum")),
            climate_temp_step=_safe_positive_float(temp_range.get("step")),
            climate_temp_default=_safe_positive_float(temp_range.get("defaultValue")),
        )

    def to_dict(self) -> dict:
        return {
            "hide_window_status": self.hide_window_status,
            "hide_rear_door_status": self.hide_rear_door_status,
            "hide_internal_temperature": self.hide_internal_temperature,
            "hide_climate_settings": self.hide_climate_settings,
            "show_plugin_warning_climate_schedule": self.show_plugin_warning_climate_schedule,
            "climate_temp_min": self.climate_temp_min,
            "climate_temp_max": self.climate_temp_max,
            "climate_temp_step": self.climate_temp_step,
            "climate_temp_default": self.climate_temp_default,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "UIConfiguration":
        if not data:
            return cls()
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class UserProfile:
    """User profile from the Honda account."""
    first_name: str = ""
    last_name: str = ""
    title: str = ""
    email: str = ""
    phone_number: str = ""
    city: str = ""
    state: str = ""
    postal_code: str = ""
    postal_address: str = ""
    country: str = ""
    pref_language: str = ""
    pref_notification_setting: str = ""
    pref_notification_channels: list[str] = field(default_factory=list)
    subs_expiry: bool = False

    @classmethod
    def from_api(cls, data: dict) -> "UserProfile":
        return cls(
            first_name=data.get("firstName", ""),
            last_name=data.get("lastName", ""),
            title=data.get("title", ""),
            email=data.get("email", ""),
            phone_number=data.get("phoneNumber", ""),
            city=data.get("city", ""),
            state=data.get("state", ""),
            postal_code=data.get("postalCode", ""),
            postal_address=data.get("postalAddress", ""),
            country=data.get("country", ""),
            pref_language=data.get("prefLanguage", ""),
            pref_notification_setting=data.get("prefNotificationSetting", ""),
            pref_notification_channels=data.get("prefNotificationChannel", []),
            subs_expiry=data.get("subsExpiry", False),
        )


@dataclass
class Geofence:
    """Geofence configuration for a vehicle."""
    active: bool = False
    name: str = ""
    latitude: float = 0.0
    longitude: float = 0.0
    radius: float = 0.0
    schedule_type: str = ""
    processing: bool = False
    waiting_activate: bool = False
    waiting_deactivate: bool = False
    activate_status: str = ""
    deactivate_status: str = ""

    @classmethod
    def from_api(cls, data: dict) -> "Geofence | None":
        """Parse geofence config. Returns None if no geofence is set."""
        if data.get("activationEnable") == "disabled":
            return None
        setup = data.get("geoFenceSetup", {})
        coord = setup.get("gpsDetails", {}).get("coordinate", {})
        return cls(
            active=data.get("activationSetup") == "active",
            name=data.get("nickName", ""),
            latitude=coord.get("latitude", 0) / 3_600_000,
            longitude=coord.get("longitude", 0) / 3_600_000,
            radius=float(setup.get("radius", {}).get("value", 0)),
            schedule_type=data.get("schedule", {}).get("type", ""),
            processing=data.get("isCommandProcessing", False),
            waiting_activate=data.get("isWaitingForActivate", False),
            waiting_deactivate=data.get("isWaitingForDeactivate", False),
            activate_status=data.get("activateAsyncCommandStatus", ""),
            deactivate_status=data.get("deactivateAsyncCommandStatus", ""),
        )


@dataclass
class Vehicle:
    """A vehicle from the Honda account."""
    vin: str = ""
    name: str = ""
    plate: str = ""
    role: str = ""
    fuel_type: str = ""
    model_name: str = ""
    grade: str = ""
    model_year: str = ""
    category_code: str = ""
    registration_date: str = ""
    production_date: str = ""
    doors: int = 0
    transmission: str = ""
    weight: float = 0.0
    country_code: str = ""
    image_front: str = ""
    image_side: str = ""
    capabilities: VehicleCapabilities = field(default_factory=VehicleCapabilities)
    ui_config: UIConfiguration = field(default_factory=UIConfiguration)
    subscription: Subscription | None = None

    def __getitem__(self, key: str):
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key) from None

    def get(self, key: str, default=None):
        return getattr(self, key, default)

    def __contains__(self, key: str) -> bool:
        return hasattr(self, key)

    @classmethod
    def from_api(cls, v: dict) -> "Vehicle":
        """Build a Vehicle from a vehiclesInfo entry."""
        ui_config = v.get("vehicleUIConfiguration", {})
        cap_map = v.get("vehicleCapability", {})
        prod = v.get("dateProduction", "")
        if prod and "T" in prod:
            prod = prod.split("T")[0]
        return cls(
            vin=v.get("vin", ""),
            name=v.get("vehicleNickName", ""),
            plate=v.get("vehicleRegNumber", ""),
            role=v.get("role", ""),
            fuel_type=v.get("fuelType", ""),
            model_name=ui_config.get("friendlyModelName", ""),
            grade=v.get("grade", ""),
            model_year=str(v.get("modelYear", "")),
            category_code=v.get("vehicleCategoryCode", ""),
            registration_date=v.get("registrationDate", ""),
            production_date=prod,
            doors=int(v.get("doors", 0)),
            transmission=v.get("transmission", ""),
            weight=float(v.get("weight", 0)),
            country_code=v.get("countryCode", ""),
            image_front=v.get("vehicleFront34ImageUrl", ""),
            image_side=v.get("vehicleSideImageUrl", ""),
            capabilities=VehicleCapabilities.from_api(cap_map),
            ui_config=UIConfiguration.from_api(ui_config),
            subscription=Subscription.from_api(v.get("packageInfo", [])),
        )

    def to_dict(self) -> dict:
        d: dict = {
            "vin": self.vin,
            "name": self.name,
            "plate": self.plate,
            "role": self.role,
            "fuel_type": self.fuel_type,
            "model_name": self.model_name,
            "grade": self.grade,
            "model_year": self.model_year,
            "category_code": self.category_code,
            "registration_date": self.registration_date,
            "production_date": self.production_date,
            "doors": self.doors,
            "transmission": self.transmission,
            "weight": self.weight,
            "country_code": self.country_code,
            "image_front": self.image_front,
            "image_side": self.image_side,
            "capabilities": self.capabilities.to_dict(),
            "ui_config": self.ui_config.to_dict(),
        }
        if self.subscription:
            d["subscription"] = self.subscription.to_dict()
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "Vehicle":
        """Deserialize from storage. Handles both old 5-field and new formats."""
        caps = data.get("capabilities")
        ui = data.get("ui_config")
        sub = data.get("subscription")
        return cls(
            vin=data.get("vin", ""),
            name=data.get("name", ""),
            plate=data.get("plate", ""),
            role=data.get("role", ""),
            fuel_type=data.get("fuel_type", ""),
            model_name=data.get("model_name", ""),
            grade=data.get("grade", ""),
            model_year=data.get("model_year", ""),
            category_code=data.get("category_code", ""),
            registration_date=data.get("registration_date", ""),
            production_date=data.get("production_date", ""),
            doors=int(data.get("doors", 0)),
            transmission=data.get("transmission", ""),
            weight=float(data.get("weight", 0)),
            country_code=data.get("country_code", ""),
            image_front=data.get("image_front", ""),
            image_side=data.get("image_side", ""),
            capabilities=VehicleCapabilities.from_dict(caps) if caps else VehicleCapabilities(),
            ui_config=UIConfiguration.from_dict(ui) if ui else UIConfiguration(),
            subscription=Subscription.from_dict(sub) if sub else None,
        )


@dataclass
class UserAgreement:
    """Terms and conditions the account is asked to accept."""
    term_id: str = ""
    accepted: bool = False
    text: str = ""

    @classmethod
    def from_api(cls, data: dict) -> "UserAgreement":
        """Parse a /tsp/get-user-agreement payload."""
        return cls(
            term_id=str(data.get("termId", "") or ""),
            accepted=bool(data.get("agreement", False)),
            text=data.get("fileContent", "") or "",
        )

    def to_dict(self) -> dict:
        return {
            "term_id": self.term_id,
            "accepted": self.accepted,
            "text": self.text,
        }


class HondaAPIError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.body: str | None = None
        super().__init__(f"HTTP {status_code}: {message}")


class HondaAuthError(HondaAPIError):
    """Raised for authentication failures (login, device registration, etc.)."""
    pass


class HondaAgreementError(HondaAPIError):
    """Raised when the account has updated terms and conditions to accept.

    Honda rejects every other call with error code 10052 until the current
    agreement is accepted. Read it with HondaAPI.get_user_agreement() and
    accept it with HondaAPI.accept_user_agreement().
    """

    def __init__(self, status_code: int, message: str = ""):
        super().__init__(
            status_code,
            "Accept the updated Honda terms and conditions to continue. "
            "Use the My Honda+ app, or run 'pymyhondaplus agreement-accept'.",
        )
        self.api_message = message


def _response_error(
    resp: requests.Response, error_class: type[HondaAPIError] = HondaAPIError,
    context: str = "",
) -> HondaAPIError:
    """Build a concise error while retaining the complete response for debugging."""
    body = resp.text
    logger.debug("HTTP %s error response body: %s", resp.status_code, body)

    def safe_text(value: object, limit: int) -> str:
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            return ""
        text = " ".join(str(value).split())
        if "<" in text or ">" in text:
            return ""
        return text if len(text) <= limit else text[:limit - 3] + "..."

    try:
        data = resp.json()
    except ValueError:
        data = None

    details = []
    if isinstance(data, dict):
        for keys in (
            ("errorCode", "data", "code", "error"),
            ("errorMessage", "message", "error_description"),
        ):
            for key in keys:
                value = data.get(key)
                if key == "errorCode" and str(value) == "0":
                    continue
                text = safe_text(value, 200)
                if text:
                    details.append(text)
                    break
    elif isinstance(data, str):
        text = safe_text(data, 200)
        if text:
            details.append(text)
    elif data is None:
        text = safe_text(body, 200)
        if text:
            details.append(text)

    if not details:
        if resp.status_code == 504:
            details.append("the server did not respond. Try again later.")
        elif resp.status_code >= 500:
            details.append("the server encountered an error. Try again later.")
        elif not context:
            details.append("the request failed.")
    detail = ": ".join(details)
    if context:
        detail = f"{context}: {detail}" if detail else f"{context}."
    error = error_class(resp.status_code, body if issubclass(error_class, HondaAgreementError) else detail)
    error.body = body
    return error


# Honda error codes that carry a dedicated exception. Codes with no entry here
# raise a plain HondaAPIError.
ERROR_CODE_EXCEPTIONS: dict[str, type[HondaAPIError]] = {
    "10052": HondaAgreementError,
}

# Endpoints that stay reachable while an agreement is pending. The code
# mapping skips them, otherwise accepting the agreement is impossible.
AGREEMENT_PATHS = ("/tsp/get-user-agreement", "/tsp/accept-user-agreement")


def _api_error_code(resp: requests.Response) -> str:
    """Return Honda's errorCode from a failed response, or an empty string."""
    try:
        return str(resp.json().get("errorCode", ""))
    except (ValueError, AttributeError):
        return ""


class HondaAPI:
    """Unofficial Honda Connect Europe API client.

    Args:
        storage: SecretStorage backend for token persistence. None disables persistence.
        token_file: Deprecated — use storage instead. Kept for backward compatibility.
        request_timeout: Default timeout in seconds for HTTP requests.
    """

    def __init__(self, storage: Optional["SecretStorage"] = None,
                 token_file: Path | None = None,
                 request_timeout: float = DEFAULT_REQUEST_TIMEOUT):
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self._lock = threading.Lock()
        self._climate_config_refreshed: set[str] = set()
        # Climate commands waiting for their result:
        # command ID -> (VIN, "start" | "stop" | "extend", time sent, duration setting).
        self._climate_pending: dict[str, tuple[str, str, float, int | None]] = {}
        # Running state and remaining time set by the last successful climate
        # command, kept until the next dashboard read: VIN -> (running, minutes).
        self._climate_local: dict[str, tuple[bool, int]] = {}
        self.request_timeout = request_timeout
        retry = Retry(
            total=None,
            status=3,
            connect=0,
            read=0,
            other=0,
            backoff_factor=1,
            status_forcelist=(500, 502, 503, 504),
            allowed_methods=None,
            raise_on_status=False,
        )
        adapter = TimeoutAdapter(timeout=request_timeout, max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self._storage = storage

        # Backward compatibility: token_file without storage
        if storage is None and token_file is not None:
            from .auth import DEFAULT_DEVICE_KEY_FILE
            from .storage import PlainFileStorage
            self._storage = PlainFileStorage(token_file, DEFAULT_DEVICE_KEY_FILE)

        if self._storage is not None:
            data = self._storage.load_tokens()
            self.tokens = AuthTokens.from_dict(data) if data else AuthTokens()
        else:
            self.tokens = AuthTokens()

    def _save_tokens(self):
        """Persist tokens via storage backend if available."""
        if self._storage is not None:
            self._storage.save_tokens(self.tokens.to_dict())

    def set_tokens(self, access_token: str, refresh_token: str,
                   expires_in: int = 3599, personal_id: str = "",
                   user_id: str = "", vehicles: list[dict] | None = None):
        """Set authentication tokens."""
        with self._lock:
            self.tokens = AuthTokens(
                access_token=access_token,
                refresh_token=refresh_token,
                expires_at=time.time() + expires_in,
                personal_id=personal_id,
                user_id=user_id,
                vehicles=vehicles or [],
            )
            self._save_tokens()

    def refresh_auth(self) -> AuthTokens:
        """Refresh the access token via Honda's auth API.

        Thread-safe: acquires the lock and skips the refresh if another
        thread already refreshed since the caller last checked.
        """
        with self._lock:
            if not self.tokens.is_expired:
                return self.tokens
            return self._refresh_auth_locked()

    def _refresh_auth_locked(self) -> AuthTokens:
        """Refresh the access token. Caller must hold self._lock."""
        if not self.tokens.refresh_token:
            raise HondaAuthError(401, "No refresh token")

        logger.debug("Refreshing access token")
        resp = self.session.post(
            f"{API_BASE}/auth/isv-prod/refresh",
            json={"refreshToken": self.tokens.refresh_token},
        )

        if resp.status_code != 200:
            if resp.status_code >= 500:
                raise _response_error(resp)
            raise _response_error(resp, HondaAuthError)

        data = resp.json()
        self.tokens.access_token = data["access_token"]
        self.tokens.refresh_token = data.get("refresh_token", self.tokens.refresh_token)
        self.tokens.expires_at = time.time() + data.get("expires_in", 3599)
        self._save_tokens()
        logger.debug("Token refreshed, expires in %ds", data.get("expires_in", 3599))
        return self.tokens

    def _ensure_auth(self):
        """Ensure we have a valid access token. Caller must hold self._lock."""
        if not self.tokens.access_token:
            raise HondaAuthError(401, "No tokens configured")
        if self.tokens.is_expired:
            self._refresh_auth_locked()

    def _check_capability(self, vin: str, capability: str):
        """Raise if the vehicle lacks the required capability."""
        for v in self.tokens.vehicles:
            if v["vin"] == vin and hasattr(v, "capabilities"):
                if not getattr(v.capabilities, capability, True):
                    raise ValueError(
                        f"Vehicle {vin} does not support {capability}",
                    )
                return

    def _check_climate_temperature(self, vin: str, temperature: float) -> None:
        """Raise if temperature falls outside the range the vehicle reports."""
        _check_temperature_value(temperature)
        config = self._climate_ui_config(vin) or UIConfiguration()
        config.validate_climate_temperature(temperature)

    def _climate_ui_config(self, vin: str) -> UIConfiguration | None:
        """Return the vehicle's UI configuration for numeric climate control.

        Stored vehicles from earlier versions have no temperature range, so
        reread the vehicle list once per VIN when the range is missing. A
        failed refresh must not allow a climate command to bypass validation.
        """
        vehicle = self._stored_vehicle(vin)
        if vehicle is None:
            return None
        config = vehicle.ui_config
        if (
            config.climate_temp_min is not None
            or config.climate_temp_max is not None
            or config.climate_temp_default is not None
            or vin in self._climate_config_refreshed
        ):
            return config
        vehicles = self.get_vehicles()
        if not any(v["vin"] == vin for v in vehicles):
            raise ValueError(
                f"Could not refresh climate configuration for vehicle {vin}"
            )
        with self._lock:
            self._climate_config_refreshed.update(v["vin"] for v in vehicles)
            self.tokens.vehicles = vehicles
            self._save_tokens()
        vehicle = self._stored_vehicle(vin)
        return config if vehicle is None else vehicle.ui_config

    def _stored_vehicle(self, vin: str) -> "Vehicle | None":
        """Return the stored Vehicle for vin, if there is one."""
        for v in self.tokens.vehicles:
            if v["vin"] == vin and hasattr(v, "ui_config"):
                return v
        return None

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        """Make an authenticated API request. Thread-safe."""
        with self._lock:
            self._ensure_auth()

            headers = {
                "authorization": f"Bearer {self.tokens.access_token}",
            }
            if self.tokens.personal_id:
                headers["x-app-personal-id"] = self.tokens.personal_id

            resp = self.session.request(
                method, f"{API_BASE}{path}", headers=headers, **kwargs,
            )

            if resp.status_code == 401:
                self._refresh_auth_locked()
                headers["authorization"] = f"Bearer {self.tokens.access_token}"
                resp = self.session.request(
                    method, f"{API_BASE}{path}", headers=headers, **kwargs,
                )
                if resp.status_code == 401:
                    raise _response_error(
                        resp, HondaAuthError,
                        "Authentication failed after token refresh",
                    )

            if resp.status_code >= 400 and not path.startswith(AGREEMENT_PATHS):
                exc_class = ERROR_CODE_EXCEPTIONS.get(_api_error_code(resp))
                if exc_class is not None:
                    raise _response_error(resp, exc_class)

            return resp

    # -- Vehicle data --

    def get_user_info(self, user_id: str = "", language: str = "it",
                      country: str = "IT") -> dict:
        """Get user profile and vehicle info."""
        uid = user_id or self.tokens.user_id
        resp = self._request(
            "GET",
            f"/user/get-login-info?userid={uid}"
            f"&agreementType=1&country={country}&language={language}",
        )
        if resp.status_code != 200:
            raise _response_error(resp)
        return resp.json()

    def _require_personal_id(self) -> str:
        """Return the account's personal ID, reading login info if needed."""
        if self.tokens.personal_id:
            return self.tokens.personal_id
        return self.get_user_info().get("personalId", "")

    def get_user_agreement(self, language: str = "it",
                           agreement_type: str = "1") -> UserAgreement:
        """Get the terms and conditions tied to the account."""
        personal_id = self._require_personal_id()
        resp = self._request(
            "GET",
            f"/tsp/get-user-agreement?language={language}"
            f"&agreementType={agreement_type}&personalId={personal_id}",
        )
        if resp.status_code != 200:
            raise _response_error(resp)
        return UserAgreement.from_api(resp.json())

    def accept_user_agreement(self, term_id: str = "", language: str = "it",
                              agreement_type: str = "1") -> UserAgreement:
        """Accept the terms and conditions and return the resulting state.

        Omit term_id to accept whichever agreement Honda currently reports.
        """
        personal_id = self._require_personal_id()
        if not term_id:
            term_id = self.get_user_agreement(language, agreement_type).term_id
        if not term_id:
            raise HondaAPIError(404, "Honda reports no agreement to accept")
        resp = self._request("POST", "/tsp/accept-user-agreement", json={
            "termId": term_id,
            "action": "accept",
            "personalId": personal_id,
            "agreementType": agreement_type,
            "language": language,
        })
        if resp.status_code != 200:
            raise _response_error(resp)
        return self.get_user_agreement(language, agreement_type)

    def get_user_profile(self, **kwargs) -> UserProfile:
        """Get the user profile (name, email, address, preferences)."""
        info = self.get_user_info(**kwargs)
        return UserProfile.from_api(info)

    def get_vehicles(self, **kwargs) -> list[Vehicle]:
        """Return list of vehicles with model info, images, and capabilities."""
        info = self.get_user_info(**kwargs)
        return [
            Vehicle.from_api(v)
            for v in info.get("vehiclesInfo", [])
            if "vin" in v
        ]

    def get_vins(self, **kwargs) -> list[str]:
        """Return list of VINs associated with the account."""
        return [v["vin"] for v in self.get_vehicles(**kwargs)]

    def get_dashboard_cached(self, vin: str, language: str = "it") -> dict:
        """Get the most recently cached dashboard data (fast, no car wake-up)."""
        data = self._fetch_dashboard_cached(vin, language)
        # A new read replaces the state set after the last climate command.
        self._climate_local.pop(vin, None)
        return data

    def _fetch_dashboard_cached(self, vin: str, language: str = "it") -> dict:
        """Read the cached dashboard without replacing the state set after a climate command.

        Methods that read the dashboard to check or build a request use this,
        so they still see that state, as the app does.
        """
        resp = self._request(
            "GET", f"/tsp/dashboard-latest?vin={vin}&languageCode={language}",
        )
        if resp.status_code != 200:
            raise _response_error(resp)
        return resp.json()

    def get_ev_status(self, vin: str, dashboard: dict) -> "EVStatus":
        """Parse a dashboard response for vin, with the app's climate corrections.

        Like :func:`parse_ev_status`, and then, as the My Honda+ app does:

        - On vehicles with the ``remote_engine`` capability, climate counts as
          running for 20 seconds after a successful start, and as stopped for
          30 seconds after a successful stop, counted from when the command
          was sent.
        - After a successful start, extension or stop, ``climate_active`` and
          ``climate_remaining_time`` reflect that command until the next
          dashboard read (:meth:`get_dashboard_cached` or
          :meth:`get_dashboard`).
        """
        ev = parse_ev_status(dashboard)
        vehicle = self._stored_vehicle(vin)
        if vehicle is not None and vehicle.capabilities.remote_engine:
            if self._climate_flag_active(vin, "climateStart"):
                ev.climate_active = True
            elif self._climate_flag_active(vin, "climateStop"):
                ev.climate_active = False
        local = self._climate_local.get(vin)
        if local is not None:
            ev.climate_active, ev.climate_remaining_time = local
        return ev

    def _climate_state(self, vin: str) -> dict:
        """Return the stored climate state for vin (empty when there's none)."""
        state = self.tokens.climate.get(vin)
        return state if isinstance(state, dict) else {}

    def _update_climate_state(self, vin: str, key: str, value) -> None:
        """Store one climate state value for vin and save the tokens."""
        with self._lock:
            state = dict(self._climate_state(vin))
            if isinstance(value, dict):
                merged = state.get(key)
                value = {**(merged if isinstance(merged, dict) else {}), **value}
            state[key] = value
            self.tokens.climate[vin] = state
            self._save_tokens()

    def _climate_flag_active(self, vin: str, key: str) -> bool:
        flags = self._climate_state(vin).get("flags")
        timestamp = flags.get(key) if isinstance(flags, dict) else None
        if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool) or not timestamp:
            return False
        # Whole seconds, like the app's moment().diff(timestamp, "seconds").
        return int(time.time() - timestamp) <= _CLIMATE_FLAG_SECONDS[key]

    def _track_climate_command(self, command_id: str, vin: str, kind: str,
                               sent_at: float, duration: int | None = None) -> None:
        if command_id:
            self._climate_pending[command_id] = (vin, kind, sent_at, duration)

    def _climate_command_finished(self, command_id: str, result: "CommandResult") -> None:
        """Apply what the app does after a climate command succeeds."""
        pending = self._climate_pending.pop(command_id, None)
        if pending is None or not result.success:
            return
        vin, kind, sent_at, duration = pending
        vehicle = self._stored_vehicle(vin)
        if kind in ("start", "stop") and vehicle is not None and vehicle.capabilities.remote_engine:
            key = "climateStart" if kind == "start" else "climateStop"
            self._update_climate_state(vin, "flags", {key: sent_at})
        if kind == "extend":
            # The app asks the car for fresh data after an extension. A
            # failure here doesn't undo the extension.
            # The refresh isn't awaited: callers own every wait, and its
            # result changes nothing here.
            try:
                self.refresh_dashboard(vin)
            except Exception:  # noqa: BLE001 - the app ignores any failure here
                logger.warning("Dashboard refresh after climate extension failed", exc_info=True)
        if kind == "stop":
            self._climate_local[vin] = (False, 0)
        else:
            self._climate_local[vin] = (True, duration or 10)

    def refresh_dashboard(self, vin: str) -> str:
        """Request fresh dashboard data from the car (wakes the TCU).

        Returns the async command ID. Pair with ``wait_for_command(id)`` to
        block until the TCU responds. ``/tsp/dashboard`` refreshes EV/charge/
        climate but **not** GPS — for fresh GPS use :meth:`refresh_location`.
        """
        resp = self._request("POST", f"/tsp/dashboard?vin={vin}")
        if resp.status_code not in (200, 202):
            raise _response_error(resp)

        data = resp.json()
        status_url = data.get("statusQueryGetUri", "")
        return status_url.split("id=")[-1] if "id=" in status_url else ""

    def poll_command(self, command_id: str) -> CommandResult:
        """Poll an async command status. Returns a parsed CommandResult."""
        resp = self._request(
            "GET", f"/euw/tsp/async-command-status?id={command_id}",
        )
        result = CommandResult.from_poll(resp.status_code, resp.json())
        if result.complete and command_id in self._climate_pending:
            self._climate_command_finished(command_id, result)
        return result

    def wait_for_command(self, command_id: str,
                         timeout: int = 90,
                         poll_interval: float = 1.5) -> CommandResult:
        """Poll until a command completes or times out.

        Returns a CommandResult with details about the outcome.
        """
        if not command_id:
            return CommandResult(complete=False, status="no_command_id")

        start = time.time()
        while time.time() - start < timeout:
            result = self.poll_command(command_id)
            if result.complete:
                if not result.success:
                    logger.debug("Command %s finished: status=%s timedOut=%s reason=%s",
                                 command_id, result.status, result.timed_out, result.reason)
                return result
            time.sleep(poll_interval)

        logger.warning("Gave up polling command %s after %ds", command_id, timeout)
        return CommandResult.pending_timeout()

    def get_dashboard(self, vin: str, language: str = "it", fresh: bool = False,
                      timeout: int = 120, poll_interval: float = 1.5) -> dict:
        """
        Get full dashboard data.

        Args:
            vin: Vehicle Identification Number
            language: Language code for messages
            fresh: If True, request fresh data from car (slower, wakes TCU)
            timeout: Max seconds to wait for fresh data
            poll_interval: Seconds between polls
        """
        if not fresh:
            return self.get_dashboard_cached(vin, language)

        command_id = self.refresh_dashboard(vin)
        result = self.wait_for_command(command_id, timeout, poll_interval)
        if not result.success:
            logger.warning("Dashboard refresh did not succeed (status=%s), using cached data",
                         result.status)

        return self.get_dashboard_cached(vin, language)

    # -- Location --

    def refresh_location(self, vin: str) -> str:
        """Request fresh GPS from the car (wakes the TCU).

        Returns the async command ID. Pair with ``wait_for_command(id)`` to
        block until the TCU responds. ``/tsp/car-location`` is the only path
        Honda exposes that refreshes GPS — ``/tsp/dashboard`` does not.
        """
        return self._remote_command("car-location", vin)

    # -- Remote commands --

    def _remote_command(self, endpoint: str, vin: str, **json_body) -> str:
        """Send a remote command, return the async command ID."""
        kwargs = {"json": json_body} if json_body else {}
        resp = self._request("POST", f"/tsp/{endpoint}?vin={vin}", **kwargs)
        if resp.status_code not in (200, 202):
            raise _response_error(resp)
        data = resp.json()
        status_url = data.get("statusQueryGetUri", "")
        return status_url.split("id=")[-1] if "id=" in status_url else ""

    def _async_put_command(self, path: str, json_body: dict) -> str:
        """Send an async PUT command, return the command ID."""
        resp = self._request("PUT", path, json=json_body)
        if resp.status_code not in (200, 202):
            raise _response_error(resp)
        data = resp.json()
        status_url = data.get("statusQueryGetUri", "")
        return status_url.split("id=")[-1] if "id=" in status_url else ""

    def remote_lock(self, vin: str) -> str:
        """Lock all doors."""
        self._check_capability(vin, "remote_lock")
        return self._remote_command("remote-lock", vin, command="allLock")

    def remote_unlock(self, vin: str) -> str:
        """Unlock doors."""
        self._check_capability(vin, "remote_lock")
        return self._remote_command("remote-lock", vin, command="doorUnlock")

    def _climate_default_temperature(self, vin: str) -> float:
        """Return the vehicle's default climate temperature, or 0 without one."""
        config = self._climate_ui_config(vin)
        default = None if config is None else config.climate_temp_default
        return 0 if default is None else default

    def set_climate_settings(self, vin: str, temp: str | None = None,
                             duration: int | None = None,
                             defrost: bool | None = None,
                             temperature: float | None = None) -> str:
        """Change the saved climate settings, as the app's climate settings screen does.

        The settings start from the dashboard; an argument left as None keeps
        the reported value. Like the app, the request carries the whole set
        of settings, and nothing is sent when it wouldn't be.

        Args:
            vin: Vehicle identification number.
            temp: Preset ("cooler", "normal" or "hotter"), on vehicles without
                the ``specific_temperature`` capability.
            duration: 10, 20 or 30 minutes.
            defrost: Whether auto defrost is on.
            temperature: Target temperature in degrees Celsius, on vehicles
                with the ``specific_temperature`` capability. It must be one
                of ``UIConfiguration.climate_temperature_values()``.

        Returns:
            The async command ID, or "" when nothing is sent: the settings
            match the dashboard, the dashboard reports no duration and none is
            given, or the vehicle isn't one of the account's vehicles.

        Raises:
            ValueError: An argument is invalid, or the app wouldn't allow the
                change: it needs ``remote_climate`` with climate stopped and
                the settings button shown, or ``climate_schedule``.
        """
        if temp is not None and temp not in _CLIMATE_PRESET_CODES:
            raise ValueError(f"temp must be one of {list(_CLIMATE_PRESET_CODES)}")
        if duration is not None and (isinstance(duration, bool) or duration not in (10, 20, 30)):
            raise ValueError("duration must be 10, 20, or 30")
        if defrost is not None and not isinstance(defrost, bool):
            raise ValueError("defrost must be True or False")
        vehicle = self._stored_vehicle(vin)
        if vehicle is None:
            return ""
        caps = vehicle.capabilities
        if not caps.remote_climate and not caps.climate_schedule:
            raise ValueError(
                f"Vehicle {vin} does not support remote_climate or climate_schedule"
            )
        specific = caps.specific_temperature
        if temperature is not None and not specific:
            raise ValueError(f"Vehicle {vin} does not support specific_temperature")
        if temp is not None and specific:
            raise ValueError(
                f"Vehicle {vin} uses specific_temperature: set temperature instead of temp"
            )
        if temperature is not None:
            self._check_climate_temperature(vin, temperature)

        dashboard = self._fetch_dashboard_cached(vin)
        running = self.get_ev_status(vin, dashboard).climate_active is True
        if not (
            (caps.remote_climate and not running and not vehicle.ui_config.hide_climate_settings)
            or caps.climate_schedule
        ):
            raise ValueError(
                f"Vehicle {vin} doesn't allow climate settings changes now: they need "
                "remote_climate with climate stopped and the settings button shown, "
                "or climate_schedule"
            )

        raw_ev = dashboard.get("evStatus")
        ev = raw_ev if isinstance(raw_ev, dict) else {}
        reported_preset = _CLIMATE_PRESETS.get(_lookup_key(ev.get("acTempVal")) or "")
        reported_duration = _parse_climate_duration(ev.get("acDurationSetting"))
        reported_defrost = _parse_auto_defrost(ev.get("acDefAutoSetting"))
        reported_temperature = ev.get("acTempCelsiusVal")
        initial_temperature = (
            reported_temperature if _js_truthy(reported_temperature)
            else self._climate_default_temperature(vin)
        )

        new_preset = reported_preset if temp is None else temp
        new_duration = reported_duration if duration is None else duration
        new_defrost = (reported_defrost is True) if defrost is None else defrost
        new_temperature = initial_temperature if temperature is None else temperature

        # A value the dashboard doesn't report counts as changed, as in the app.
        changed = (
            reported_preset is None
            or reported_duration is None
            or reported_defrost is None
            or new_preset != reported_preset
            or new_duration != reported_duration
            or new_defrost != reported_defrost
            or new_temperature != initial_temperature
        )
        if not changed or new_duration is None:
            return ""

        body: dict = {"acDefSetting": "autoOn" if new_defrost else "autoOff"}
        if new_preset is not None:
            body["acTempVal"] = _CLIMATE_PRESET_CODES[new_preset]
        if new_duration != -1:
            body["acDurationSetting"] = str(new_duration)
        body["temperature"] = new_temperature
        body["temperatureMode"] = "specific" if specific else "simple"
        return _require_command_id(self._remote_command("remote-climate-settings", vin, **body))

    def remote_climate_start(self, vin: str, temperature: float | None = None,
                             defrost: bool | None = None) -> str:
        """Start climate control.

        Without arguments the request carries what the app's climate button
        sends: the auto defrost setting and the target temperature from the
        dashboard (or the vehicle's default when none is reported). On
        vehicles with the ``remote_engine`` capability whose climate can't be
        extended more than once, the temperature is instead the last one sent
        in a start, and none at all before the first.

        Args:
            vin: Vehicle identification number.
            temperature: Target temperature in degrees Celsius, for vehicles
                with the ``specific_temperature`` capability. It must be one
                of ``UIConfiguration.climate_temperature_values()``.
            defrost: Whether to enable auto defrost; None uses the setting
                the dashboard reports.

        Raises:
            ValueError: The vehicle lacks a required capability, or an
                argument is invalid.
        """
        self._check_capability(vin, "remote_climate")
        if defrost is not None and not isinstance(defrost, bool):
            raise ValueError("defrost must be True or False")
        if temperature is not None:
            self._check_capability(vin, "specific_temperature")
            self._check_climate_temperature(vin, temperature)

        dashboard = self._fetch_dashboard_cached(vin)
        raw_ev = dashboard.get("evStatus")
        ev = raw_ev if isinstance(raw_ev, dict) else {}
        raw_control = dashboard.get("climateControl")
        control = raw_control if isinstance(raw_control, dict) else {}
        if defrost is None:
            defrost = _parse_auto_defrost(ev.get("acDefAutoSetting")) is True

        vehicle = self._stored_vehicle(vin)
        remote_engine = vehicle is not None and vehicle.capabilities.remote_engine
        if temperature is None:
            if remote_engine and control.get("canBeExtendedMultipleTimes") is not True:
                temperature = self._climate_state(vin).get("last_temperature")
            else:
                temperature = ev.get("acTempCelsiusVal")
                if temperature is None:
                    temperature = self._climate_default_temperature(vin)
        if remote_engine and temperature is not None:
            # The app records it before sending, whatever the result.
            self._update_climate_state(vin, "last_temperature", temperature)

        body: dict = {"command": "start", "temperatureMode": "specific"}
        if temperature is not None:
            body["temperature"] = temperature
        body["autoDefrosterSetting"] = "autoOn" if defrost else "autoOff"
        sent_at = time.time()
        command_id = self._remote_command("remote-climate", vin, **body)
        self._track_climate_command(command_id, vin, "start", sent_at,
                                    _parse_climate_duration(ev.get("acDurationSetting")))
        return command_id

    def remote_climate_stop(self, vin: str) -> str:
        """Stop climate control."""
        self._check_capability(vin, "remote_climate")
        sent_at = time.time()
        command_id = self._remote_command("remote-climate", vin, command="stop")
        self._track_climate_command(command_id, vin, "stop", sent_at)
        return command_id

    def remote_climate_extend(self, vin: str, minutes: int) -> str:
        """Extend running climate control by 10 or 20 minutes.

        The extension must be available as the app shows it: climate is
        running, and ``EVStatus.climate_extension_usable(minutes)`` is true
        for the dashboard (see :meth:`get_ev_status`).

        Raises:
            ValueError: The vehicle lacks ``remote_climate``, minutes isn't
                10 or 20, or the extension isn't available.
        """
        self._check_capability(vin, "remote_climate")
        if isinstance(minutes, bool) or minutes not in (10, 20):
            raise ValueError("minutes must be 10 or 20")
        dashboard = self._fetch_dashboard_cached(vin)
        status = self.get_ev_status(vin, dashboard)
        if status.climate_active is not True:
            raise ValueError("Climate isn't running")
        if not status.climate_extension_offered(minutes):
            raise ValueError(f"The vehicle doesn't offer a {minutes}-minute extension")
        if not status.climate_extension_usable(minutes):
            raise ValueError(f"The {minutes}-minute extension can't be used now")
        sent_at = time.time()
        command_id = self._remote_command(
            "remote-climate", vin, command="temporarySetting", extend=str(minutes),
        )
        raw_ev = dashboard.get("evStatus")
        ev = raw_ev if isinstance(raw_ev, dict) else {}
        self._track_climate_command(command_id, vin, "extend", sent_at,
                                    _parse_climate_duration(ev.get("acDurationSetting")))
        return command_id

    def remote_horn_lights(self, vin: str) -> str:
        """Activate horn and lights."""
        self._check_capability(vin, "remote_horn")
        return self._remote_command("remote-horn-light", vin, command="horn")

    def remote_charge_start(self, vin: str) -> str:
        """Start charging."""
        self._check_capability(vin, "remote_charge")
        return self._remote_command("remote-charge", vin, command="start")

    def remote_charge_stop(self, vin: str) -> str:
        """Stop charging."""
        self._check_capability(vin, "remote_charge")
        return self._remote_command("remote-charge", vin, command="stop")

    def set_charge_limit(self, vin: str, home: int = 80, away: int = 90) -> str:
        """Set charge limits for home and away locations.

        Valid values: 80, 85, 90, 95, 100.
        """
        self._check_capability(vin, "max_charge")
        valid = (80, 85, 90, 95, 100)
        if home not in valid or away not in valid:
            raise ValueError(f"Charge limits must be one of {valid}")
        return self._async_put_command(
            "/tsp/maximum-charge-config",
            {"vin": vin, "locationHome": {"maxCharge": home}, "locationAway": {"maxCharge": away}},
        )

    def get_charge_schedule(self, vin: str, fresh: bool = False) -> list[dict]:
        """Get charge prohibition schedule from dashboard.

        Args:
            vin: Vehicle VIN
            fresh: If True, request fresh data from car (wakes TCU).

        Returns:
            List of up to 2 schedule rules, each with keys:
            - enabled: bool
            - days: list of day abbreviations (e.g. ["mon", "tue"])
            - location: "all" or "home"
            - start_time: "HH:MM"
            - end_time: "HH:MM"
        """
        dashboard = self.get_dashboard(vin, fresh=True) if fresh else self._fetch_dashboard_cached(vin)
        return parse_charge_schedule(dashboard)

    def set_charge_schedule(self, vin: str, rules: list[dict]) -> str:
        """Set charge prohibition schedule (up to 2 rules).

        Args:
            vin: Vehicle VIN
            rules: List of up to 2 dicts, each with:
                - days: comma-separated day string or list (e.g. "mon,tue,wed" or ["mon","tue","wed"])
                - location: "all" or "home"
                - start_time: "HH:MM" or "HHMM"
                - end_time: "HH:MM" or "HHMM"
                Pass an empty list or rules with enabled=False to clear.

        Returns:
            Async command ID for polling.
        """
        self._check_capability(vin, "charge_schedule")
        settings = []
        for i in range(2):
            if i < len(rules) and rules[i].get("enabled", True):
                r = rules[i]
                days = r.get("days", "")
                if isinstance(days, list):
                    days = ",".join(days)
                start = r.get("start_time", "0000").replace(":", "")
                end = r.get("end_time", "0000").replace(":", "")
                settings.append({
                    "chargeProhibitionDayOfWeek": days,
                    "chargeProhibitionTimerCommand": "time",
                    "chargeProhibitionLocation": r.get("location", "home"),
                    "chargeProhibitionTimerOption": {
                        "chargeProhibitionStartTime": start,
                        "chargeProhibitionEndTime": end,
                    },
                })
            else:
                settings.append({
                    "chargeProhibitionDayOfWeek": "",
                    "chargeProhibitionTimerCommand": "off",
                    "chargeProhibitionLocation": "home",
                    "chargeProhibitionTimerOption": {
                        "chargeProhibitionStartTime": "0000",
                        "chargeProhibitionEndTime": "0000",
                    },
                })

        return self._async_put_command(
            "/tsp/charge-prohibition-schedule",
            {"vin": vin, "chargeProhibitionTimerSettings": settings},
        )

    def get_climate_schedule(self, vin: str, fresh: bool = False) -> list[dict]:
        """Get climate schedule from dashboard.

        Args:
            vin: Vehicle VIN
            fresh: If True, request fresh data from car (wakes TCU).

        Returns:
            List of at least 7 schedule slots (see :func:`parse_climate_schedule`),
            each with keys:
            - enabled: bool
            - days: list of day abbreviations
            - start_time: "HH:MM"
        """
        dashboard = self.get_dashboard(vin, fresh=True) if fresh else self._fetch_dashboard_cached(vin)
        return parse_climate_schedule(dashboard)

    def set_climate_schedule(self, vin: str, rules: list[dict]) -> str:
        """Change the climate schedule, as the app's schedule screen does.

        The schedule starts from the entries the dashboard reports (see
        :func:`parse_climate_schedule`); ``rules[i]`` changes entry ``i``, and
        entries without a rule stay as they are. An empty list turns every
        entry off. The request carries every entry, inactive ones with their
        days and time.

        Args:
            vin: Vehicle VIN
            rules: Up to one dict per entry, each with any of:
                - enabled: bool (True when only days or start_time is given)
                - days: list or comma-separated string of mon..sun
                - start_time: "HH:MM" or "HHMM"
                An empty dict leaves the entry unchanged.

        Returns:
            Async command ID for polling, or "" when the schedule doesn't change.

        Raises:
            ValueError: A rule is invalid, an enabled entry has no days, or a
                changed enabled entry starts less than 40 minutes from another
                enabled entry.
        """
        self._check_capability(vin, "climate_schedule")
        current = parse_climate_schedule(self._fetch_dashboard_cached(vin))
        if len(rules) > len(current):
            raise ValueError(f"At most {len(current)} climate schedule entries")
        if not rules:
            rules = [{"enabled": False} for _ in current]
        schedule = [dict(entry) for entry in current]
        for index, rule in enumerate(rules):
            schedule[index] = _apply_climate_schedule_rule(current[index], rule)
        if schedule == current:
            return ""
        for index, entry in enumerate(schedule):
            if entry["enabled"] and not entry["days"]:
                raise ValueError(f"Climate schedule entry {index + 1} is enabled but has no days")
        for index, entry in enumerate(schedule):
            if entry == current[index] or not entry["enabled"]:
                continue
            for other_index, other in enumerate(schedule):
                if other_index != index and other["enabled"] and _climate_entries_too_close(entry, other):
                    raise ValueError(
                        f"Climate schedule entries {index + 1} and {other_index + 1} start "
                        f"less than {_SCHEDULE_MIN_GAP_MINUTES} minutes apart"
                    )
        settings = [
            {
                "acDayOfWeek": ",".join(entry["days"]),
                "acTimerCommand": "timer" if entry["enabled"] else "off",
                "acTimerOption": {"acStartTime1": entry["start_time"].replace(":", "")},
            }
            for entry in schedule
        ]
        return _require_command_id(self._async_put_command(
            "/tsp/remote-climate-schedule",
            {"vin": vin, "acTimerSettings": settings},
        ))

    # -- Geofence --

    def get_geofence(self, vin: str) -> Geofence | None:
        """Get current geofence config. Returns None if no geofence is set."""
        self._check_capability(vin, "geo_fence")
        resp = self._request("GET", f"/tsp/geo-fence-config?vin={vin}")
        if resp.status_code != 200:
            raise _response_error(resp)
        return Geofence.from_api(resp.json())

    def set_geofence(self, vin: str, latitude: float, longitude: float,
                     radius: float = 1.0, name: str = "Geofence") -> Geofence:
        """Create or update the geofence. Returns updated config.

        Args:
            vin: Vehicle VIN
            latitude: Center latitude in degrees
            longitude: Center longitude in degrees
            radius: Radius in km (default: 1.0)
            name: Geofence display name (default: "Geofence")
        """
        self._check_capability(vin, "geo_fence")
        lat_mas = int(latitude * 3_600_000)
        lon_mas = int(longitude * 3_600_000)
        body = {
            "nickName": name,
            "activationSetup": "active",
            "geoFenceSetup": {
                "type": {"type": "circle", "mode": "inclusion"},
                "radius": {"value": radius, "unit": "km"},
                "gpsDetails": {
                    "coordinate": {
                        "latitude": lat_mas, "longitude": lon_mas,
                        "datum": "wgs84", "format": "mas",
                    }
                },
            },
            "schedule": {"type": "always"},
            "vin": vin,
        }
        resp = self._request("PUT", "/tsp/geo-fence-config", json=body)
        if resp.status_code != 200:
            raise _response_error(resp)
        gf = Geofence.from_api(resp.json())
        if gf is None:
            raise HondaAPIError(200, "Geofence was not activated after set")
        return gf

    def wait_for_geofence(self, vin: str, timeout: int = 420,
                          poll_interval: float = 5.0) -> Geofence | None:
        """Poll geofence config until no async command is in flight, or until
        ``timeout`` seconds elapse.

        Honda's own app uses ``isWaitingForActivate`` / ``isWaitingForDeactivate``
        as the authoritative "command in flight" flags: while either is true
        the server is still awaiting a response from the car's TCU. The older
        ``isCommandProcessing`` flag flips off as soon as the server's state
        machine is idle, which can happen before the car has answered —
        reading it reports premature success/failure when the vehicle is in
        energy-saving mode. And ``activateAsyncCommandStatus`` /
        ``deactivateAsyncCommandStatus`` are **not reset** when a new command
        is submitted; they still carry the previous command's terminal value
        until the new one resolves, so reading them right after a submission
        shows stale data. The waiting flags are the only signal whose
        semantics match "there's a command happening right now".
        """
        deadline = time.time() + timeout
        gf: Geofence | None = None
        while time.time() < deadline:
            gf = self.get_geofence(vin)
            if gf is None:
                return gf
            if not gf.waiting_activate and not gf.waiting_deactivate:
                return gf
            time.sleep(poll_interval)
        return gf

    def clear_geofence(self, vin: str) -> str:
        """Delete the geofence. Returns async command ID for polling."""
        self._check_capability(vin, "geo_fence")
        resp = self._request("DELETE", f"/tsp/geo-fence-config?vin={vin}")
        if resp.status_code not in (200, 202):
            raise _response_error(resp)
        data = resp.json()
        uri = data.get("statusQueryGetUri", "")
        return uri.split("id=")[-1] if "id=" in uri else ""

    # -- Drivers --

    def get_drivers(self, vin: str) -> dict:
        """Get drivers associated with the vehicle."""
        resp = self._request("GET", f"/tsp/drivers-by-vehicle?vin={vin}")
        if resp.status_code != 200:
            raise _response_error(resp)
        return resp.json()

    def get_trips(self, vin: str, month_start: str = "", page: int = 1) -> dict:
        """Get trip list for a month.

        Args:
            vin: Vehicle VIN
            month_start: First day of month in ISO 8601 (e.g. "2026-03-01T00:00:00.000Z").
                         Defaults to current month.
            page: Page number (1-based)
        """
        if not month_start:
            from datetime import datetime
            now = datetime.now(UTC)
            month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).strftime(
                "%Y-%m-%dT%H:%M:%S.000Z")
        import urllib.parse
        encoded_month = urllib.parse.quote(month_start, safe="")
        resp = self._request(
            "GET",
            f"/tsp/journey-history?vin={vin}&monthStart={encoded_month}&page={page}",
        )
        if resp.status_code != 200:
            raise _response_error(resp)
        return resp.json()

    def get_trip_detail(self, vin: str, from_date: str, to_date: str,
                        trip_type: str = "end") -> dict:
        """Get GPS detail for a specific trip.

        Args:
            vin: Vehicle VIN
            from_date: Trip start time in ISO 8601
            to_date: Trip end time in ISO 8601
            trip_type: "start" or "end" (which end of the trip to get points for)
        """
        import urllib.parse
        enc_from = urllib.parse.quote(from_date, safe="")
        enc_to = urllib.parse.quote(to_date, safe="")
        resp = self._request(
            "GET",
            f"/tsp/journey-history-detail?vin={vin}"
            f"&fromDate={enc_from}&toDate={enc_to}&type={trip_type}",
        )
        if resp.status_code != 200:
            raise _response_error(resp)
        return resp.json()
    def get_all_trips(self, vin: str, month_start: str = "",
                       ref_date: str = "") -> list[dict]:
        """Fetch all pages of trips for a month and return parsed trip dicts.

        Args:
            vin: Vehicle VIN
            month_start: First day of month in ISO 8601. Defaults to current month.
            ref_date: If given (YYYY-MM-DD), only return trips matching this date.
                      The month is derived automatically, so month_start is ignored.

        Returns:
            List of dicts with field names as keys (e.g. OneTripDate, Mileage, etc.)
        """
        if ref_date:
            # Derive month_start from ref_date
            month_start = ref_date[:7] + "-01T00:00:00.000Z"

        all_trips = []
        fields = []
        page = 1
        while True:
            data = self.get_trips(vin, month_start=month_start, page=page)
            payload = data.get("payload", {})
            fields = payload.get("def", [])
            all_trips.extend(payload.get("data", []))
            if page >= data.get("maxPage", 1):
                break
            page += 1
        rows = [dict(zip(fields, trip, strict=False)) for trip in all_trips]

        if ref_date:
            rows = [r for r in rows if r.get("OneTripDate", "").startswith(ref_date[:10])]
        return rows

    def get_trip_locations(self, vin: str, start_time: str,
                           end_time: str) -> dict:
        """Get start and end GPS coordinates for a trip.

        Args:
            vin: Vehicle VIN
            start_time: Trip start time in ISO 8601
            end_time: Trip end time in ISO 8601

        Returns:
            Dict with start_lat, start_lon, start_dir, end_lat, end_lon, end_dir.
        """
        result = {}
        for prefix, trip_type in [("start", "start"), ("end", "end")]:
            detail = self.get_trip_detail(vin, start_time, end_time, trip_type)
            data = detail.get("payload", {}).get("data", [[]])[0]
            fields = detail.get("payload", {}).get("def", [])
            row = dict(zip(fields, data, strict=False))
            result[f"{prefix}_lat"] = row.get("lat")
            result[f"{prefix}_lon"] = row.get("lon")
            result[f"{prefix}_dir"] = row.get("dir")
            result[f"{prefix}_time"] = row.get("date")
        return result


# -- Convenience helpers --

@dataclass
class EVStatus:
    """Parsed EV status from a dashboard response."""
    battery_level: int = 0
    range_climate_on: int = 0
    range_climate_off: int = 0
    total_range: int = 0
    distance_unit: str = "km"
    speed_unit: str = "km/h"
    temp_unit: str = "c"
    charge_status: str = "unknown"
    plug_status: str = "unknown"
    home_away: str = "unknown"
    charge_limit_home: int = 0
    charge_limit_away: int = 0
    climate_active: bool | None = False
    cabin_temp: int | None = None
    interior_temp: int | None = None
    odometer: int = 0
    latitude: float = 0.0
    longitude: float = 0.0
    timestamp: str = ""
    doors_locked: bool = True
    all_doors_closed: bool = True
    all_windows_closed: bool = True
    lights_on: bool = False
    headlights: str = "unknown"
    parking_lights: str = "unknown"
    ignition: str = "unknown"
    charge_mode: str = "unknown"
    time_to_charge: int = 0
    hood_open: bool = False
    trunk_open: bool = False
    warning_lamps: list = field(default_factory=list)
    speed: float = 0.0
    climate_temp: str = "unknown"
    climate_duration: int | None = 0
    climate_defrost: bool | None = None
    has_fuel: bool = False
    fuel_level: int = 0
    fuel_range: int = 0
    climate_target_temp: float | None = None
    climate_remaining_time: int | None = None
    climate_can_be_enabled: bool | None = None
    climate_total_time: int | None = None
    climate_max_extension_time: int = 0
    climate_current_extension_time: int = 0
    climate_can_be_extended_multiple_times: bool | None = None
    climate_extension_options: list = field(default_factory=list)

    def climate_extension_state(self, minutes: int) -> str:
        """Return "enabled", "disabled" or "unsupported" for a climate extension.

        Like the app, only the first entry of climate_extension_options whose
        extensionTimeInMinutes is that number counts; an unknown or missing
        state is "unsupported".
        """
        for option in self.climate_extension_options:
            value = option.get("extensionTimeInMinutes")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            if value == minutes:
                state = option.get("state")
                return state if state in _CLIMATE_EXTENSION_STATES else "unsupported"
        return "unsupported"

    def climate_extension_offered(self, minutes: int) -> bool:
        """Return whether the app would show the extension of this many minutes."""
        return self.climate_extension_state(minutes) in ("enabled", "disabled")

    def climate_extension_usable(self, minutes: int) -> bool:
        """Return whether the app would let you use the extension of this many minutes."""
        if self.climate_extension_state(minutes) != "enabled":
            return False
        return not (
            self.climate_current_extension_time > 0
            and self.climate_can_be_extended_multiple_times is False
        )

    def __getitem__(self, key: str):
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key) from None

    def get(self, key: str, default=None):
        return getattr(self, key, default)

    def __contains__(self, key: str) -> bool:
        return hasattr(self, key)


def _parse_auto_defrost(value) -> bool | None:
    """Return whether auto defrost is on, or None for any value but the two known ones."""
    if value == "def auto on":
        return True
    if value == "def auto off":
        return False
    return None


def _optional_bool(value) -> bool | None:
    """Return value if it's a bool, otherwise None."""
    return value if isinstance(value, bool) else None


def parse_ev_status(dashboard: dict) -> EVStatus:
    """Extract the most useful EV data from a dashboard response."""
    ev = dashboard.get("evStatus", {})
    # Hybrids and ICE vehicles report fuel under "fuelLevel" while their
    # "evStatus" block is entirely "unknown" (seen on the 2026 Prelude e:HEV).
    # Electric vehicles send the block too, with "gaugeBars": -1 and an
    # "unknown" level, so the gauge rather than the block marks fuel data.
    raw_fuel = dashboard.get("fuelLevel")
    fuel = raw_fuel if isinstance(raw_fuel, dict) else {}
    raw_current_level = fuel.get("currentLevel")
    current_level = raw_current_level if isinstance(raw_current_level, dict) else {}
    raw_drive_range = fuel.get("driveRange")
    drive_range_block = raw_drive_range if isinstance(raw_drive_range, dict) else {}
    gauge_bars = _safe_int(current_level.get("gaugeBars"), default=-1)
    level_value = _safe_int(current_level.get("value"), default=-1)
    has_fuel = gauge_bars >= 0 or level_value >= 0
    if level_value >= 0:
        fuel_level = level_value
    elif gauge_bars >= 0:
        fuel_level = gauge_bars * 10
    else:
        fuel_level = 0
    drive_range = _safe_int(drive_range_block.get("value", 0))
    fuel_range = drive_range if has_fuel else 0
    gps = dashboard.get("gpsData", {})
    coord = gps.get("coordinate", {})
    # Unit fallback chain: evStatus.rangeUnit, then fuelLevel.driveRange.unit
    # when the vehicle has fuel data (hybrids report "unknown" in evStatus),
    # then the odometer unit.
    distance_unit = ""
    for raw_unit in (
        ev.get("rangeUnit"),
        drive_range_block.get("unit") if has_fuel else None,
        dashboard.get("odometer", {}).get("unit"),
    ):
        distance_unit = _normalize_distance_unit(raw_unit, default="")
        if distance_unit:
            break
    distance_unit = distance_unit or "km"

    speed_unit = _normalize_speed_unit(
        gps.get("velocity", {}).get("unit"), distance_unit)
    temp_unit = dashboard.get("temperature", {}).get("cabin", {}).get("unit", "c")

    total_range = _safe_int(ev.get("totalRange"), default=-1)
    if total_range == -1:
        total_range = drive_range

    raw_control = dashboard.get("climateControl")
    climate_control = raw_control if isinstance(raw_control, dict) else {}
    raw_status = climate_control.get("status")
    climate_status = raw_status if isinstance(raw_status, dict) else {}
    raw_options = climate_control.get("extensionOptions")
    extension_options = (
        [o for o in raw_options if isinstance(o, dict)]
        if isinstance(raw_options, list) else []
    )

    return EVStatus(
        battery_level=_safe_int(ev.get("soc", 0)),
        range_climate_on=_safe_int(ev.get("evRange", 0)),
        range_climate_off=_safe_int(ev.get("evRange", 0)) + _safe_int(ev.get("evClimateOffRange", 0)),
        total_range=total_range,
        distance_unit=distance_unit,
        speed_unit=speed_unit,
        temp_unit=temp_unit,
        charge_status=_normalize_charge_status(ev.get("chargeStatus")),
        plug_status=ev.get("plugStatus", "unknown"),
        home_away=ev.get("homeAway", "unknown").lower()
            if ev.get("homeAway", "unknown").lower() in ("home", "away")
            else "unknown",
        charge_limit_home=_safe_int(ev.get("chargeLimitHome", 0)),
        charge_limit_away=_safe_int(ev.get("chargeLimitAway", 0)),
        climate_active=_optional_bool(climate_status.get("isActive")),
        cabin_temp=_safe_optional_int(dashboard.get("temperature", {}).get("cabin", {}).get("value")),
        interior_temp=_safe_optional_int(ev.get("intTemp")),
        odometer=_safe_int(dashboard.get("odometer", {}).get("value", 0)),
        latitude=_dms_to_decimal(coord.get("latitude", "")),
        longitude=_dms_to_decimal(coord.get("longitude", "")),
        timestamp=dashboard.get("timestamp", ""),
        doors_locked=all(
            door.get("lockState") == "lock"
            for key, door in dashboard.get("doorStatus", {}).items()
            if "lockState" in door
        ),
        all_doors_closed=all(
            door.get("openState") == "closed"
            for door in dashboard.get("doorStatus", {}).values()
            if isinstance(door, dict)
        ),
        all_windows_closed=all(
            w.get("closeState") == "closed"
            for w in dashboard.get("windowStatus", {}).values()
            if isinstance(w, dict)
        ),
        lights_on=any(
            light.get("lightState") == "on"
            for light in dashboard.get("lightStatus", {}).values()
            if isinstance(light, dict)
        ),
        headlights=dashboard.get("lightStatus", {}).get("headlights", {}).get("lightState", "unknown"),
        parking_lights=dashboard.get("lightStatus", {}).get("parkingLights", {}).get("lightState", "unknown"),
        ignition=ev.get("igStatus", "unknown"),
        charge_mode=ev.get("chargeMode", "unknown"),
        time_to_charge=_safe_int(ev.get("timeToTargetSoc", 0)),
        hood_open=dashboard.get("doorStatus", {}).get("hood", {}).get("openState", "unknown") != "closed",
        trunk_open=dashboard.get("doorStatus", {}).get("trunk", {}).get("openState", "unknown") != "closed",
        warning_lamps=[
            msg.get("lampName", "")
            for msg in dashboard.get("warningLamps", {}).get("messages", [])
            if msg.get("condition") == "ON"
        ],
        speed=_safe_float(gps.get("velocity", {}).get("value", 0)),
        climate_temp=_normalize_climate_temp(ev.get("acTempVal")),
        climate_target_temp=_safe_optional_float(ev.get("acTempCelsiusVal")),
        climate_duration=_parse_climate_duration(ev.get("acDurationSetting")),
        climate_defrost=_parse_auto_defrost(ev.get("acDefAutoSetting")),
        climate_remaining_time=_safe_optional_int(climate_status.get("remainingTimeInMinutes")),
        climate_can_be_enabled=_optional_bool(climate_status.get("canBeEnabled")),
        climate_total_time=_parse_climate_total_time(ev.get("acTotalTime")),
        climate_max_extension_time=_safe_int(climate_control.get("maxExtensionTimeInMinutes")),
        climate_current_extension_time=_safe_int(climate_control.get("currentExtensionTimeInMinutes")),
        climate_can_be_extended_multiple_times=_optional_bool(
            climate_control.get("canBeExtendedMultipleTimes")),
        climate_extension_options=extension_options,
        has_fuel=has_fuel,
        fuel_level=fuel_level,
        fuel_range=fuel_range,
    )


def parse_charge_schedule(dashboard: dict) -> list[dict]:
    """Parse charge prohibition schedule from a dashboard response."""
    ev = dashboard.get("evStatus", {})
    raw = ev.get("chargeProhibitionTimerSettings", [])
    rules = []
    for entry in raw:
        cmd = entry.get("chargeProhibitionTimerCommand", "off").lower()
        enabled = cmd not in ("off", "")
        days_str = entry.get("chargeProhibitionDayOfWeek", "")
        days = [d.strip() for d in days_str.split(",") if d.strip()] if days_str else []
        opts = entry.get("chargeProhibitionTimerOption", {})
        rules.append({
            "enabled": enabled,
            "days": days,
            "location": entry.get("chargeProhibitionLocation", "home").lower(),
            "start_time": _format_hhmm(opts.get("chargeProhibitionStartTime", "0000")),
            "end_time": _format_hhmm(opts.get("chargeProhibitionEndTime", "0000")),
        })
    return rules


def _empty_climate_timer() -> dict:
    return {"enabled": False, "days": [], "start_time": "00:00"}


def _climate_timer_start_time(raw) -> str:
    """Read acStartTime1 the way the app does: "HHMM", with overflow carried over."""
    if not isinstance(raw, str) or raw in ("unknown", "9999"):
        return "00:00"
    hours = _js_parse_int(raw[0:2])
    minutes = _js_parse_int(raw[2:4])
    if hours is None or minutes is None:
        return "00:00"
    total = (hours * 60 + minutes) % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"


def _parse_climate_timer(entry) -> dict:
    """Parse one acTimerSettings entry; anything but an "ON" entry is empty."""
    if not isinstance(entry, dict) or entry.get("acTimerCommand") != "ON":
        return _empty_climate_timer()
    raw_days = entry.get("acDayOfWeek")
    days: list[str] = []
    if isinstance(raw_days, str) and raw_days not in ("invalid", "unknown"):
        days = [day for day in raw_days.split(",") if day in _SCHEDULE_DAYS]
    raw_option = entry.get("acTimerOption")
    option = raw_option if isinstance(raw_option, dict) else {}
    return {
        "enabled": True,
        "days": days,
        "start_time": _climate_timer_start_time(option.get("acStartTime1")),
    }


def _normalize_schedule_time(value) -> str:
    """Return a schedule time given as "HH:MM" or "HHMM" as "HH:MM"."""
    text = value.replace(":", "") if isinstance(value, str) else ""
    if len(text) != 4 or any(ch not in "0123456789" for ch in text):
        raise ValueError(f"start_time must be HH:MM, got {value!r}")
    hours, minutes = int(text[:2]), int(text[2:])
    if hours > 23 or minutes > 59:
        raise ValueError(f"start_time must be HH:MM, got {value!r}")
    return f"{hours:02d}:{minutes:02d}"


def _apply_climate_schedule_rule(entry: dict, rule: dict) -> dict:
    """Return entry with the changes in rule applied."""
    if not isinstance(rule, dict):
        raise ValueError("Each climate schedule rule must be a dict")
    result = dict(entry)
    if "days" in rule:
        days = rule["days"]
        if isinstance(days, str):
            days = [day.strip() for day in days.split(",") if day.strip()]
        if not isinstance(days, list) or any(day not in _SCHEDULE_DAYS for day in days):
            raise ValueError(f"days must be among {list(_SCHEDULE_DAYS)}, got {rule['days']!r}")
        result["days"] = list(days)
    if "start_time" in rule:
        result["start_time"] = _normalize_schedule_time(rule["start_time"])
    if "enabled" in rule:
        if not isinstance(rule["enabled"], bool):
            raise ValueError("enabled must be True or False")
        result["enabled"] = rule["enabled"]
    elif "days" in rule or "start_time" in rule:
        result["enabled"] = True
    return result


def _schedule_minutes(entry: dict) -> list[int]:
    """Return the entry's start times as minutes from the start of a Sunday-first week."""
    hours, minutes = (int(part) for part in entry["start_time"].split(":"))
    return [_SCHEDULE_DAYS[day] * 24 * 60 + hours * 60 + minutes for day in entry["days"]]


def _climate_entries_too_close(entry: dict, other: dict) -> bool:
    """Return whether two entries start less than 40 minutes apart.

    Like the app, the week runs from Sunday to Saturday and doesn't wrap.
    """
    return any(
        abs(mine - theirs) < _SCHEDULE_MIN_GAP_MINUTES
        for mine in _schedule_minutes(entry)
        for theirs in _schedule_minutes(other)
    )


def parse_climate_schedule(dashboard: dict) -> list[dict]:
    """Parse the climate schedule from a dashboard response, as the app does.

    Returns at least seven entries: the reported ones replace empty entries in
    order. Only an entry whose acTimerCommand is exactly "ON" is enabled; any
    other entry is empty (disabled, no days, 00:00).
    """
    rules = [_empty_climate_timer() for _ in range(7)]
    ev = dashboard.get("evStatus")
    raw = ev.get("acTimerSettings") if isinstance(ev, dict) else None
    if isinstance(raw, list):
        for index, entry in enumerate(raw):
            parsed = _parse_climate_timer(entry)
            if index < len(rules):
                rules[index] = parsed
            else:
                rules.append(parsed)
    return rules


def compute_trip_stats(rows: list[dict], period: str = "month",
                       fuel_type: str = "", distance_unit: str = "km") -> dict:
    """Compute aggregated statistics from a list of trip dicts.

    Args:
        rows: List of trip dicts (as returned by get_all_trips).
        period: Label for the period (e.g. "day", "week", "month").
        fuel_type: Vehicle fuel type (e.g. "E" for electric). Used to set consumption_unit.
        distance_unit: Distance unit from the vehicle (e.g. "km" or "miles").

    Returns:
        Dict with aggregated stats.
    """
    count = len(rows)
    distance_unit = _normalize_distance_unit(distance_unit)
    is_imperial = distance_unit == "miles"
    total_km = sum(_safe_float(r.get("Mileage")) for r in rows)
    total_min = sum(_safe_float(r.get("DriveTime")) for r in rows)
    avg_speed = sum(_safe_float(r.get("AveSpeed")) for r in rows) / count if count else 0
    max_speed = max((_safe_float(r.get("MaxSpeed")) for r in rows), default=0)

    if is_imperial:
        # AveFuelEconomy is distance-per-fuel (mpg, mi/kWh): the correct
        # rollup is total_distance / sum(distance / efficiency), not a
        # distance-weighted average of the per-trip ratios.
        fuel_used = 0.0
        distance_counted = 0.0
        for r in rows:
            eff = _safe_float(r.get("AveFuelEconomy"))
            dist = _safe_float(r.get("Mileage"))
            if eff > 0:
                fuel_used += dist / eff
                distance_counted += dist
        avg_consumption = distance_counted / fuel_used if fuel_used > 0 else 0.0
    elif total_km > 0:
        # AveFuelEconomy is fuel-per-distance (L/100km, kWh/100km):
        # distance-weighted average gives the correct overall rate.
        avg_consumption = sum(
            _safe_float(r.get("AveFuelEconomy")) * _safe_float(r.get("Mileage"))
            for r in rows
        ) / total_km
    else:
        avg_consumption = 0.0

    actual_dates = sorted(set(r.get("OneTripDate", "")[:10] for r in rows))
    speed_unit = f"{distance_unit}/h"
    consumption_unit = consumption_unit_for(fuel_type, distance_unit)
    return {
        "period": period,
        "start_date": actual_dates[0] if actual_dates else "",
        "end_date": actual_dates[-1] if actual_dates else "",
        "trips": count,
        "total_distance": round(total_km, 1),
        "total_minutes": round(total_min, 1),
        "avg_distance_per_trip": round(total_km / count, 1) if count else 0,
        "avg_min_per_trip": round(total_min / count, 1) if count else 0,
        "avg_speed": round(avg_speed, 1),
        "max_speed": round(max_speed, 1),
        "avg_consumption": round(avg_consumption, 1),
        "distance_unit": distance_unit,
        "speed_unit": speed_unit,
        "consumption_unit": consumption_unit,
    }
