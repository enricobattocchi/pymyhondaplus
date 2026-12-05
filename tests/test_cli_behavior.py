"""Behavioral tests for CLI flows."""

import importlib.metadata
import json
from unittest.mock import MagicMock

import pytest

from pymyhondaplus import cli
from pymyhondaplus.api import (
    EVStatus,
    HondaAPIError,
    HondaAuthError,
    UIConfiguration,
    UserAgreement,
    Vehicle,
    VehicleCapabilities,
)
from pymyhondaplus.http import DEFAULT_AUTH_TIMEOUT


class _FakeTokens:
    def __init__(self, vehicles, default_vin=""):
        self.vehicles = vehicles
        self.default_vin = default_vin

    @staticmethod
    def resolve_vin(value: str) -> str:
        return value


class _FakeAPI:
    def __init__(self, vehicles, default_vin=""):
        self.tokens = _FakeTokens(vehicles, default_vin=default_vin)
        self.remote_lock_called = False
        self.refresh_location_called = False
        self.refresh_dashboard_called = False

    def _dashboard_payload(self):
        return {
            "gpsData": {
                "coordinate": {"latitude": "41,53,24.904", "longitude": "12,29,32.543"},
                "dtTime": "2026-03-24T22:53:01+00:00",
                "velocity": {"value": "0.0", "unit": "km/h"},
            }
        }

    def get_dashboard(self, vin: str, fresh: bool = False):
        return self._dashboard_payload()

    def get_dashboard_cached(self, vin: str, language: str = "it"):
        return self._dashboard_payload()

    def get_ev_status(self, vin: str, dashboard: dict):
        return cli.parse_ev_status(dashboard)

    def refresh_location(self, vin: str):
        self.refresh_location_called = True
        return "loc-cmd-1"

    def refresh_dashboard(self, vin: str):
        self.refresh_dashboard_called = True
        return "dash-cmd-1"

    def remote_lock(self, vin: str):
        self.remote_lock_called = True
        return "cmd-1"

    def get_charge_schedule(self, vin: str, fresh: bool = False):
        return []

    def set_charge_schedule(self, vin: str, rules):
        return "cmd-2"

    def wait_for_command(self, cmd_id: str, timeout: int = 60):
        import json as _json

        class _Result:
            success = True
            complete = True
            status = "success"
            timed_out = False
            reason = None
            raw = {
                "output": {
                    "RequestStatus": "success",
                    "Content": _json.dumps({
                        "gpsData": {
                            "dtTime": "2026-04-26T18:18:01+00:00",
                            "coordinate": {
                                "datum": "wgs84", "format": "mas",
                                "latitude": 156791051,
                                "longitude": 37196051,
                            },
                            "courseHeading": 293.9,
                            "velocity": {"unit": "kph", "value": 0},
                        },
                        "ignition": "ignitionOff",
                    }),
                },
            }

        return _Result()


def _patch_common(monkeypatch, fake_api):
    monkeypatch.setattr(importlib.metadata, "version", lambda _: "0.0")
    monkeypatch.setattr(cli, "get_storage", lambda *args, **kwargs: object())
    monkeypatch.setattr(cli, "HondaAPI", lambda storage=None, request_timeout=None: fake_api)


def test_multi_vehicle_without_vin_exits_with_message(monkeypatch, capsys):
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
        {"vin": "VIN456", "name": "Civic", "plate": "AB123CD", "fuel_type": "G"},
    ])
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "status"])

    rc = cli.main()

    err = capsys.readouterr().err
    assert rc == 1
    assert "Multiple vehicles on account. Please specify one with --vin:" in err
    assert "VIN123  Honda e" in err
    assert "VIN456  Civic (AB123CD)" in err


def test_destructive_command_aborts_when_confirmation_declined(monkeypatch, capsys):
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "lock"])
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_confirm", lambda command: False)

    rc = cli.main()

    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip()  # shows translated abort message
    assert fake_api.remote_lock_called is False


def test_location_json_outputs_raw_gps_payload(monkeypatch, capsys):
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "--json", "location"])

    rc = cli.main()

    out = capsys.readouterr()
    assert rc == 0
    assert '"coordinate": {' in out.out
    assert '"latitude": "41,53,24.904"' in out.out
    assert '"dtTime": "2026-03-24T22:53:01+00:00"' in out.out


def test_location_fresh_uses_dashboard_refresh(monkeypatch, capsys):
    """`location --fresh` is a dashboard refresh now; car-location is `find-car`."""
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "--fresh", "location"])

    rc = cli.main()

    assert rc == 0
    assert fake_api.refresh_dashboard_called is True
    assert fake_api.refresh_location_called is False


def test_find_car_calls_car_location_endpoint(monkeypatch, capsys):
    """`find-car` is the dedicated Car Finder command; hits /tsp/car-location."""
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "find-car"])

    rc = cli.main()

    out = capsys.readouterr()
    assert rc == 0
    assert fake_api.refresh_location_called is True
    assert fake_api.refresh_dashboard_called is False
    assert "Latitude:" in out.out
    assert "Timestamp:" in out.out
    # Default: UTC suffix preserved
    assert "2026-04-26T18:18:01+00:00" in out.out


def test_find_car_local_tz_shifts_timestamp(monkeypatch, capsys):
    """`--local-tz find-car` renders the TCU fix time in local timezone."""
    import time as _time
    if not hasattr(_time, "tzset"):
        pytest.skip("time.tzset not available on this platform")
    monkeypatch.setenv("TZ", "Europe/Rome")
    _time.tzset()

    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "--local-tz", "find-car"])

    rc = cli.main()

    out = capsys.readouterr().out
    assert rc == 0
    # 2026-04-26 is past DST switch → Europe/Rome is UTC+2 (CEST).
    assert "2026-04-26T20:18:01+02:00" in out
    assert "+00:00" not in out  # raw UTC must not leak through


