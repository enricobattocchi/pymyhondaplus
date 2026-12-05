"""CLI entry point for pymyhondaplus."""

import argparse
import csv
import dataclasses
import getpass
import importlib.metadata
import json
import logging
import os
import sys
import threading
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

try:
    import argcomplete
except ImportError:
    argcomplete = None  # type: ignore[assignment]

from .api import (
    DEFAULT_TOKEN_FILE,
    CarLocation,
    HondaAPI,
    HondaAPIError,
    HondaAuthError,
    compute_trip_stats,
    consumption_unit_for,
    parse_ev_status,
)
from .auth import DEFAULT_DEVICE_KEY_FILE, DeviceKey, HondaAuth
from .http import DEFAULT_REQUEST_TIMEOUT
from .storage import get_storage
from .translations import (
    CHARGE_MODE_FALLBACK_MAP,
    CHARGE_MODE_MAP,
    CHARGE_STATUS_MAP,
    IG_STATUS_MAP,
    PLUG_STATUS_MAP,
    TEMP_UNIT_MAP,
    get_translator,
)

WATCH_FIELDS = {
    "battery_level": ("Battery", "%"),
    "range_climate_on": ("Range (climate)", " {dist}"),
    "range_climate_off": ("Range", " {dist}"),
    "charge_status": ("Charge", ""),
    "plug_status": ("Plug", ""),
    "time_to_charge": ("ETA", " min"),
    "fuel_level": ("Fuel", "%"),
    "fuel_range": ("Fuel range", " {dist}"),
    "climate_active": ("Climate", ""),
    "cabin_temp": ("Cabin", " {temp}"),
    "interior_temp": ("Interior", " {temp}"),
    "ignition": ("Ignition", ""),
    "speed": ("Speed", " {speed}"),
    "doors_locked": ("Doors", ""),
    "lights_on": ("Lights", ""),
    "home_away": ("Location", ""),
}

FUEL_FIELDS = ("fuel_level", "fuel_range")


def _parse_interval(s: str) -> int:
    """Parse interval string like '5m', '30s', '2h', '120' to seconds."""
    s = s.strip().lower()
    if s.endswith("h"):
        return int(s[:-1]) * 3600
    if s.endswith("m"):
        return int(s[:-1]) * 60
    if s.endswith("s"):
        return int(s[:-1])
    return int(s)


def _watch_fields(ev) -> dict:
    """Return the watch fields, without the fuel ones when the vehicle has no fuel data."""
    if ev.get("has_fuel"):
        return WATCH_FIELDS
    return {k: v for k, v in WATCH_FIELDS.items() if k not in FUEL_FIELDS}


def _format_watch_fields(ev, fields: dict, prev=None, t=None) -> str:
    """Format changed fields for watch output. If prev is None, format all fields."""
    if t is None:
        t = get_translator()
    raw_temp = ev.get("temp_unit", "c")
    units = {
        "dist": ev.get("distance_unit", "km"),
        "speed": ev.get("speed_unit", "km/h"),
        "temp": TEMP_UNIT_MAP.get(raw_temp, raw_temp),
    }
    parts = []
    for key, (label, suffix) in fields.items():
        val = ev.get(key)
        if val is None:
            if prev is not None and prev.get(key) is not None:
                parts.append(f"{label}: {t('unknown')}")
            continue
        if prev is not None and prev.get(key) == val:
            continue
        val = _translate_field(key, val, t)
        parts.append(f"{label}: {val}{suffix.format_map(units)}")
    return "  ".join(parts)


def _translate_field(key, val, t):
    """Translate a single status field value."""
    if key == "charge_mode":
        tkey = CHARGE_MODE_MAP.get(val) or CHARGE_MODE_FALLBACK_MAP.get(val)
        return t(tkey, raw=val) if tkey else val
    if key == "charge_status":
        tkey = CHARGE_STATUS_MAP.get(val)
        return t(tkey, raw=val) if tkey else val
    if key == "plug_status":
        tkey = PLUG_STATUS_MAP.get(val)
        return t(tkey, raw=val) if tkey else val
    if key == "ignition":
        tkey = IG_STATUS_MAP.get(val)
        return t(tkey, raw=val) if tkey else val
    if key == "climate_active":
        if val is None:
            return t("unknown")
        return t("on") if val else t("off")
    if key == "doors_locked":
        return t("locked") if val else t("unlocked")
    return val


def _to_camel_case(name: str) -> str:
    """Convert snake_case to CamelCase. Already CamelCase names pass through."""
    if "_" not in name:
        return name
    return "".join(p.title() for p in name.split("_"))


def _format_ts(s, local: bool) -> str:
    """Render an ISO-8601 UTC timestamp in local time when local=True; else pass through.

    Date-only or non-ISO strings are returned unchanged. The output shape matches the
    default UTC form (`YYYY-MM-DDTHH:MM:SS±HH:MM`) so it round-trips through `_to_utc_iso`.
    """
    if not local or not s or "T" not in str(s):
        return s
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return s
    return dt.astimezone().isoformat(timespec="seconds")


def _to_utc_iso(s: str) -> str:
    """Normalize an ISO-8601 timestamp to UTC ('+00:00') for Honda's API.

    Accepts already-UTC strings or any other offset (e.g. local-tz output from `trips --local-tz`).
    Returns the input unchanged if it can't be parsed; the API will then surface its own error.
    """
    try:
        return datetime.fromisoformat(s).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    except (ValueError, TypeError):
        return s


def _month_starts_for_period(start_date: date, end_date: date) -> list[str]:
    """Return month-start timestamps covering the inclusive date range."""
    month_starts = []
    current = start_date.replace(day=1)
    last = end_date.replace(day=1)
    while current <= last:
        month_starts.append(current.strftime("%Y-%m-%dT00:00:00.000Z"))
        if current.month == 12:
            current = current.replace(year=current.year + 1, month=1)
        else:
            current = current.replace(month=current.month + 1)
    return month_starts


def _resolve_vehicle(api: HondaAPI, vin_arg: str | None) -> tuple[str | None, int]:
    """Resolve the target vehicle VIN, returning (vin, exit_code)."""
    if not vin_arg:
        default = api.tokens.default_vin
        if default:
            return default, 0
        if api.tokens.vehicles:
            print("Multiple vehicles on account. Please specify one with --vin:", file=sys.stderr)
            for vehicle in api.tokens.vehicles:
                label = vehicle["name"] or vehicle["vin"]
                plate = f" ({vehicle['plate']})" if vehicle["plate"] else ""
                print(f"  {vehicle['vin']}  {label}{plate}", file=sys.stderr)
            return None, 1
        print("No VIN specified. Use --vin, set HONDA_VIN, or re-login to auto-detect.", file=sys.stderr)
        return None, 1

    return api.tokens.resolve_vin(vin_arg) or vin_arg, 0


def _get_vehicle_display_context(api: HondaAPI, vin: str, args: argparse.Namespace) -> dict | None:
    """Return vehicle info and print the current header when needed."""
    vehicle_info = next((vehicle for vehicle in api.tokens.vehicles if vehicle["vin"] == vin), None)
    if not args.json and not getattr(args, "csv", False):
        if vehicle_info:
            label = vehicle_info["name"] or vin
            plate = f" ({vehicle_info['plate']})" if vehicle_info.get("plate") else ""
            print(f"[{label}{plate}]", file=sys.stderr)
        else:
            print(f"[{vin}]", file=sys.stderr)
        print(file=sys.stderr)
    return vehicle_info


def _resolve_trip_units(
    api: HondaAPI, vin: str, vehicle_info: dict | None,
) -> tuple[str, str]:
    """Read the vehicle's distance_unit (from the cached dashboard) and
    derive the matching consumption_unit. Used by trips / trip-stats so
    that imperial-locale accounts (UK) get mi / mph / mpg / mi/kWh
    labels instead of the metric defaults."""
    distance_unit = "km"
    try:
        ev = parse_ev_status(api.get_dashboard_cached(vin))
        distance_unit = ev.get("distance_unit", "km")
    except HondaAPIError:
        pass
    fuel_type = (vehicle_info or {}).get("fuel_type", "")
    return distance_unit, consumption_unit_for(fuel_type, distance_unit)