def test_status_json_outputs_raw_dashboard(monkeypatch, capsys):
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(
        cli.sys, "argv", ["pymyhondaplus", "--json", "status"]
    )

    rc = cli.main()

    out = capsys.readouterr()
    assert rc == 0
    assert '"gpsData": {' in out.out
    assert '"coordinate": {' in out.out
    assert '"latitude": "41,53,24.904"' in out.out


def test_climate_settings_json_outputs_parsed_fields(monkeypatch, capsys):
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(
        cli.sys, "argv", ["pymyhondaplus", "--json", "climate-settings"]
    )
    monkeypatch.setattr(cli, "parse_ev_status", lambda dashboard: {
        "climate_active": True,
        "climate_temp": "normal",
        "climate_duration": 30,
        "climate_defrost": True,
        "cabin_temp": 21,
        "interior_temp": 19,
        "temp_unit": "c",
    })

    rc = cli.main()

    out = capsys.readouterr()
    assert rc == 0
    assert '"active": true' in out.out
    assert '"temp": "normal"' in out.out
    assert '"duration": 30' in out.out
    assert '"temp_unit": "c"' in out.out
    assert '"target_temp": null' in out.out


def _climate_settings_ev(**overrides):
    return {
        "climate_active": False,
        "climate_temp": "unknown",
        "climate_target_temp": None,
        "climate_duration": 30,
        "climate_defrost": True,
        "cabin_temp": 21,
        "interior_temp": 19,
        "temp_unit": "c",
        **overrides,
    }


def test_climate_settings_json_includes_target_temp(monkeypatch, capsys):
    _patch_common(monkeypatch, _FakeAPI([
        {"vin": "VIN123", "name": "CR-V", "plate": "", "fuel_type": "X"},
    ], default_vin="VIN123"))
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "--json", "climate-settings"])
    monkeypatch.setattr(cli, "parse_ev_status",
                        lambda dashboard: _climate_settings_ev(climate_target_temp=21.5))

    assert cli.main() == 0
    assert '"target_temp": 21.5' in capsys.readouterr().out


@pytest.mark.parametrize("defrost, shown", [(True, "On"), (False, "Off"), (None, "Unknown")])
def test_climate_settings_shows_defrost(monkeypatch, capsys, defrost, shown):
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    _patch_common(monkeypatch, _FakeAPI([
        {"vin": "VIN123", "name": "CR-V", "plate": "", "fuel_type": "X"},
    ], default_vin="VIN123"))
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "climate-settings"])
    monkeypatch.setattr(cli, "parse_ev_status",
                        lambda dashboard: _climate_settings_ev(climate_defrost=defrost))

    assert cli.main() == 0
    line = next(row for row in capsys.readouterr().out.splitlines() if "efrost" in row)
    assert line.split()[-1] == shown


class _ClimateAPI(_FakeAPI):
    def __init__(self, *args, error=None, result="cmd-1", schedule=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.error = error
        self.result = result
        self.schedule = schedule if schedule is not None else [
            {"enabled": False, "days": [], "start_time": "00:00"} for _ in range(7)
        ]
        self.calls = []

    def _call(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if self.error:
            raise self.error
        return self.result

    def remote_climate_start(self, vin, temperature=None, defrost=None):
        return self._call("start", vin, temperature=temperature, defrost=defrost)

    def remote_climate_extend(self, vin, minutes):
        return self._call("extend", vin, minutes)

    def set_climate_settings(self, vin, temp=None, duration=None, defrost=None, temperature=None):
        return self._call("settings", vin, temp=temp, duration=duration,
                          defrost=defrost, temperature=temperature)

    def get_climate_schedule(self, vin, fresh=False):
        return [dict(rule) for rule in self.schedule]

    def set_climate_schedule(self, vin, rules):
        return self._call("schedule", vin, rules)


def _climate_api():
    return _ClimateAPI([
        {"vin": "VIN123", "name": "CR-V", "plate": "", "fuel_type": "X"},
    ], default_vin="VIN123")


def _run_climate(monkeypatch, fake_api, *argv):
    _patch_common(monkeypatch, fake_api)
    waited = []
    monkeypatch.setattr(cli, "_wait_command",
                        lambda api, timeout, cmd_id, label: waited.append((cmd_id, label)) or 0)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", *argv])
    return cli.main(), waited


@pytest.mark.parametrize("extra_args, expected", [
    ([], {"temperature": None, "defrost": None}),
    (["--temperature", "21.5"], {"temperature": 21.5, "defrost": None}),
    (["--defrost"], {"temperature": None, "defrost": True}),
    (["--no-defrost"], {"temperature": None, "defrost": False}),
    (["--temperature", "18", "--no-defrost"], {"temperature": 18.0, "defrost": False}),
])
def test_climate_start_forwards_arguments(monkeypatch, capsys, extra_args, expected):
    fake_api = _climate_api()
    rc, _ = _run_climate(monkeypatch, fake_api, "climate-start", "--yes", *extra_args)
    assert rc == 0
    assert fake_api.calls == [("start", ("VIN123",), expected)]


@pytest.mark.parametrize("minutes", ["10", "20"])
def test_climate_extend_forwards_minutes(monkeypatch, capsys, minutes):
    fake_api = _climate_api()
    rc, waited = _run_climate(monkeypatch, fake_api, "climate-extend", "--yes", "--minutes", minutes)
    assert rc == 0
    assert fake_api.calls == [("extend", ("VIN123", int(minutes)), {})]
    assert waited[0][0] == "cmd-1"


def test_climate_extend_rejects_other_minutes(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        _run_climate(monkeypatch, _climate_api(), "climate-extend", "--minutes", "30")


def test_climate_extend_reports_unavailable_extension(monkeypatch, capsys):
    fake_api = _climate_api()
    fake_api.error = ValueError("Climate isn't running")
    rc, _ = _run_climate(monkeypatch, fake_api, "climate-extend", "--yes", "--minutes", "10")
    assert rc == 1
    assert "Climate isn't running" in capsys.readouterr().err


@pytest.mark.parametrize("extra_args, expected", [
    ([], {"temp": None, "duration": None, "defrost": None, "temperature": None}),
    (["--duration", "20"], {"temp": None, "duration": 20, "defrost": None, "temperature": None}),
    (["--temp", "hotter", "--no-defrost"],
     {"temp": "hotter", "duration": None, "defrost": False, "temperature": None}),
    (["--temperature", "21.5"], {"temp": None, "duration": None, "defrost": None, "temperature": 21.5}),
])
def test_climate_settings_set_forwards_only_given_values(monkeypatch, capsys, extra_args, expected):
    fake_api = _climate_api()
    rc, _ = _run_climate(monkeypatch, fake_api, "climate-settings-set", "--yes", *extra_args)
    assert rc == 0
    assert fake_api.calls == [("settings", ("VIN123",), expected)]


def test_climate_settings_set_reports_no_change(monkeypatch, capsys):
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    fake_api = _climate_api()
    fake_api.result = ""
    rc, waited = _run_climate(monkeypatch, fake_api, "climate-settings-set", "--yes", "--duration", "30")
    assert rc == 0
    assert waited == []
    assert "no changes to send" in capsys.readouterr().out


def test_climate_schedule_set_changes_only_its_slot(monkeypatch, capsys):
    fake_api = _climate_api()
    rc, _ = _run_climate(monkeypatch, fake_api, "climate-schedule-set", "--yes",
                         "--slot", "3", "--days", "mon,fri", "--start", "07:30")
    assert rc == 0
    assert fake_api.calls == [("schedule", ("VIN123", [
        {}, {}, {"enabled": True, "days": "mon,fri", "start_time": "07:30"},
    ]), {})]


def test_climate_schedule_clear_turns_every_slot_off(monkeypatch, capsys):
    fake_api = _climate_api()
    fake_api.get_climate_schedule = MagicMock(side_effect=AssertionError("schedule read"))
    rc, _ = _run_climate(monkeypatch, fake_api, "climate-schedule-clear", "--yes")
    assert rc == 0
    assert fake_api.calls == [("schedule", ("VIN123", []), {})]


def test_climate_schedule_clear_reports_no_change(monkeypatch, capsys):
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    fake_api = _climate_api()
    fake_api.result = ""
    rc, waited = _run_climate(monkeypatch, fake_api, "climate-schedule-clear", "--yes")
    assert rc == 0
    assert waited == []
    assert "no changes to send" in capsys.readouterr().out


@pytest.mark.parametrize("duration, shown", [(30, "30 mins"), (-1, "Not specified"), (None, "Unknown")])
def test_climate_settings_shows_duration(monkeypatch, capsys, duration, shown):
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    _patch_common(monkeypatch, _FakeAPI([
        {"vin": "VIN123", "name": "CR-V", "plate": "", "fuel_type": "X"},
    ], default_vin="VIN123"))
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "climate-settings"])
    monkeypatch.setattr(cli, "parse_ev_status",
                        lambda dashboard: _climate_settings_ev(climate_duration=duration))

    assert cli.main() == 0
    line = next(row for row in capsys.readouterr().out.splitlines() if row.startswith("Pre-conditioning time"))
    assert line.endswith(shown)


def test_climate_settings_uses_the_api_status(monkeypatch, capsys):
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "CR-V", "plate": "", "fuel_type": "X"},
    ], default_vin="VIN123")
    seen = []
    fake_api.get_ev_status = lambda vin, dashboard: seen.append(vin) or _climate_settings_ev()
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "--json", "climate-settings"])

    assert cli.main() == 0
    assert seen == ["VIN123"]


def test_climate_start_leaves_the_dashboard_to_the_library(monkeypatch, capsys):
    fake_api = _climate_api()
    monkeypatch.setattr(cli, "_get_dashboard", lambda *a, **k: pytest.fail("dashboard requested"))
    rc, _ = _run_climate(monkeypatch, fake_api, "climate-start", "--yes")
    assert rc == 0
    assert fake_api.calls == [("start", ("VIN123",), {"temperature": None, "defrost": None})]


def test_climate_start_reports_out_of_range_temperature(monkeypatch, capsys):
    fake_api = _climate_api()
    fake_api.error = ValueError("temperature must be 16.0 plus a multiple of 0.5, up to 30.0")
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv",
                        ["pymyhondaplus", "climate-start", "--yes", "--temperature", "40"])

    assert cli.main() == 1
    assert "up to 30.0" in capsys.readouterr().err


def test_remote_command_timeout_exits_with_error(monkeypatch, capsys):
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")

    class _TimeoutResult:
        success = False
        complete = False
        status = "pending"
        timed_out = True
        reason = "car may be unreachable"

    _patch_common(monkeypatch, fake_api)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setattr(
        cli.sys, "argv", ["pymyhondaplus", "lock", "--yes"]
    )
    fake_api.wait_for_command = lambda cmd_id, timeout=90: _TimeoutResult()

    rc = cli.main()

    out = capsys.readouterr()
    assert rc == 1
    assert "Lock: timed out" in out.err