def _wait_command(api: HondaAPI, timeout: int, cmd_id: str, label: str) -> int:
    """Wait for a remote command and return an exit code."""
    t = get_translator()
    with _Spinner(label):
        result = api.wait_for_command(cmd_id, timeout=timeout)
    if result.success:
        print(f"{label}: {t('cmd_done')}")
        return 0
    elif not result.complete and result.status == "no_command_id":
        print(f"{label}: {t('cmd_failed')}", file=sys.stderr)
        return 1
    elif result.timed_out:
        print(f"{label}: {t('cmd_timed_out')}", file=sys.stderr)
        return 1
    else:
        reason = result.reason or result.status
        print(f"{label}: {t('cmd_failed')} ({reason})", file=sys.stderr)
        return 1


def _confirm_command(args: argparse.Namespace) -> int | None:
    """Prompt for destructive commands, returning 0 if aborted."""
    if args.command in CONFIRM_COMMANDS and not getattr(args, "yes", False) and sys.stdin.isatty():
        if not _confirm(args.command):
            t = get_translator()
            print(t("aborted"))
            return 0
    return None


def _get_dashboard(api: HondaAPI, vin: str, fresh: bool, json_mode: bool = False) -> dict:
    """Fetch dashboard data with user-facing feedback for --fresh failures."""
    if not fresh:
        return api.get_dashboard(vin)

    with _Spinner(get_translator()("cmd_refreshing")):
        command_id = api.refresh_dashboard(vin)
        result = api.wait_for_command(command_id, timeout=90)
    dashboard = api.get_dashboard_cached(vin)

    if not result.success and not json_mode:
        _print_refresh_failed(dashboard, result)

    return dashboard


def _print_refresh_failed(dashboard: dict, result) -> None:
    """Print a user-facing message when a fresh-data refresh did not succeed."""
    ts = dashboard.get("timestamp", "unknown")
    if result.timed_out:
        print(f"Refresh failed: car did not respond. Showing cached data from {ts}.",
              file=sys.stderr)
    else:
        reason = result.reason or result.status
        print(f"Refresh failed ({reason}). Showing cached data from {ts}.",
              file=sys.stderr)
    print(file=sys.stderr)


def _handle_status_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the status command, preserving current CLI behavior."""
    if args.watch:
        interval = _parse_interval(args.watch)
        print(f"Watching every {args.watch} (Ctrl+C to stop)\n")
        t = get_translator()
        prev_ev = None
        try:
            while True:
                dashboard = _get_dashboard(api, vin, fresh=args.fresh, json_mode=args.json)
                ev = api.get_ev_status(vin, dashboard)
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if args.json:
                    print(json.dumps(dataclasses.asdict(ev)), flush=True)
                else:
                    line = _format_watch_fields(ev, _watch_fields(ev), prev_ev, t)
                    if line:
                        print(f"{ts}  {line}", flush=True)
                prev_ev = ev
                time.sleep(interval)
        except KeyboardInterrupt:
            print()
        return 0

    dashboard = _get_dashboard(api, vin, fresh=args.fresh, json_mode=args.json)
    if args.json:
        print(json.dumps(dashboard, indent=2))
        return 0

    ev = api.get_ev_status(vin, dashboard)
    t = get_translator()
    du = ev['distance_unit']
    su = ev['speed_unit']
    tu = TEMP_UNIT_MAP.get(ev['temp_unit'], ev['temp_unit'])
    home = t("home")
    away = t("away")

    rows = [
        (t("ignition_label"), _translate_field('ignition', ev['ignition'], t)),
        (t("speed_label"), f"{ev['speed']} {su}"),
        (t("battery_label"), f"{ev['battery_level']}%"),
        (t("climate_on_label"), f"{ev['range_climate_on']} {du}"),
        (t("climate_off_label"), f"{ev['range_climate_off']} {du}"),
        (t("charge_status_label"), _translate_field('charge_status', ev['charge_status'], t)),
        (t("charge_speed_label"), _translate_field('charge_mode', ev['charge_mode'], t)),
        (t("plug_status_label"), _translate_field('plug_status', ev['plug_status'], t)),
    ]
    if ev['time_to_charge']:
        rows.append((t("time_remaining_label"), f"{ev['time_to_charge']} {t('mins')}"))
    if ev['has_fuel']:
        rows.append((t("fuel_label"), f"{ev['fuel_level']}%"))
        rows.append((t("fuel_range_label"), f"{ev['fuel_range']} {du}"))
    rows += [
        (t("location_label"), t("home") if ev['home_away'] == "home" else t("away_location", raw=ev['home_away'])),
        (t("coordinates_label"), f"{ev['latitude']:.6f}, {ev['longitude']:.6f}"),
        (t("charge_limit_label"), f"{ev['charge_limit_home']}% ({home}) / {ev['charge_limit_away']}% ({away})"),
        (t("climate_label"), _translate_field('climate_active', ev['climate_active'], t)),
        *_target_temp_rows(ev, t, _vehicle_ui_config(api, vin)),
        (t("cabin_temp_label"), _temp_text(ev['cabin_temp'], tu, t)),
        (t("interior_temp_label"), _temp_text(ev['interior_temp'], tu, t)),
        (t("odometer_label"), f"{ev['odometer']} {du}"),
        (t("doors_label"), t("locked") if ev['doors_locked'] else t("unlocked")),
        (t("bonnet_label"), t("open") if ev['hood_open'] else t("closed")),
        (t("boot_label"), t("open") if ev['trunk_open'] else t("closed")),
        (t("lights_on") if ev['lights_on'] else None, None),
    ]
    if ev['warning_lamps']:
        rows.append((t("warnings_label"), ", ".join(ev['warning_lamps'])))
    rows.append((t("timestamp_label"), _format_ts(ev['timestamp'], args.local_tz)))

    # Separate labeled rows from standalone flags
    labeled = [(lbl, val) for lbl, val in rows if val is not None]
    standalone = [lbl for lbl, val in rows if val is None and lbl is not None]

    w = max(len(label) for label, _ in labeled)
    for label, value in labeled:
        print(f"{label + ':':<{w + 2}}{value}")
    for line in standalone:
        print(line)
    return 0


def _handle_location_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the location command.

    Reads the dashboard's ``gpsData`` (cached, or freshly refreshed via
    ``--fresh``). For the official-app's Car Finder behaviour (last GPS
    fix the TCU recorded, with truthful fix-time), use the ``find-car``
    command instead.
    """
    dashboard = _get_dashboard(api, vin, fresh=args.fresh, json_mode=args.json)
    gps = dashboard.get("gpsData", {})
    if args.json:
        print(json.dumps(gps, indent=2))
        return 0

    ev = parse_ev_status(dashboard)
    print(f"Latitude:  {ev['latitude']:.6f}")
    print(f"Longitude: {ev['longitude']:.6f}")
    print(f"Speed:     {ev['speed']} {ev['speed_unit']}")
    print(f"Timestamp: {_format_ts(gps.get('dtTime', ev['timestamp']), args.local_tz)}")
    return 0


def _handle_find_car_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the find-car command.

    Calls Honda's ``/tsp/car-location`` endpoint (the same one the official
    app's Car Finder uses) and reports the TCU's last GPS fix with its
    actual fix-time. The position can differ from the dashboard's
    location: car-location is the last fix the TCU itself recorded, which
    may be tens of metres from the parked-spot reality (degraded GPS at
    parking, indoor reception, etc.). The fix-time, however, is truthful.
    """
    with _Spinner(get_translator()("cmd_refreshing")):
        command_id = api.refresh_location(vin)
        result = api.wait_for_command(command_id, timeout=90)
    if not result.success:
        if result.timed_out:
            print("Car Finder: car did not respond.", file=sys.stderr)
        else:
            print(
                f"Car Finder failed: {result.reason or result.status}",
                file=sys.stderr,
            )
        return 1
    loc = CarLocation.from_command_result(result)
    if loc is None:
        print("Car Finder: no GPS payload in response.", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({
            "latitude": loc.latitude,
            "longitude": loc.longitude,
            "dtTime": loc.timestamp,
            "speed": loc.speed,
            "speed_unit": loc.speed_unit,
            "courseHeading": loc.course_heading,
            "ignition": loc.ignition,
        }, indent=2))
        return 0
    print(f"Latitude:  {loc.latitude:.6f}")
    print(f"Longitude: {loc.longitude:.6f}")
    print(f"Speed:     {loc.speed} {loc.speed_unit}")
    print(f"Heading:   {loc.course_heading}")
    print(f"Ignition:  {loc.ignition}")
    print(f"Timestamp: {_format_ts(loc.timestamp, args.local_tz)}")
    return 0


def _temp_text(value, unit: str, t) -> str:
    """Format a temperature reading, or the translated unknown label when it's missing."""
    return t("unknown") if value is None else f"{value} {unit}"