def test_remote_command_no_command_id_returns_error(monkeypatch, capsys):
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")

    class _NoCommandResult:
        success = False
        complete = False
        status = "no_command_id"
        timed_out = False
        reason = None

    _patch_common(monkeypatch, fake_api)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "lock", "--yes"])
    fake_api.wait_for_command = lambda cmd_id, timeout=90: _NoCommandResult()

    rc = cli.main()

    out = capsys.readouterr()
    assert rc == 1
    assert "Lock: failed" in out.err


def test_role_restricted_schedule_returns_success(monkeypatch, capsys):
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E", "role": "secondary"},
    ], default_vin="VIN123")
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "charge-schedule-clear", "--yes"])
    fake_api.set_charge_schedule = lambda vin, rules: (_ for _ in ()).throw(HondaAPIError(403, "Forbidden"))

    rc = cli.main()

    out = capsys.readouterr()
    assert rc == 0
    assert "Charge schedule is not available for secondary users." in out.out


def test_login_auth_failure_returns_2(monkeypatch, capsys):
    _patch_common(monkeypatch, _FakeAPI([]))
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "login", "--email", "user@example.com", "--password", "secret"])

    class _FakeAuth:
        def __init__(self, device_key=None, request_timeout=None):
            pass

        def full_login(self, email: str, password: str, locale: str = "it"):
            raise HondaAuthError(401, "bad credentials")

    monkeypatch.setattr(cli, "DeviceKey", lambda storage=None: object())
    monkeypatch.setattr(cli, "HondaAuth", _FakeAuth)

    rc = cli.main()

    err = capsys.readouterr().err
    assert rc == 2
    assert "Login failed: HTTP 401: bad credentials" in err


def test_http_timeout_is_forwarded_to_clients(monkeypatch, capsys):
    recorded = {}

    class _FakeAuth:
        def __init__(self, device_key=None, request_timeout=DEFAULT_AUTH_TIMEOUT):
            recorded["auth_timeout"] = request_timeout

        def full_login(self, email: str, password: str, locale: str = "it"):
            return {
                "access_token": "header.eyJzdWIiOiAidXNlci0xIn0.signature",
                "refresh_token": "refresh",
                "expires_in": 3600,
            }

        @staticmethod
        def extract_user_id(token: str) -> str:
            return "user-1"

    class _FakeAPI:
        def __init__(self, storage=None, request_timeout=None):
            recorded.setdefault("api_timeouts", []).append(request_timeout)
            self.tokens = type("Tokens", (), {"vehicles": []})()

        def set_tokens(self, **kwargs):
            return None

        def get_vehicles(self):
            return []

    monkeypatch.setattr(importlib.metadata, "version", lambda _: "0.0")
    monkeypatch.setattr(cli, "get_storage", lambda *args, **kwargs: object())
    monkeypatch.setattr(cli, "DeviceKey", lambda storage=None: object())
    monkeypatch.setattr(cli, "HondaAuth", _FakeAuth)
    monkeypatch.setattr(cli, "HondaAPI", _FakeAPI)
    monkeypatch.setattr(
        cli.sys,
        "argv",
        [
            "pymyhondaplus",
            "login",
            "--email",
            "user@example.com",
            "--password",
            "secret",
            "--http-timeout",
            "4.5",
        ],
    )

    rc = cli.main()

    assert rc == 0
    assert recorded["auth_timeout"] == DEFAULT_AUTH_TIMEOUT
    assert recorded["api_timeouts"] == [4.5]


def test__main_exits_130_on_keyboard_interrupt(monkeypatch):
    monkeypatch.setattr(cli, "main", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))

    with pytest.raises(SystemExit) as exc:
        cli._main()

    assert exc.value.code == 130


@pytest.mark.parametrize("value", [None, "", "2026-03-21", "not-a-timestamp"])
def test_format_ts_passes_through_non_iso_or_empty(value):
    assert cli._format_ts(value, True) == value


def test_format_ts_returns_input_when_local_disabled():
    assert cli._format_ts("2026-03-21T14:12:41+00:00", False) == "2026-03-21T14:12:41+00:00"


def test_format_ts_converts_utc_to_local_when_enabled(monkeypatch):
    import time as _time
    if not hasattr(_time, "tzset"):
        pytest.skip("time.tzset not available on this platform")
    monkeypatch.setenv("TZ", "Europe/Rome")
    _time.tzset()
    # 14:12:41 UTC on 2026-03-21 is 15:12:41 CET (winter, UTC+1).
    assert cli._format_ts("2026-03-21T14:12:41+00:00", True) == "2026-03-21T15:12:41+01:00"


def test_format_ts_output_roundtrips_through_to_utc_iso(monkeypatch):
    """Local-tz output must parse cleanly back into UTC via _to_utc_iso."""
    import time as _time
    if not hasattr(_time, "tzset"):
        pytest.skip("time.tzset not available on this platform")
    monkeypatch.setenv("TZ", "Europe/Rome")
    _time.tzset()
    src = "2026-03-21T14:12:41+00:00"
    local = cli._format_ts(src, True)
    assert cli._to_utc_iso(local) == src


@pytest.mark.parametrize("inp, expected", [
    ("2026-03-21T14:12:41+00:00", "2026-03-21T14:12:41+00:00"),
    ("2026-03-21T15:12:41+01:00", "2026-03-21T14:12:41+00:00"),
    ("2026-03-21T11:12:41-03:00", "2026-03-21T14:12:41+00:00"),
])
def test_to_utc_iso_normalizes_any_offset_to_utc(inp, expected):
    assert cli._to_utc_iso(inp) == expected


@pytest.mark.parametrize("garbage", ["", "garbage", None])
def test_to_utc_iso_returns_input_on_unparseable(garbage):
    assert cli._to_utc_iso(garbage) == garbage


def test_trip_detail_normalizes_local_tz_input_to_utc(monkeypatch, capsys):
    """trips --local-tz prints offsets like +01:00; pasting those back into trip-detail
    must still hit Honda's endpoint with UTC strings."""
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")
    captured = {}

    def fake_get_trip_locations(vin, start_time, end_time):
        captured["vin"] = vin
        captured["start"] = start_time
        captured["end"] = end_time
        return {
            "start_time": "2026-03-21T14:12:41+00:00",
            "end_time": "2026-03-21T14:49:55+00:00",
            "start_lat": 41.0, "start_lon": 12.0,
            "end_lat": 42.0, "end_lon": 13.0,
        }

    fake_api.get_trip_locations = fake_get_trip_locations
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", [
        "pymyhondaplus", "trip-detail",
        "2026-03-21T15:12:41+01:00", "2026-03-21T15:49:55+01:00",
    ])

    rc = cli.main()

    assert rc == 0
    assert captured["start"] == "2026-03-21T14:12:41+00:00"
    assert captured["end"] == "2026-03-21T14:49:55+00:00"
    # Output (text mode) should still show UTC by default
    out = capsys.readouterr().out
    assert "2026-03-21T14:12:41+00:00" in out


class _FakeAgreementAPI(_FakeAPI):
    def __init__(self, accepted=False, accept_result=True):
        super().__init__([])
        self.agreement = UserAgreement(term_id="100013", accepted=accepted,
                                       text="Terms text")
        self.accept_result = accept_result
        self.get_languages = []
        self.accept_calls = []

    def get_user_agreement(self, language="it"):
        self.get_languages.append(language)
        return self.agreement

    def accept_user_agreement(self, term_id="", language="it"):
        self.accept_calls.append((term_id, language))
        return UserAgreement(term_id=term_id, accepted=self.accept_result,
                             text="Terms text")


def test_agreement_commands_stay_out_of_help():
    help_text = cli.build_parser().format_help()
    assert "agreement" not in help_text


def test_agreement_forwards_language_and_prints_terms(monkeypatch, capsys):
    fake_api = _FakeAgreementAPI(accepted=True)
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv",
                        ["pymyhondaplus", "agreement", "--language", "en"])

    rc = cli.main()

    out = capsys.readouterr().out
    assert rc == 0
    assert fake_api.get_languages == ["en"]
    assert "100013" in out
    assert "Terms text" in out


def test_agreement_accept_skips_already_accepted_terms(monkeypatch, capsys):
    fake_api = _FakeAgreementAPI(accepted=True)
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "agreement-accept"])

    rc = cli.main()

    assert rc == 0
    assert fake_api.accept_calls == []


def test_agreement_accept_aborts_when_confirmation_declined(monkeypatch, capsys):
    fake_api = _FakeAgreementAPI()
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "agreement-accept"])
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_confirm", lambda command: False)

    rc = cli.main()

    assert rc == 0
    assert fake_api.accept_calls == []


def test_agreement_accept_yes_skips_prompt_and_forwards_language(monkeypatch, capsys):
    fake_api = _FakeAgreementAPI()
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", [
        "pymyhondaplus", "agreement-accept", "--yes", "--language", "en"])
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    def _fail_confirm(command):
        raise AssertionError("--yes must skip the prompt")

    monkeypatch.setattr(cli, "_confirm", _fail_confirm)

    rc = cli.main()

    assert rc == 0
    assert fake_api.get_languages == ["en"]
    assert fake_api.accept_calls == [("100013", "en")]


def test_agreement_accept_fails_when_terms_stay_pending(monkeypatch, capsys):
    fake_api = _FakeAgreementAPI(accept_result=False)
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv",
                        ["pymyhondaplus", "agreement-accept", "--yes"])

    rc = cli.main()

    assert rc == 1
    assert fake_api.accept_calls == [("100013", "it")]
    assert "100013" in capsys.readouterr().err


def test_status_renders_fuel_rows_for_hybrids(monkeypatch, capsys):
    """Hybrid dashboards render the fuel level and fuel range rows."""
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Prelude", "plate": "", "fuel_type": "P"},
    ], default_vin="VIN123")
    payload = fake_api._dashboard_payload()
    payload["fuelLevel"] = {
        "currentLevel": {"gaugeBars": 10, "value": "100", "unit": "percentage"},
        "driveRange": {"value": "598", "unit": "km"},
    }
    monkeypatch.setattr(fake_api, "_dashboard_payload", lambda: payload)
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "status"])

    rc = cli.main()

    out = capsys.readouterr().out
    assert rc == 0
    assert "Fuel level" in out
    assert "100%" in out
    assert "Fuel range" in out
    assert "598 km" in out


def test_status_hides_fuel_rows_without_fuel_data(monkeypatch, capsys):
    """BEV dashboards (no fuelLevel block) do not render fuel rows."""
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Honda e", "plate": "", "fuel_type": "E"},
    ], default_vin="VIN123")
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "status"])

    rc = cli.main()

    out = capsys.readouterr().out
    assert rc == 0
    assert "Fuel level" not in out
    assert "Fuel range" not in out


def test_status_renders_fuel_rows_for_an_empty_tank(monkeypatch, capsys):
    """A 0% / 0 km reading is fuel data and keeps its rows."""
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Prelude", "plate": "", "fuel_type": "P"},
    ], default_vin="VIN123")
    payload = fake_api._dashboard_payload()
    payload["fuelLevel"] = {
        "currentLevel": {"gaugeBars": 0, "value": "0", "unit": "percentage"},
        "driveRange": {"value": "0", "unit": "km"},
    }
    monkeypatch.setattr(fake_api, "_dashboard_payload", lambda: payload)
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "status"])

    rc = cli.main()

    out = capsys.readouterr().out
    assert rc == 0
    assert "Fuel level" in out
    assert "Fuel range" in out