def _defrost_text(value, t) -> str:
    """Format the auto defrost setting, or the translated unknown label when it's missing."""
    if value is None:
        return t("unknown")
    return t("climate_defrost_on") if value else t("climate_defrost_off")


def _vehicle_ui_config(api: HondaAPI, vin: str):
    """Return the stored UI configuration for vin, or None."""
    for vehicle in api.tokens.vehicles:
        if vehicle["vin"] == vin:
            return getattr(vehicle, "ui_config", None)
    return None


def _uses_specific_temperature(api: HondaAPI, vin: str) -> bool:
    """Return whether the stored vehicle sets climate in degrees instead of presets."""
    for vehicle in api.tokens.vehicles:
        if vehicle["vin"] == vin:
            capabilities = getattr(vehicle, "capabilities", None)
            return bool(getattr(capabilities, "specific_temperature", False))
    return False


def _climate_preset_text(preset: str, t) -> str:
    """Return the climate preset (cooler, normal, hotter) in the app's words."""
    if preset in ("cooler", "normal", "hotter"):
        return t(f"climate_preset_{preset}")
    return t("unknown")


def _climate_setting_rows(api: HondaAPI, vin: str, ev, t) -> list[tuple[str, str]]:
    """Return the temperature in degrees or the preset, as the app's settings screen does.

    The app chooses by the vehicle's capability, not by what the dashboard
    reports.
    """
    if not _uses_specific_temperature(api, vin):
        return [(t("climate_preset_label"), _climate_preset_text(ev['climate_temp'], t))]
    rows = _target_temp_rows(ev, t, _vehicle_ui_config(api, vin))
    return rows or [(t("target_temp_label"), t("unknown"))]


def _target_temp_rows(ev, t, ui_config=None) -> list[tuple[str, str]]:
    """Return the target temperature row on vehicles that report a value in degrees.

    Like the app, a value at the minimum or maximum shows "Lo" or "Hi"; the
    CLI adds the value in brackets.
    """
    target = ev.get("climate_target_temp")
    if target is None:
        return []
    text = f"{target} °C"
    limit = None if ui_config is None else ui_config.climate_temperature_limit(target)
    if limit is not None:
        text = f"{t('temp_' + limit)} ({text})"
    return [(t("target_temp_label"), text)]


def _handle_climate_start_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the climate-start command.

    Values the user doesn't give are left to the library, which takes them
    from the dashboard as the app does.
    """
    t = get_translator()
    label = t("cmd_climate_start")
    details = []
    if args.temperature is not None:
        details.append(f"{args.temperature} °C")
    if args.defrost is not None:
        details.append(f"{t('defrost_label')}: {_defrost_text(args.defrost, t)}")
    if details:
        label = f"{label} ({', '.join(details)})"
    return _wait_command(
        api, args.timeout,
        api.remote_climate_start(vin, temperature=args.temperature, defrost=args.defrost),
        label,
    )


def _wait_unless_unchanged(api: HondaAPI, timeout: int, cmd_id: str, label: str) -> int:
    """Wait for a command, or report that there was nothing to send."""
    if not cmd_id:
        print(f"{label}: {get_translator()('cmd_no_change')}")
        return 0
    return _wait_command(api, timeout, cmd_id, label)


def _handle_climate_extend_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the climate-extend command."""
    return _wait_command(
        api, args.timeout,
        api.remote_climate_extend(vin, args.minutes),
        f"{get_translator()('cmd_climate_extend')} (+{args.minutes} {get_translator()('mins')})",
    )


def _duration_text(value, t) -> str:
    """Format a climate duration: minutes, "not specified" (-1), or unknown (None)."""
    if value is None:
        return t("unknown")
    if value == -1:
        return t("not_specified")
    return f"{value} {t('mins')}"


def _handle_climate_settings_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the climate-settings command, preserving current CLI behavior."""
    dashboard = _get_dashboard(api, vin, fresh=args.fresh, json_mode=args.json)
    ev = api.get_ev_status(vin, dashboard)
    if args.json:
        print(json.dumps({
            "active": ev["climate_active"],
            "temp": ev["climate_temp"],
            "target_temp": ev.get("climate_target_temp"),
            "duration": ev["climate_duration"],
            "defrost": ev["climate_defrost"],
            "cabin_temp": ev["cabin_temp"],
            "interior_temp": ev["interior_temp"],
            "temp_unit": ev["temp_unit"],
        }, indent=2))
        return 0

    t = get_translator()
    tu = TEMP_UNIT_MAP.get(ev['temp_unit'], ev['temp_unit'])
    rows = [
        (t("climate_label"), _translate_field('climate_active', ev['climate_active'], t)),
        *_climate_setting_rows(api, vin, ev, t),
        (t("climate_duration_label"), _duration_text(ev['climate_duration'], t)),
        (t("defrost_label"), _defrost_text(ev['climate_defrost'], t)),
        (t("climate_current_temp_label"), _temp_text(ev['cabin_temp'], tu, t)),
        (t("interior_temp_label"), _temp_text(ev['interior_temp'], tu, t)),
    ]
    w = max(len(label) for label, _ in rows)
    for label, value in rows:
        print(f"{label + ':':<{w + 2}}{value}")
    return 0


def _handle_climate_settings_set_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the climate-settings-set command.

    Settings the user doesn't give keep the values the dashboard reports.
    """
    t = get_translator()
    details = []
    if args.temp is not None:
        details.append(_climate_preset_text(args.temp, t))
    if args.temperature is not None:
        details.append(f"{args.temperature} °C")
    if args.duration is not None:
        details.append(_duration_text(args.duration, t))
    if args.defrost is not None:
        details.append(f"{t('defrost_label')}: {_defrost_text(args.defrost, t)}")
    label = t("cmd_climate_settings")
    if details:
        label = f"{label} ({', '.join(details)})"
    return _wait_unless_unchanged(
        api, args.timeout,
        api.set_climate_settings(vin, temp=args.temp, duration=args.duration,
                                 defrost=args.defrost, temperature=args.temperature),
        label,
    )