def test_watch_omits_fuel_fields_without_fuel_data():
    """Electric vehicles do not print Fuel: 0% in watch mode."""
    ev = EVStatus(battery_level=80)
    line = cli._format_watch_fields(ev, cli._watch_fields(ev), t=lambda k, **kw: k)
    assert "Fuel" not in line
    assert "Battery: 80%" in line


def test_watch_keeps_fuel_fields_with_fuel_data():
    ev = EVStatus(has_fuel=True, fuel_level=0, fuel_range=0)
    line = cli._format_watch_fields(ev, cli._watch_fields(ev), t=lambda k, **kw: k)
    assert "Fuel: 0%" in line
    assert "Fuel range: 0 km" in line


def test_status_shows_missing_temperatures_as_unknown(monkeypatch, capsys):
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Prelude", "plate": "", "fuel_type": "H"},
    ], default_vin="VIN123")
    payload = fake_api._dashboard_payload()
    payload["temperature"] = {"cabin": {"value": "unknown"}}
    payload.setdefault("evStatus", {})["intTemp"] = "unknown"
    monkeypatch.setattr(fake_api, "_dashboard_payload", lambda: payload)
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "status"])

    assert cli.main() == 0
    lines = capsys.readouterr().out.splitlines()
    assert any("Cabin temp" in line and "Unknown" in line for line in lines)
    assert any("Interior temp" in line and "Unknown" in line for line in lines)


def test_climate_settings_shows_missing_temperatures_as_unknown(monkeypatch, capsys):
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    _patch_common(monkeypatch, _FakeAPI([
        {"vin": "VIN123", "name": "CR-V", "plate": "", "fuel_type": "X"},
    ], default_vin="VIN123"))
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "climate-settings"])
    monkeypatch.setattr(cli, "parse_ev_status",
                        lambda dashboard: _climate_settings_ev(cabin_temp=None, interior_temp=None))

    assert cli.main() == 0
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("Current temperature:") and "Unknown" in line for line in lines)
    assert any(line.startswith("Interior temp:") and "Unknown" in line for line in lines)


def test_climate_settings_json_reports_missing_temperatures_as_null(monkeypatch, capsys):
    _patch_common(monkeypatch, _FakeAPI([
        {"vin": "VIN123", "name": "CR-V", "plate": "", "fuel_type": "X"},
    ], default_vin="VIN123"))
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "--json", "climate-settings"])
    monkeypatch.setattr(cli, "parse_ev_status",
                        lambda dashboard: _climate_settings_ev(cabin_temp=None, interior_temp=None))

    assert cli.main() == 0
    out = capsys.readouterr().out
    assert '"cabin_temp": null' in out
    assert '"interior_temp": null' in out


WATCH_TEMPERATURE = {"cabin_temp": cli.WATCH_FIELDS["cabin_temp"]}


@pytest.mark.parametrize("prev, current, expected", [
    ({"cabin_temp": 21}, {"cabin_temp": None}, "Cabin: Unknown"),
    ({"cabin_temp": None}, {"cabin_temp": None}, ""),
    (None, {"cabin_temp": None}, ""),
    ({"cabin_temp": None}, {"cabin_temp": 21}, "Cabin: 21 °C"),
    ({"cabin_temp": 21}, {"cabin_temp": 0}, "Cabin: 0 °C"),
])
def test_watch_reports_temperature_transitions(prev, current, expected):
    t = cli.get_translator("en")

    assert cli._format_watch_fields(current, WATCH_TEMPERATURE, prev, t) == expected


def test_status_watch_json_reports_missing_temperatures_as_null(monkeypatch, capsys):
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Prelude", "plate": "", "fuel_type": "H"},
    ], default_vin="VIN123")
    payload = fake_api._dashboard_payload()
    payload["temperature"] = {"cabin": {"value": "unknown"}}
    payload.setdefault("evStatus", {})["intTemp"] = "unknown"
    monkeypatch.setattr(fake_api, "_dashboard_payload", lambda: payload)
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "--json", "status", "--watch", "1m"])

    def stop_watching(_interval):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", stop_watching)

    assert cli.main() == 0
    line = next(
        line for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    )
    ev = json.loads(line)
    assert ev["cabin_temp"] is None
    assert ev["interior_temp"] is None


class _FakeStorage:
    def __init__(self):
        self.calls = []

    def clear(self):
        self.calls.append("clear")

    def clear_tokens(self):
        self.calls.append("clear_tokens")


def _run_logout(monkeypatch, tmp_path, *extra, token=True, key=True):
    token_file = tmp_path / "tokens.json"
    key_file = tmp_path / "key.pem"
    if token:
        token_file.write_text("{}")
    if key:
        key_file.write_text("pem")
    storage = _FakeStorage()
    monkeypatch.setattr(importlib.metadata, "version", lambda _: "0.0")
    monkeypatch.setattr(cli, "get_storage", lambda *args, **kwargs: storage)
    monkeypatch.setattr(cli.sys, "argv", [
        "pymyhondaplus", "--token-file", str(token_file), "--key-file", str(key_file),
        "logout", *extra,
    ])
    return cli.main(), storage


def test_logout_keeps_device_key(monkeypatch, tmp_path, capsys):
    rc, storage = _run_logout(monkeypatch, tmp_path)

    assert rc == 0
    assert storage.calls == ["clear_tokens"]
    assert "device key kept" in capsys.readouterr().out


def test_logout_forget_device_removes_everything(monkeypatch, tmp_path, capsys):
    rc, storage = _run_logout(monkeypatch, tmp_path, "--forget-device")

    assert rc == 0
    assert storage.calls == ["clear"]
    assert "device key removed" in capsys.readouterr().out