def _handle_charge_limit_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the charge-limit command, preserving current CLI behavior."""
    return _wait_command(
        api, args.timeout,
        api.set_charge_limit(vin, home=args.home, away=args.away),
        f"{get_translator()('cmd_charge_limit')} ({args.home}% home, {args.away}% away)",
    )


def _handle_trip_detail_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the trip-detail command, preserving current CLI behavior."""
    # Normalize positional args to UTC so users can paste either UTC or local-tz strings
    # (the latter come from `trips --local-tz` output). Honda's endpoint expects UTC.
    start = _to_utc_iso(args.start_time)
    end = _to_utc_iso(args.end_time)
    try:
        locs = api.get_trip_locations(vin, start, end)
    except HondaAPIError as e:
        print(f"Failed to fetch trip detail: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(locs, indent=2))
        return 0
    print("Start:")
    print(f"  Time:      {_format_ts(locs.get('start_time', 'N/A'), args.local_tz)}")
    print(f"  Location:  {locs.get('start_lat', 'N/A')}, {locs.get('start_lon', 'N/A')}")
    print("End:")
    print(f"  Time:      {_format_ts(locs.get('end_time', 'N/A'), args.local_tz)}")
    print(f"  Location:  {locs.get('end_lat', 'N/A')}, {locs.get('end_lon', 'N/A')}")
    return 0


def _handle_charge_schedule_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the charge-schedule command, preserving current CLI behavior."""
    schedule = api.get_charge_schedule(vin, fresh=args.fresh)
    if args.json:
        print(json.dumps(schedule, indent=2))
        return 0

    has_rules = False
    for i, rule in enumerate(schedule, 1):
        if rule["enabled"]:
            has_rules = True
            days = ",".join(rule["days"])
            print(f"Rule {i}: {days}  {rule['start_time']}-{rule['end_time']}  ({rule['location']})")
    if not has_rules:
        print("No charge prohibition schedule set.")
    return 0


def _handle_climate_schedule_command(api: HondaAPI, vin: str, args: argparse.Namespace) -> int:
    """Handle the climate-schedule command, preserving current CLI behavior."""
    schedule = api.get_climate_schedule(vin, fresh=args.fresh)
    if args.json:
        print(json.dumps(schedule, indent=2))
        return 0

    t = get_translator()
    has_rules = False
    for i, rule in enumerate(schedule, 1):
        if rule["enabled"]:
            has_rules = True
            days = ",".join(t(f"day_{day}", raw=day) for day in rule["days"])
            print(f"{t('climate_schedule_heading').format(number=i)}: {days}  {rule['start_time']}")
    if not has_rules:
        print(t("climate_schedule_empty"))
    return 0


def _handle_role_restricted_schedule_error(role: str, feature: str, exc: HondaAPIError) -> int:
    """Preserve current messaging for schedule features unavailable to non-primary users."""
    if role and role != "primary":
        print(f"{feature} is not available for {role} users.")
        return 0
    else:
        raise exc


def _handle_charge_schedule_set_command(api: HondaAPI, vin: str, args: argparse.Namespace, vehicle_info: dict | None) -> int:
    """Handle the charge-schedule-set command, preserving current CLI behavior."""
    try:
        current = api.get_charge_schedule(vin)
        rules = []
        for i in range(2):
            if i < len(current):
                rules.append(current[i])
            else:
                rules.append({"enabled": False})

        idx = args.rule - 1
        rules[idx] = {
            "enabled": True,
            "days": args.days,
            "location": args.location,
            "start_time": args.start,
            "end_time": args.end,
        }
        return _wait_command(
            api, args.timeout,
            api.set_charge_schedule(vin, rules),
            f"{get_translator()('cmd_charge_schedule')} {args.rule}",
        )
    except HondaAPIError as exc:
        return _handle_role_restricted_schedule_error((vehicle_info or {}).get("role", ""), "Charge schedule", exc)


def _handle_charge_schedule_clear_command(api: HondaAPI, vin: str, args: argparse.Namespace, vehicle_info: dict | None) -> int:
    """Handle the charge-schedule-clear command, preserving current CLI behavior."""
    try:
        return _wait_command(
            api, args.timeout,
            api.set_charge_schedule(vin, []),
            get_translator()("cmd_charge_schedule_clear"),
        )
    except HondaAPIError as exc:
        return _handle_role_restricted_schedule_error((vehicle_info or {}).get("role", ""), "Charge schedule", exc)


def _handle_climate_schedule_set_command(api: HondaAPI, vin: str, args: argparse.Namespace, vehicle_info: dict | None) -> int:
    """Handle the climate-schedule-set command; the other slots stay as they are."""
    try:
        rules: list[dict] = [{} for _ in range(args.slot - 1)]
        rules.append({
            "enabled": True,
            "days": args.days,
            "start_time": args.start,
        })
        return _wait_unless_unchanged(
            api, args.timeout,
            api.set_climate_schedule(vin, rules),
            f"{get_translator()('cmd_climate_schedule')} {args.slot}",
        )
    except HondaAPIError as exc:
        return _handle_role_restricted_schedule_error((vehicle_info or {}).get("role", ""), "Climate schedule", exc)


def _handle_climate_schedule_clear_command(api: HondaAPI, vin: str, args: argparse.Namespace, vehicle_info: dict | None) -> int:
    """Handle the climate-schedule-clear command: turn every slot off."""
    try:
        slots = len(api.get_climate_schedule(vin))
        return _wait_unless_unchanged(
            api, args.timeout,
            api.set_climate_schedule(vin, [{"enabled": False} for _ in range(slots)]),
            get_translator()("cmd_climate_schedule_clear"),
        )
    except HondaAPIError as exc:
        return _handle_role_restricted_schedule_error((vehicle_info or {}).get("role", ""), "Climate schedule", exc)


def _load_trip_rows(api: HondaAPI, vin: str, args: argparse.Namespace, vehicle_info: dict | None) -> tuple[list[dict] | None, int]:
    """Load trip rows, preserving current CLI behavior and error handling."""
    try:
        if args.all_pages or args.csv:
            return api.get_all_trips(vin, month_start=args.month), 0

        data = api.get_trips(vin, month_start=args.month, page=args.page)
        if args.json and not args.locations and not args.csv:
            print(json.dumps(data, indent=2))
            return None, 0
        payload = data.get("payload", {})
        fields = payload.get("def", [])
        rows = [dict(zip(fields, trip, strict=False)) for trip in payload.get("data", [])]
        if not args.json and not args.csv:
            print(f"Page {data.get('page', '?')}/{data.get('maxPage', '?')}")
        return rows, 0
    except HondaAPIError as e:
        role = (vehicle_info or {}).get("role", "")
        if role and role != "primary":
            print(f"Trip history is not available for {role} users.", file=sys.stderr)
        else:
            print(f"Failed to fetch trips: {e}", file=sys.stderr)
        return None, 1


def _handle_trips_command(
    api: HondaAPI, vin: str, args: argparse.Namespace, vehicle_info: dict | None, consumption_unit: str
) -> int:
    """Handle the trips command, preserving current CLI behavior."""
    rows, exit_code = _load_trip_rows(api, vin, args, vehicle_info)
    if exit_code != 0:
        return exit_code
    if rows is None:
        return 0

    if not rows:
        print("No trips found.")
        return 0

    for row in rows:
        start = row.get("StartTime", "?")
        end = row.get("EndTime", "?")
        if args.locations and start != "?" and end != "?":
            try:
                row.update(api.get_trip_locations(vin, start, end))
            except HondaAPIError:
                pass

    if args.json:
        print(json.dumps(rows, indent=2))
    elif args.csv:
        camel_rows = [{_to_camel_case(k): v for k, v in row.items()} for row in rows]
        writer = csv.DictWriter(sys.stdout, fieldnames=camel_rows[0].keys())
        writer.writeheader()
        writer.writerows(camel_rows)
    else:
        for row in rows:
            start = _format_ts(row.get('StartTime', '?'), args.local_tz)
            end = _format_ts(row.get('EndTime', '?'), args.local_tz)
            line = (f"  {row.get('OneTripDate', '?')}  {start} -> {end}  "
                    f"{row.get('Mileage', '?')}  {row.get('DriveTime', '?')} min  "
                    f"avg {row.get('AveSpeed', '?')}  max {row.get('MaxSpeed', '?')}  "
                    f"{row.get('AveFuelEconomy', '?')} {consumption_unit}")
            if "start_lat" in row:
                line += (f"\n    from {row['start_lat']},{row['start_lon']}"
                         f"  to {row['end_lat']},{row['end_lon']}")
            print(line)
    return 0


def _trip_stats_period_bounds(ref: date, period: str) -> tuple[date, date]:
    """Return inclusive period bounds for trip-stats."""
    if period == "day":
        return ref, ref
    if period == "week":
        start_date = ref - timedelta(days=ref.weekday())
        return start_date, start_date + timedelta(days=6)
    start_date = ref.replace(day=1)
    if ref.month == 12:
        end_date = ref.replace(year=ref.year + 1, month=1, day=1) - timedelta(days=1)
    else:
        end_date = ref.replace(month=ref.month + 1, day=1) - timedelta(days=1)
    return start_date, end_date


def _load_trip_stats_rows(
    api: HondaAPI, vin: str, start_date: date, end_date: date, vehicle_info: dict | None
) -> tuple[list[dict], int]:
    """Load cross-month trip rows for trip-stats, preserving current CLI behavior."""
    try:
        all_rows = []
        seen_trip_ids = set()
        for month_start in _month_starts_for_period(start_date, end_date):
            for row in api.get_all_trips(vin, month_start=month_start):
                trip_key = (
                    row.get("OneTripNo"),
                    row.get("OneTripDate"),
                    row.get("StartTime"),
                    row.get("EndTime"),
                )
                if trip_key in seen_trip_ids:
                    continue
                seen_trip_ids.add(trip_key)
                all_rows.append(row)
    except HondaAPIError as e:
        role = (vehicle_info or {}).get("role", "")
        if role and role != "primary":
            print(f"Trip history is not available for {role} users.", file=sys.stderr)
        else:
            print(f"Failed to fetch trips: {e}", file=sys.stderr)
        return [], 1

    rows = []
    for row in all_rows:
        try:
            trip_date = date.fromisoformat(row.get("OneTripDate", "")[:10])
        except (ValueError, TypeError):
            continue
        if start_date <= trip_date <= end_date:
            rows.append(row)
    return rows, 0


def _handle_trip_stats_command(
    api: HondaAPI, vin: str, args: argparse.Namespace,
    vehicle_info: dict | None, distance_unit: str,
) -> int:
    """Handle the trip-stats command, preserving current CLI behavior."""
    ref = date.fromisoformat(args.ref_date) if args.ref_date else date.today()
    start_date, end_date = _trip_stats_period_bounds(ref, args.period)
    rows, exit_code = _load_trip_stats_rows(api, vin, start_date, end_date, vehicle_info)
    if exit_code != 0:
        return exit_code

    if not rows:
        print("No trips found.")
        return 0

    fuel_type = (vehicle_info or {}).get("fuel_type", "")
    stats = compute_trip_stats(
        rows, args.period, fuel_type=fuel_type, distance_unit=distance_unit)
    if args.json:
        print(json.dumps(stats, indent=2))
    elif args.csv:
        camel_stats = {_to_camel_case(k): v for k, v in stats.items()}
        writer = csv.DictWriter(sys.stdout, fieldnames=camel_stats.keys())
        writer.writeheader()
        writer.writerow(camel_stats)
    else:
        hours = int(stats["total_minutes"]) // 60
        mins = int(stats["total_minutes"]) % 60
        du = stats["distance_unit"]
        su = stats["speed_unit"]
        print(f"Period:          {stats['start_date']} — {stats['end_date']} ({stats['period']})")
        print(f"Trips:           {stats['trips']}")
        print(f"Total distance:  {stats['total_distance']} {du}")
        print(f"Total time:      {hours}h {mins}min")
        print(f"Avg distance:    {stats['avg_distance_per_trip']} {du}/trip")
        print(f"Avg duration:    {stats['avg_min_per_trip']} min/trip")
        print(f"Avg speed:       {stats['avg_speed']} {su}")
        print(f"Max speed:       {stats['max_speed']} {su}")
        print(f"Avg consumption: {stats['avg_consumption']} {stats['consumption_unit']}")
    return 0


def _handle_agreement_command(api: HondaAPI, args: argparse.Namespace) -> int:
    t = get_translator()
    agreement = api.get_user_agreement(language=args.language)
    accepted = t("agreement_yes") if agreement.accepted else t("agreement_no")
    rows = [
        (t("agreement_term_id"), agreement.term_id),
        (t("agreement_accepted_label"), accepted),
    ]
    w = max(len(lbl) for lbl, _ in rows) + 1
    for lbl, val in rows:
        print(f"{lbl + ':':<{w}}  {val}")
    if agreement.text:
        print()
        print(agreement.text)
    return 0


def _handle_agreement_accept_command(api: HondaAPI, args: argparse.Namespace) -> int:
    t = get_translator()
    agreement = api.get_user_agreement(language=args.language)
    if agreement.accepted:
        print(f"{t('agreement_already_accepted')}: {agreement.term_id}")
        return 0
    print(agreement.text)
    print()
    if sys.stdin.isatty() and not args.yes and not _confirm(args.command):
        print(t("aborted"))
        return 0
    accepted_agreement = api.accept_user_agreement(
        agreement.term_id, language=args.language)
    if not accepted_agreement.accepted:
        print(f"{t('agreement_still_pending')}: {agreement.term_id}",
              file=sys.stderr)
        return 1
    print(f"{t('agreement_accept_done')}: {agreement.term_id}")
    return 0


CONFIRM_COMMANDS = frozenset({
    "lock", "unlock", "horn",
    "climate-start", "climate-stop", "climate-extend", "climate-settings-set",
    "climate-schedule-set", "climate-schedule-clear",
    "charge-start", "charge-stop", "charge-limit",
    "charge-schedule-set", "charge-schedule-clear",
    "geofence-set", "geofence-clear",
})


def _confirm(command: str) -> bool:
    """Prompt for confirmation. Returns True if user confirms."""
    t = get_translator()
    try:
        answer = input(f"{t('confirm_execute')} '{command}'? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer in ("y", "yes")


class _Spinner:
    """Simple spinner shown on stderr during blocking operations."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, label: str):
        self._label = label
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self):
        if sys.stderr.isatty():
            self._thread = threading.Thread(target=self._spin, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        if self._thread:
            self._thread.join()
            sys.stderr.write("\r\033[K")
            sys.stderr.flush()

    def _spin(self):
        i = 0
        while not self._stop.wait(0.1):
            frame = self.FRAMES[i % len(self.FRAMES)]
            sys.stderr.write(f"\r{frame} {self._label}...")
            sys.stderr.flush()
            i += 1


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Unofficial Honda Connect Europe (My Honda+) API client",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  %(prog)s login -e user@example.com -p secret    Login with email/password
  %(prog)s list                                    List vehicles on your account
  %(prog)s status                                  Get status (auto-selects if only one vehicle)
  %(prog)s status --fresh                          Get fresh status from car
  %(prog)s status --watch 5m                       Watch status (prints changes)
  %(prog)s lock                                    Lock doors
  %(prog)s horn                                    Flash lights & horn
  %(prog)s trips --all                             Get all trips

vehicle selection (only needed with multiple vehicles):
  %(prog)s -v "Honda e" status                     Select by nickname
  %(prog)s -v GE395KM status                       Select by plate
  %(prog)s -v JHMZC... status                      Select by VIN
  HONDA_VIN="Honda e" %(prog)s status              Via environment variable
""",
    )
    parser.add_argument("--version", action="version",
                        version=f"%(prog)s {importlib.metadata.version('pymyhondaplus')}")
    parser.add_argument("--vin", "-v", default=os.environ.get("HONDA_VIN"),
                        help="Vehicle VIN, nickname, or plate (default: auto if only one vehicle; or set HONDA_VIN)")
    parser.add_argument("--fresh", action="store_true",
                        help="Request fresh data from car")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    parser.add_argument("--local-tz", action="store_true",
                        help="Display timestamps in local timezone instead of UTC (text output only)")
    parser.add_argument("--user-info", action="store_true",
                        help="Show user info and vehicle list")
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE,
                        help=f"Token file path (default: {DEFAULT_TOKEN_FILE})")
    parser.add_argument("--key-file", type=Path, default=DEFAULT_DEVICE_KEY_FILE,
                        help=f"Device key file path (default: {DEFAULT_DEVICE_KEY_FILE})")
    parser.add_argument("--storage", default=os.environ.get("HONDA_STORAGE", "auto"),
                        choices=["auto", "keyring", "encrypted", "plain"],
                        help="Storage backend for secrets (default: auto; or set HONDA_STORAGE)")
    # Defaults for when no subcommand is given
    parser.set_defaults(debug=False, timeout=90, yes=False, http_timeout=DEFAULT_REQUEST_TIMEOUT)

    # Shared flags inherited by all subcommands (can appear before or after subcommand)
    _common = argparse.ArgumentParser(add_help=False)
    _common.add_argument("--debug", action="store_true",
                         help="Show full tracebacks on error")
    _common.add_argument("--timeout", type=int, default=90,
                         help="Timeout in seconds for remote commands (default: 60)")
    _common.add_argument(
        "--http-timeout",
        type=float,
        default=DEFAULT_REQUEST_TIMEOUT,
        help=f"Timeout in seconds for each HTTP request (default: {DEFAULT_REQUEST_TIMEOUT:g})",
    )

    subparsers = parser.add_subparsers(dest="command")

    # login subcommand
    login_parser = subparsers.add_parser("login", parents=[_common], help="Login with email/password")
    login_parser.add_argument("--email", "-e", required=True, help="Honda account email")
    login_parser.add_argument("--password", "-p", default=None, help="Honda account password (prompted if not given)")
    login_parser.add_argument("--locale", "-l", default="it", help="Locale (default: it)")

    logout_parser = subparsers.add_parser("logout", parents=[_common], help="Remove saved tokens")
    logout_parser.add_argument("--forget-device", action="store_true",
                               help="Also remove the device key; the next login needs device verification")
    list_parser = subparsers.add_parser("list", parents=[_common], help="List vehicles on your account")
    list_parser.add_argument("-v", "--verbose", action="store_true", help="Show model, grade, year, and images")
    subparsers.add_parser("capabilities", parents=[_common], help="Show vehicle capabilities")
    subparsers.add_parser("subscription", parents=[_common], help="Show subscription info")
    subparsers.add_parser("profile", parents=[_common], help="Show user profile")
    subparsers.add_parser("geofence", parents=[_common], help="Show geofence config")

    # vehicle commands
    status_parser = subparsers.add_parser("status", parents=[_common], help="Get vehicle status")
    status_parser.add_argument("--watch", metavar="INTERVAL",
                                help="Poll at interval (e.g. 5m, 30s, 120). Prints only changes.")
    subparsers.add_parser("location", parents=[_common], help="Get car GPS location (from dashboard data)")
    subparsers.add_parser("find-car", parents=[_common],
                          help="Get car finder location (last GPS fix recorded by the TCU, with fix-time)")

    _yes = argparse.ArgumentParser(add_help=False)
    _yes.add_argument("--yes", "-y", action="store_true", help="Skip confirmation prompt")

    for cmd_name, cmd_help in [
        ("lock", "Lock doors"),
        ("unlock", "Unlock doors"),
        ("horn", "Flash lights & horn"),
        ("climate-stop", "Stop climate control"),
        ("charge-start", "Start charging"),
        ("charge-stop", "Stop charging"),
    ]:
        subparsers.add_parser(cmd_name, parents=[_common, _yes], help=cmd_help)

    climate_start = subparsers.add_parser("climate-start", parents=[_common, _yes],
                                          help="Start climate control")
    climate_start.add_argument("--temperature", type=float,
                               help="Target temperature in degrees Celsius, on vehicles with numeric climate control "
                                    "(default: as the My Honda+ app chooses it)")
    climate_start.add_argument("--defrost", default=None,
                               action=argparse.BooleanOptionalAction,
                               help="Auto defrost (default: the saved setting)")

    climate_extend = subparsers.add_parser("climate-extend", parents=[_common, _yes],
                                           help="Extend running climate control")
    climate_extend.add_argument("--minutes", type=int, required=True, choices=[10, 20],
                                help="Minutes to add (10 or 20)")

    subparsers.add_parser("climate-settings", parents=[_common], help="Show current climate settings")

    climate_set = subparsers.add_parser("climate-settings-set", parents=[_common, _yes],
                                         help="Configure climate settings")
    climate_set.add_argument("--temp", default=None,
                              choices=["cooler", "normal", "hotter"],
                              help="Preset, on vehicles without numeric climate control (default: unchanged)")
    climate_set.add_argument("--temperature", type=float,
                              help="Target temperature in degrees Celsius, on vehicles with numeric "
                                   "climate control (default: unchanged)")
    climate_set.add_argument("--duration", type=int, default=None,
                              choices=[10, 20, 30],
                              help="Duration in minutes (default: unchanged)")
    climate_set.add_argument("--defrost", default=None,
                              action=argparse.BooleanOptionalAction,
                              help="Auto defrost (default: unchanged)")

    charge_limit = subparsers.add_parser("charge-limit", parents=[_common, _yes], help="Set charge limits")
    charge_limit.add_argument("--home", type=int, default=80,
                               choices=[80, 85, 90, 95, 100],
                               help="Charge limit at home %% (default: 80)")
    charge_limit.add_argument("--away", type=int, default=90,
                               choices=[80, 85, 90, 95, 100],
                               help="Charge limit away %% (default: 90)")

    subparsers.add_parser("charge-schedule", parents=[_common], help="Show charge prohibition schedule")

    charge_schedule_set = subparsers.add_parser("charge-schedule-set", parents=[_common, _yes],
                                                 help="Set charge prohibition schedule")
    charge_schedule_set.add_argument("--days", required=True,
                                      help="Days: mon,tue,wed,thu,fri,sat,sun (comma-separated)")
    charge_schedule_set.add_argument("--start", required=True,
                                      help="Prohibition start time (HH:MM)")
    charge_schedule_set.add_argument("--end", required=True,
                                      help="Prohibition end time (HH:MM)")
    charge_schedule_set.add_argument("--location", default="all",
                                      choices=["all", "home"],
                                      help="Location (default: all)")
    charge_schedule_set.add_argument("--rule", type=int, default=1,
                                      choices=[1, 2],
                                      help="Which rule slot to set (1 or 2, default: 1)")

    subparsers.add_parser("charge-schedule-clear", parents=[_common, _yes], help="Clear charge prohibition schedule")

    subparsers.add_parser("climate-schedule", parents=[_common], help="Show climate schedule")

    climate_schedule_set = subparsers.add_parser("climate-schedule-set", parents=[_common, _yes],
                                                  help="Set a climate schedule slot")
    climate_schedule_set.add_argument("--days", required=True,
                                       help="Days: mon,tue,wed,thu,fri,sat,sun (comma-separated)")
    climate_schedule_set.add_argument("--start", required=True,
                                       help="Start time (HH:MM)")
    climate_schedule_set.add_argument("--slot", type=int, default=1,
                                       choices=[1, 2, 3, 4, 5, 6, 7],
                                       help="Which slot to set (1-7, default: 1)")

    subparsers.add_parser("climate-schedule-clear", parents=[_common, _yes], help="Clear climate schedule")

    geofence_set = subparsers.add_parser("geofence-set", parents=[_common, _yes], help="Set geofence")
    geofence_set.add_argument("--lat", type=float, required=True, help="Latitude (degrees)")
    geofence_set.add_argument("--lon", type=float, required=True, help="Longitude (degrees)")
    geofence_set.add_argument("--radius", type=float, default=1.0, help="Radius in km (default: 1.0)")
    geofence_set.add_argument("--name", default="Geofence", help="Geofence name")
    subparsers.add_parser("geofence-clear", parents=[_common, _yes], help="Delete geofence")

    trips = subparsers.add_parser("trips", parents=[_common], help="Get recent trip history")
    trips.add_argument("--month", default="",
                        help="Month start (ISO 8601, e.g. 2026-03-01T00:00:00.000Z). Defaults to current month.")
    trips.add_argument("--page", type=int, default=1, help="Page number (default: 1)")
    trips.add_argument("--all", dest="all_pages", action="store_true",
                        help="Fetch all pages")
    trips.add_argument("--locations", action="store_true",
                        help="Include start/end GPS coordinates (slower, 2 API calls per trip)")
    trips.add_argument("--csv", action="store_true",
                        help="Output as CSV")

    trip_detail = subparsers.add_parser("trip-detail", parents=[_common], help="Show details for a specific trip")
    trip_detail.add_argument("start_time", help="Trip start time (ISO 8601, from trips output)")
    trip_detail.add_argument("end_time", help="Trip end time (ISO 8601, from trips output)")

    trip_stats = subparsers.add_parser("trip-stats", parents=[_common], help="Aggregated trip statistics")
    trip_stats.add_argument("--period", default="month",
                             choices=["day", "week", "month"],
                             help="Aggregation period (default: month)")
    trip_stats.add_argument("--date", dest="ref_date", default=None,
                             help="Reference date YYYY-MM-DD (default: today)")
    trip_stats.add_argument("--csv", action="store_true",
                             help="Output as CSV")

    # Experimental agreement commands. They work, but stay out of --help:
    # freezing the metavar before adding them keeps them off the command list.
    visible_commands = "{" + ",".join(subparsers.choices) + "}"
    agreement = subparsers.add_parser("agreement", parents=[_common])
    agreement.add_argument("--language", default="it",
                           help="Language for the agreement text (default: it)")
    agreement_accept = subparsers.add_parser("agreement-accept",
                                             parents=[_common, _yes])
    agreement_accept.add_argument("--language", default="it",
                                  help="Language for the agreement text (default: it)")
    subparsers.metavar = visible_commands

    return parser


def _run_main(args: argparse.Namespace, storage) -> int:
    """Run the CLI command flow and return an exit code."""
    if args.command == "login":
        device_key = DeviceKey(storage=storage)
        auth = HondaAuth(device_key=device_key)
        password = args.password or getpass.getpass("Password: ")
        try:
            result = auth.full_login(args.email, password, locale=args.locale)
        except HondaAuthError as e:
            print(f"\nLogin failed: {e}", file=sys.stderr)
            return 2

        print("\nLogin successful!")
        print(f"Expires in: {result.get('expires_in', 'N/A')}s")

        user_id = HondaAuth.extract_user_id(result["access_token"])
        api = HondaAPI(storage=storage, request_timeout=args.http_timeout)
        api.set_tokens(
            access_token=result["access_token"],
            refresh_token=result["refresh_token"],
            expires_in=result.get("expires_in", 3599),
            user_id=user_id,
        )

        # Fetch and store vehicles
        vehicles = api.get_vehicles()
        if vehicles:
            api.tokens.vehicles = vehicles
            api._save_tokens()
            for v in vehicles:
                label = v["name"] or v["vin"]
                plate = f" ({v['plate']})" if v["plate"] else ""
                print(f"Vehicle: {label}{plate}")

        print(f"Tokens saved to {args.token_file}")
        return 0

    if args.command == "logout":
        if args.forget_device:
            if args.token_file.exists() or args.key_file.exists():
                storage.clear()
                print("Logged out (tokens and device key removed)")
            else:
                print("Nothing to remove (not logged in)")
        elif args.token_file.exists():
            storage.clear_tokens()
            print("Logged out (tokens removed, device key kept)")
        else:
            print("Nothing to remove (not logged in)")
        return 0

    api = HondaAPI(storage=storage, request_timeout=args.http_timeout)

    if args.user_info:
        info = api.get_user_info()
        print(json.dumps(info, indent=2))
        return 0

    if args.command == "list":
        t = get_translator()
        vehicles = api.get_vehicles()
        if vehicles:
            # Update stored vehicles
            api.tokens.vehicles = vehicles
            api._save_tokens()
            print(f"{t('found_vehicles')} {len(vehicles)}")
            for v in vehicles:
                label = v["name"] or v["vin"]
                plate = f" ({v['plate']})" if v["plate"] else ""
                model = f"  {v.model_name}" if v.model_name else ""
                print(f"  {v['vin']}  {label}{plate}{model}")
                if args.verbose:
                    fuel_map = {"E": "fuel_ev", "X": "fuel_hybrid"}
                    fuel = t(fuel_map.get(v.fuel_type, "fuel_petrol")) if v.fuel_type else ""
                    trans_map = {"A": "transmission_auto", "M": "transmission_manual"}
                    trans = t(trans_map.get(v.transmission, v.transmission)) if v.transmission else ""
                    weight = f"{v.weight:.0f} kg" if v.weight else ""
                    detail_keys = [
                        ("grade_label", v.grade),
                        ("vehicle_year", v.model_year),
                        ("vehicle_fuel", fuel),
                        ("transmission_label", trans),
                        ("vehicle_doors", str(v.doors) if v.doors else ""),
                        ("weight_label", weight),
                        ("registration_label", v.registration_date),
                        ("production_label", v.production_date),
                        ("country_label", v.country_code),
                        ("image_front", v.image_front),
                        ("image_side", v.image_side),
                    ]
                    rows = [(t(k), val) for k, val in detail_keys if val]
                    if rows:
                        w = max(len(lbl) for lbl, _ in rows) + 1
                        for lbl, val in rows:
                            print(f"    {lbl + ':':<{w}}  {val}")
        else:
            print(t("no_vehicles"))
        return 0

    if args.command == "profile":
        t = get_translator()
        profile = api.get_user_profile()
        rows = [
            (t("profile_name"), f"{profile.title} {profile.first_name} {profile.last_name}".strip()),
            (t("profile_email"), profile.email),
            (t("profile_phone"), profile.phone_number),
            (t("profile_address"), profile.postal_address),
            (t("profile_city"), f"{profile.postal_code} {profile.city}".strip()),
            (t("profile_state"), profile.state),
            (t("profile_country"), profile.country),
            (t("profile_language"), profile.pref_language),
            (t("profile_notifications"), profile.pref_notification_setting),
        ]
        rows = [(lbl, val) for lbl, val in rows if val]
        if rows:
            w = max(len(lbl) for lbl, _ in rows) + 1
            print(f"{t('profile_heading')}:")
            for lbl, val in rows:
                print(f"  {lbl + ':':<{w}}  {val}")
        return 0

    if args.command == "agreement":
        return _handle_agreement_command(api, args)

    if args.command == "agreement-accept":
        return _handle_agreement_accept_command(api, args)

    if not args.command:
        args.command = "status"

    vin, exit_code = _resolve_vehicle(api, args.vin)
    if exit_code != 0 or vin is None:
        return exit_code

    if args.command == "capabilities":
        t = get_translator()
        vehicle = next((v for v in api.tokens.vehicles if v["vin"] == vin), None)
        if vehicle is None or not hasattr(vehicle, "capabilities"):
            print(t("no_capability_data"))
            return 1
        caps = vehicle.capabilities
        label = vehicle.name or vin
        print(f"{t('capabilities_for')} {label}:")
        actives = caps.active_api_keys()
        unsupported = caps.not_supported_api_keys()
        if not actives and not unsupported:
            print(f"  {t('no_active_capabilities')}")
            return 0
        if actives:
            print(f"  {t('cap_active')}:")
            for api_key in actives:
                print(f"    {api_key}")
        if unsupported:
            print(f"  {t('cap_not_supported')}:")
            for api_key in unsupported:
                print(f"    {api_key}")
        return 0

    if args.command == "subscription":
        t = get_translator()
        vehicle = next((v for v in api.tokens.vehicles if v["vin"] == vin), None)
        if vehicle is None or not hasattr(vehicle, "subscription") or vehicle.subscription is None:
            print(t("no_subscription_data"))
            return 1
        sub = vehicle.subscription
        label = vehicle.name or vin
        yes_no = t("on") if sub.renewal else t("off")
        status = t(f"sub_status_{sub.status.lower()}", sub.status.lower())
        payment = t(f"sub_payment_{sub.payment_term.lower()}", sub.payment_term.lower())
        pkg_type = sub.package_type.capitalize() if sub.package_type else ""
        rows = [
            (t("sub_package"), sub.package_name),
            (t("sub_status"), status),
            (t("sub_type"), pkg_type),
            (t("sub_price"), f"{sub.price:.2f} {sub.currency}"),
            (t("sub_payment"), payment),
            (t("sub_term"), str(sub.term) if sub.term else ""),
            (t("sub_trial"), str(sub.trial_term) if sub.trial_term else ""),
            (t("sub_auto_renewal"), yes_no),
            (t("sub_period"), f"{sub.start_date} — {sub.end_date}"),
            (t("sub_next_payment"), sub.next_payment_date),
        ]
        rows = [(lbl, val) for lbl, val in rows if val]
        w = max(len(lbl) for lbl, _ in rows) + 1
        print(f"{t('sub_subscription')} — {label}:")
        for lbl, val in rows:
            print(f"  {lbl + ':':<{w}}  {val}")
        if sub.services:
            print(f"\n  {t('sub_services')} ({len(sub.services)}):")
            for svc in sub.services:
                print(f"    {svc.code:<40} {svc.description}")
        return 0

    if args.command == "geofence":
        t = get_translator()
        if args.json:
            gf = api.get_geofence(vin)
            import dataclasses as _dc
            print(json.dumps(_dc.asdict(gf) if gf else {}, indent=2))
            return 0
        gf = api.get_geofence(vin)
        if gf is None:
            print(t("geofence_none"))
            return 0
        # State label: derived from waiting flags + active. Mirrors Honda's
        # own app — Activating / De-Activating / Active / Not Active.
        if gf.waiting_activate:
            state_label = t("geofence_state_activating")
        elif gf.waiting_deactivate:
            state_label = t("geofence_state_deactivating")
        elif gf.active:
            state_label = t("geofence_state_active")
        else:
            state_label = t("geofence_state_inactive")
        # Error line: surface the most recent terminal failure separately.
        # Suppressed while a new activate/deactivate is in flight — the
        # status shown there is from the *previous* command and would
        # mislead the user about the current attempt. Timeout takes
        # precedence (Honda's app uses one generic timeout message
        # regardless of direction); otherwise activate failure outweighs
        # deactivate failure.
        error_line = None
        if not gf.waiting_activate and not gf.waiting_deactivate:
            if gf.activate_status == "timeout" or gf.deactivate_status == "timeout":
                error_line = t("geofence_timeout_error")
            elif gf.activate_status == "failure":
                error_line = t("geofence_activate_error")
            elif gf.deactivate_status == "failure":
                error_line = t("geofence_deactivate_error")
        rows = [
            (t("geofence_name"), gf.name),
            (t("geofence_status"), state_label),
            (t("coordinates_label"), f"{gf.latitude:.6f}, {gf.longitude:.6f}"),
            (t("geofence_radius"), f"{gf.radius} km"),
        ]
        rows = [(lbl, val) for lbl, val in rows if val]
        vehicle = next((v for v in api.tokens.vehicles if v["vin"] == vin), None)
        vlabel = vehicle.name if vehicle else vin
        w = max(len(lbl) for lbl, _ in rows) + 1
        print(f"{t('geofence_heading')} — {vlabel}:")
        for lbl, val in rows:
            print(f"  {lbl + ':':<{w}}  {val}")
        if error_line:
            print(f"  {error_line}")
        return 0

    if args.command == "geofence-set":
        t = get_translator()
        # Geofence async commands can take several minutes server-side; the
        # global --timeout default (90s, sized for remote lock/climate/charge)
        # is too short and reports premature timeout before Honda has really
        # given up. Match Honda's own app: wait up to 420s unless the user
        # explicitly overrides --timeout.
        geofence_timeout = 420 if args.timeout == 90 else args.timeout
        api.set_geofence(vin, args.lat, args.lon, args.radius, args.name)
        with _Spinner(t("cmd_geofence_set")):
            gf = api.wait_for_geofence(vin, timeout=geofence_timeout)
        if gf is None:
            print(t("geofence_none"))
            return 1
        if gf.activate_status in ("failure", "timeout"):
            print(t("geofence_unreachable"), file=sys.stderr)
            return 1
        if gf.processing:
            print(t("geofence_timed_out"), file=sys.stderr)
            return 1
        vehicle = next((v for v in api.tokens.vehicles if v["vin"] == vin), None)
        vlabel = vehicle.name if vehicle else vin
        active = t("cap_active") if gf.active else t("cap_not_supported")
        print(f"{t('geofence_heading')} — {vlabel} — {active}")
        print(f"  {t('geofence_name')}:   {gf.name}")
        print(f"  {t('coordinates_label')}: {gf.latitude:.6f}, {gf.longitude:.6f}")
        print(f"  {t('geofence_radius')}:  {gf.radius} km")
        return 0

    if args.command == "geofence-clear":
        t = get_translator()
        # Same 420s override as geofence-set: the 90s global default is too
        # short for Honda's async command completion.
        geofence_timeout = 420 if args.timeout == 90 else args.timeout
        api.clear_geofence(vin)
        with _Spinner(t("cmd_geofence_clear")):
            gf = api.wait_for_geofence(vin, timeout=geofence_timeout)
        if gf is None:
            print(f"{t('cmd_geofence_clear')}: {t('cmd_done')}")
            return 0
        if gf.deactivate_status in ("failure", "timeout"):
            print(t("geofence_unreachable"), file=sys.stderr)
            return 1
        if gf.processing:
            print(t("geofence_timed_out"), file=sys.stderr)
            return 1
        return 0

    vehicle_info = _get_vehicle_display_context(api, vin, args)

    confirm_exit = _confirm_command(args)
    if confirm_exit is not None:
        return confirm_exit

    t = get_translator()

    if args.command == "status":
        return _handle_status_command(api, vin, args)

    elif args.command == "location":
        return _handle_location_command(api, vin, args)
    elif args.command == "find-car":
        return _handle_find_car_command(api, vin, args)

    elif args.command == "lock":
        return _wait_command(api, args.timeout, api.remote_lock(vin), t("cmd_lock"))

    elif args.command == "unlock":
        return _wait_command(api, args.timeout, api.remote_unlock(vin), t("cmd_unlock"))

    elif args.command == "horn":
        return _wait_command(api, args.timeout, api.remote_horn_lights(vin), t("cmd_horn"))

    elif args.command == "charge-start":
        return _wait_command(api, args.timeout, api.remote_charge_start(vin), t("cmd_charge_start"))

    elif args.command == "charge-stop":
        return _wait_command(api, args.timeout, api.remote_charge_stop(vin), t("cmd_charge_stop"))

    elif args.command == "climate-start":
        return _handle_climate_start_command(api, vin, args)

    elif args.command == "climate-stop":
        return _wait_command(api, args.timeout, api.remote_climate_stop(vin), t("cmd_climate_stop"))

    elif args.command == "climate-extend":
        return _handle_climate_extend_command(api, vin, args)

    elif args.command == "climate-settings":
        return _handle_climate_settings_command(api, vin, args)

    elif args.command == "climate-settings-set":
        return _handle_climate_settings_set_command(api, vin, args)

    elif args.command == "charge-limit":
        return _handle_charge_limit_command(api, vin, args)

    elif args.command == "charge-schedule":
        return _handle_charge_schedule_command(api, vin, args)

    elif args.command == "charge-schedule-set":
        return _handle_charge_schedule_set_command(api, vin, args, vehicle_info)

    elif args.command == "charge-schedule-clear":
        return _handle_charge_schedule_clear_command(api, vin, args, vehicle_info)

    elif args.command == "climate-schedule":
        return _handle_climate_schedule_command(api, vin, args)

    elif args.command == "climate-schedule-set":
        return _handle_climate_schedule_set_command(api, vin, args, vehicle_info)

    elif args.command == "climate-schedule-clear":
        return _handle_climate_schedule_clear_command(api, vin, args, vehicle_info)

    elif args.command == "trips":
        _, consumption_unit = _resolve_trip_units(api, vin, vehicle_info)
        return _handle_trips_command(api, vin, args, vehicle_info, consumption_unit)

    elif args.command == "trip-detail":
        return _handle_trip_detail_command(api, vin, args)

    elif args.command == "trip-stats":
        distance_unit, _ = _resolve_trip_units(api, vin, vehicle_info)
        return _handle_trip_stats_command(
            api, vin, args, vehicle_info, distance_unit)

    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO)

    parser = build_parser()

    if argcomplete:
        argcomplete.autocomplete(parser)

    args = parser.parse_args()
    storage = get_storage(args.token_file, args.key_file, args.storage)

    try:
        return _run_main(args, storage)
    except HondaAuthError as e:
        if "--debug" in sys.argv:
            raise
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except HondaAPIError as e:
        if "--debug" in sys.argv:
            raise
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        if "does not support" in str(e):
            t = get_translator()
            print(t("feature_not_available"), file=sys.stderr)
        else:
            if "--debug" in sys.argv:
                raise
            print(f"Error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        if "--debug" in sys.argv:
            raise
        print(f"Error: {e}", file=sys.stderr)
        return 1


def _main():
    """Wrapper with catch-all error handling."""
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print()
        sys.exit(130)
    except HondaAuthError as e:
        if "--debug" in sys.argv:
            raise
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)
    except HondaAPIError as e:
        if "--debug" in sys.argv:
            raise
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        if "--debug" in sys.argv:
            raise
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    _main()