def test_logout_without_tokens_keeps_device_key(monkeypatch, tmp_path, capsys):
    rc, storage = _run_logout(monkeypatch, tmp_path, token=False)

    assert rc == 0
    assert storage.calls == []
    assert "Nothing to remove" in capsys.readouterr().out


def test_logout_forget_device_with_only_device_key(monkeypatch, tmp_path, capsys):
    rc, storage = _run_logout(monkeypatch, tmp_path, "--forget-device", token=False)

    assert rc == 0
    assert storage.calls == ["clear"]


def _numeric_vehicle():
    return Vehicle(
        vin="VIN123", name="CR-V",
        capabilities=VehicleCapabilities(remote_climate=True, specific_temperature=True),
        ui_config=UIConfiguration(climate_temp_min=16.0, climate_temp_max=30.0, climate_temp_step=0.5),
    )


@pytest.mark.parametrize("lang, target, shown", [
    ("en_US.UTF-8", 16.0, "Lo (16.0 °C)"),
    ("en_US.UTF-8", 30.0, "Hi (30.0 °C)"),
    ("en_US.UTF-8", 21.5, "21.5 °C"),
    ("it_IT.UTF-8", 16.0, "Lo (16.0 °C)"),
    ("de_DE.UTF-8", 30.0, "Max (30.0 °C)"),
])
@pytest.mark.parametrize("command", ["climate-settings", "status"])
def test_target_temperature_shows_lo_hi_and_value(monkeypatch, capsys, command, lang, target, shown):
    monkeypatch.setenv("LANG", lang)
    monkeypatch.delenv("LC_ALL", raising=False)
    _patch_common(monkeypatch, _FakeAPI([_numeric_vehicle()], default_vin="VIN123"))
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", command])
    real_parse = cli.parse_ev_status

    def fake_parse(dashboard):
        ev = real_parse({"evStatus": {}, "climateControl": {}})
        ev.climate_target_temp = target
        return ev

    monkeypatch.setattr(cli, "parse_ev_status", fake_parse)

    assert cli.main() == 0
    out = capsys.readouterr().out
    assert any(line.rstrip().endswith(shown) for line in out.splitlines()), out


def test_target_temperature_without_stored_range_shows_only_the_value(monkeypatch, capsys):
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    vehicle = Vehicle(vin="VIN123", name="CR-V",
                      capabilities=VehicleCapabilities(remote_climate=True, specific_temperature=True))
    _patch_common(monkeypatch, _FakeAPI([vehicle], default_vin="VIN123"))
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "climate-settings"])
    monkeypatch.setattr(cli, "parse_ev_status",
                        lambda dashboard: _climate_settings_ev(climate_target_temp=16.0))

    assert cli.main() == 0
    line = next(row for row in capsys.readouterr().out.splitlines() if row.startswith("Target temperature"))
    assert line.endswith(" 16.0 °C")


def _climate_settings_lines(monkeypatch, capsys, lang, numeric=False, **overrides):
    monkeypatch.setenv("LANG", lang)
    monkeypatch.delenv("LC_ALL", raising=False)
    vehicle = _numeric_vehicle() if numeric else {"vin": "VIN123", "name": "CR-V", "plate": "", "fuel_type": "X"}
    _patch_common(monkeypatch, _FakeAPI([vehicle], default_vin="VIN123"))
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "climate-settings"])
    monkeypatch.setattr(cli, "parse_ev_status",
                        lambda dashboard: _climate_settings_ev(**overrides))
    assert cli.main() == 0
    return [" ".join(line.split()) for line in capsys.readouterr().out.splitlines()]


@pytest.mark.parametrize("preset, shown", [
    ("cooler", "Colder"), ("normal", "Normal"), ("hotter", "Warmer"), ("unknown", "Unknown"),
])
def test_climate_settings_uses_the_app_labels(monkeypatch, capsys, preset, shown):
    lines = _climate_settings_lines(monkeypatch, capsys, "en_US.UTF-8", climate_temp=preset)
    assert f"Target climate: {shown}" in lines
    assert "Pre-conditioning time: 30 mins" in lines
    assert "Current temperature: 21 °C" in lines
    assert "Interior temp: 19 °C" in lines


def test_climate_settings_in_italian(monkeypatch, capsys):
    lines = _climate_settings_lines(monkeypatch, capsys, "it_IT.UTF-8", climate_temp="hotter")
    assert "Climatizzazione desiderata: Più caldo" in lines
    assert "Orario di precondizionamento: 30 min" in lines
    assert "Temperatura attuale: 21 °C" in lines
    assert "Temp. interna: 19 °C" in lines
    assert not any(line.split(":")[0] in {"Temperature", "Duration", "Cabin", "Interior"}
                   for line in lines)


def test_climate_settings_shows_defrost_in_italian(monkeypatch, capsys):
    lines = _climate_settings_lines(monkeypatch, capsys, "it_IT.UTF-8", climate_defrost=False)
    assert "Sbrinamento automatico: Off" in lines


@pytest.mark.parametrize("preset, target, shown", [
    ("unknown", 21.0, "21.0 °C"),
    ("normal", 21.0, "21.0 °C"),
    ("unknown", None, "Unknown"),
])
def test_climate_settings_shows_only_the_temperature_on_numeric_vehicles(monkeypatch, capsys,
                                                                          preset, target, shown):
    lines = _climate_settings_lines(monkeypatch, capsys, "en_US.UTF-8", numeric=True,
                                    climate_temp=preset, climate_target_temp=target)
    assert f"Target temperature: {shown}" in lines
    assert not any(line.startswith("Target climate") for line in lines)


def test_climate_settings_hides_the_preset_in_german(monkeypatch, capsys):
    lines = _climate_settings_lines(monkeypatch, capsys, "de_DE.UTF-8", numeric=True,
                                    climate_temp="unknown", climate_target_temp=21.0)
    assert [line for line in lines if line.startswith("Solltemperatur")] == ["Solltemperatur: 21.0 °C"]


@pytest.mark.parametrize("preset, shown", [("unknown", "Unknown"), ("normal", "Normal")])
def test_climate_settings_shows_only_the_preset_on_other_vehicles(monkeypatch, capsys, preset, shown):
    lines = _climate_settings_lines(monkeypatch, capsys, "en_US.UTF-8",
                                    climate_temp=preset, climate_target_temp=21.0)
    assert f"Target climate: {shown}" in lines
    assert not any(line.startswith("Target temperature") for line in lines)


@pytest.mark.parametrize("lang, extra_args, label", [
    ("en_US.UTF-8", ["--no-defrost"], "Climate start (Auto-Defrost: Off)"),
    ("it_IT.UTF-8", ["--defrost"], "Avvia climatizzatore (Sbrinamento automatico: On)"),
    ("it_IT.UTF-8", ["--temperature", "21.5", "--no-defrost"],
     "Avvia climatizzatore (21.5 °C, Sbrinamento automatico: Off)"),
])
def test_climate_start_label_is_translated(monkeypatch, capsys, lang, extra_args, label):
    monkeypatch.setenv("LANG", lang)
    monkeypatch.delenv("LC_ALL", raising=False)
    _, waited = _run_climate(monkeypatch, _climate_api(), "climate-start", "--yes", *extra_args)
    assert [w[1] for w in waited] == [label]


@pytest.mark.parametrize("lang, extra_args, label", [
    ("en_US.UTF-8", ["--temp", "hotter", "--duration", "20", "--defrost"],
     "Climate settings (Warmer, 20 mins, Auto-Defrost: On)"),
    ("it_IT.UTF-8", ["--temp", "cooler", "--duration", "10", "--no-defrost"],
     "Impostazioni climatizzatore (Più freddo, 10 min, Sbrinamento automatico: Off)"),
])
def test_climate_settings_set_label_is_translated(monkeypatch, capsys, lang, extra_args, label):
    monkeypatch.setenv("LANG", lang)
    monkeypatch.delenv("LC_ALL", raising=False)
    _, waited = _run_climate(monkeypatch, _climate_api(), "climate-settings-set", "--yes", *extra_args)
    assert [w[1] for w in waited] == [label]


def _climate_schedule_out(monkeypatch, capsys, lang, schedule):
    monkeypatch.setenv("LANG", lang)
    monkeypatch.delenv("LC_ALL", raising=False)
    fake_api = _climate_api()
    fake_api.schedule = schedule
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "climate-schedule"])
    assert cli.main() == 0
    return capsys.readouterr().out.splitlines()


SCHEDULE_SLOT_2 = [
    {"enabled": False, "days": ["sun"], "start_time": "06:00"},
    {"enabled": True, "days": ["mon", "wed", "sun"], "start_time": "07:30"},
]


@pytest.mark.parametrize("lang, line", [
    ("en_US.UTF-8", "Climate schedule 2: Mon,Wed,Sun  07:30"),
    ("it_IT.UTF-8", "Programma di climatizzazione 2: lun,mer,dom  07:30"),
    ("hu_HU.UTF-8", "2. klímaterv: H,Sze,V  07:30"),
])
def test_climate_schedule_is_translated(monkeypatch, capsys, lang, line):
    assert _climate_schedule_out(monkeypatch, capsys, lang, SCHEDULE_SLOT_2) == [line]


def test_climate_schedule_keeps_an_unexpected_day_as_is(monkeypatch, capsys):
    schedule = [{"enabled": True, "days": ["mon", "xyz"], "start_time": "07:30"}]
    assert _climate_schedule_out(monkeypatch, capsys, "it_IT.UTF-8", schedule) == [
        "Programma di climatizzazione 1: lun,xyz  07:30"]


@pytest.mark.parametrize("lang, line", [
    ("en_US.UTF-8", "No climate schedule set."),
    ("it_IT.UTF-8", "Nessun programma di climatizzazione impostato."),
])
def test_climate_schedule_empty_is_translated(monkeypatch, capsys, lang, line):
    schedule = [{"enabled": False, "days": [], "start_time": "00:00"}]
    assert _climate_schedule_out(monkeypatch, capsys, lang, schedule) == [line]


def test_climate_settings_shows_unknown_climate_state(monkeypatch, capsys):
    lines = _climate_settings_lines(monkeypatch, capsys, "it_IT.UTF-8", climate_active=None)
    assert "Controllo del clima: Sconosciuto" in lines


@pytest.mark.parametrize("active, shown", [(True, "ON"), (False, "OFF"), (None, "Unknown")])
def test_watch_shows_climate_state(active, shown):
    line = cli._format_watch_fields({"climate_active": active},
                                    {"climate_active": cli.WATCH_FIELDS["climate_active"]},
                                    prev={"climate_active": "x"}, t=cli.get_translator("en"))
    assert line == f"Climate: {shown}"


def test_status_shows_unknown_climate_state(monkeypatch, capsys):
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    fake_api = _FakeAPI([
        {"vin": "VIN123", "name": "Prelude", "plate": "", "fuel_type": "H"},
    ], default_vin="VIN123")
    payload = fake_api._dashboard_payload()
    payload.setdefault("climateControl", {}).setdefault("status", {}).pop("isActive", None)
    monkeypatch.setattr(fake_api, "_dashboard_payload", lambda: payload)
    _patch_common(monkeypatch, fake_api)
    monkeypatch.setattr(cli.sys, "argv", ["pymyhondaplus", "status"])
    assert cli.main() == 0
    lines = [" ".join(line.split()) for line in capsys.readouterr().out.splitlines()]
    assert "Climate control: Unknown" in lines
