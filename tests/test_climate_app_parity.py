"""Climate behavior that matches the My Honda+ app (issue #45)."""

import copy
import time
from unittest.mock import MagicMock

import pytest

from pymyhondaplus import api as api_module
from pymyhondaplus.api import (
    AuthTokens,
    HondaAPI,
    HondaAPIError,
    UIConfiguration,
    Vehicle,
    VehicleCapabilities,
    parse_climate_schedule,
    parse_ev_status,
)

VIN = "VIN123"


# -- Helpers -----------------------------------------------------------------


def _response(status_code, payload):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = ""
    return resp


class FakeServer:
    """Answers the requests HondaAPI sends, and records them."""

    def __init__(self, dashboard):
        self.dashboard = dashboard
        self.calls = []
        self.poll_status = {}
        self.fail_refresh = False
        self.no_status_uri = False
        self._next_id = 0

    def _command(self):
        self._next_id += 1
        if self.no_status_uri:
            return _response(202, {})
        return _response(202, {"statusQueryGetUri": f"https://x/status?id=cmd-{self._next_id}"})

    def __call__(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs.get("json")))
        if method == "GET" and path.startswith("/tsp/dashboard-latest"):
            return _response(200, copy.deepcopy(self.dashboard))
        if method == "GET" and path.startswith("/euw/tsp/async-command-status"):
            command_id = path.split("id=")[1]
            status = self.poll_status.get(command_id, "success")
            return _response(200, {"output": {"RequestStatus": status}})
        if method == "POST" and path.startswith("/tsp/dashboard?"):
            if self.fail_refresh:
                raise RuntimeError("refresh failed")
            return self._command()
        if method == "POST" and path.startswith("/tsp/remote-climate"):
            return self._command()
        if method == "PUT" and path.startswith("/tsp/remote-climate-schedule"):
            return self._command()
        raise AssertionError(f"unexpected request {method} {path}")

    def bodies(self, path_prefix):
        return [body for method, path, body in self.calls
                if method in ("POST", "PUT") and path.startswith(path_prefix)]

    def sent(self, path_prefix):
        return len(self.bodies(path_prefix))


def dashboard(ev=None, control=None, status=None):
    evstatus = {
        "acTempVal": "normal",
        "acDurationSetting": "30",
        "acDefAutoSetting": "def auto on",
        "acTempCelsiusVal": 21.5,
        "intTemp": "15",
    }
    evstatus.update(ev or {})
    climate_status = {
        "isActive": False,
        "canBeEnabled": True,
        "remainingTimeInMinutes": 0,
    }
    climate_status.update(status or {})
    climate_control = {"status": climate_status}
    climate_control.update(control or {})
    return {
        "timestamp": "2026-12-04T10:00:00+00:00",
        "evStatus": evstatus,
        "climateControl": climate_control,
    }


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(api_module.time, "time", fake)
    monkeypatch.setattr(api_module.time, "sleep", lambda seconds: None)
    return fake


def make_api(dash=None, *, remote_engine=False, specific=False, schedule=True,
             remote_climate=True, ui=None, vehicles=True):
    api = HondaAPI()
    api.tokens = AuthTokens(access_token="tok", refresh_token="ref",
                            expires_at=time.time() + 10**9)
    if vehicles:
        caps = VehicleCapabilities(
            remote_climate=remote_climate,
            climate_schedule=schedule,
            remote_engine=remote_engine,
            specific_temperature=specific,
        )
        config = ui if ui is not None else UIConfiguration(
            climate_temp_min=15.0, climate_temp_max=29.0,
            climate_temp_step=0.5, climate_temp_default=20.0,
        )
        api.tokens.vehicles = [Vehicle(vin=VIN, name="Test", capabilities=caps, ui_config=config)]
    api._storage = MagicMock()
    server = FakeServer(dash if dash is not None else dashboard())
    api._request = server
    api.get_vehicles = MagicMock(return_value=list(api.tokens.vehicles))
    return api, server


def run(api, command_id):
    """Wait for a command the way consumers do."""
    return api.wait_for_command(command_id, timeout=5, poll_interval=0)


# -- Dashboard parsing -------------------------------------------------------


class TestParsePreset:
    @pytest.mark.parametrize("raw, expected", [
        ("cool", "cooler"), ("normal", "normal"), ("warm", "hotter"),
    ])
    def test_presets(self, raw, expected):
        assert parse_ev_status(dashboard({"acTempVal": raw})).climate_temp == expected

    @pytest.mark.parametrize("raw", [
        "05", "04", "03", "cooler", "hotter", "17", "Lo", "Hi",
        "unknown", "not specified", "Cool", " cool", None,
    ])
    def test_anything_else_is_no_preset(self, raw):
        assert parse_ev_status(dashboard({"acTempVal": raw})).climate_temp == "unknown"

    def test_missing_is_no_preset(self):
        dash = dashboard()
        del dash["evStatus"]["acTempVal"]
        assert parse_ev_status(dash).climate_temp == "unknown"


class TestParseDuration:
    @pytest.mark.parametrize("raw, expected", [
        ("10", 10), ("20", 20), ("30", 30), (30, 30), ("not specified", -1),
    ])
    def test_values(self, raw, expected):
        assert parse_ev_status(dashboard({"acDurationSetting": raw})).climate_duration == expected

    @pytest.mark.parametrize("raw", ["unknown", "20.9", "40", "0", "Not Specified", None])
    def test_anything_else_is_no_duration(self, raw):
        assert parse_ev_status(dashboard({"acDurationSetting": raw})).climate_duration is None

    def test_missing_is_no_duration(self):
        dash = dashboard()
        del dash["evStatus"]["acDurationSetting"]
        assert parse_ev_status(dash).climate_duration is None


class TestParseDefrost:
    @pytest.mark.parametrize("raw, expected", [
        ("def auto on", True), ("def auto off", False),
    ])
    def test_exact_values(self, raw, expected):
        assert parse_ev_status(dashboard({"acDefAutoSetting": raw})).climate_defrost is expected

    @pytest.mark.parametrize("raw", ["DEF AUTO ON", " def auto on", "def auto on ", "def auto off x", "unknown"])
    def test_anything_else_is_unknown(self, raw):
        assert parse_ev_status(dashboard({"acDefAutoSetting": raw})).climate_defrost is None


class TestParseTargetTemperature:
    @pytest.mark.parametrize("raw, expected", [(21.5, 21.5), ("21.5", 21.5), (0, 0.0), ("0", 0.0)])
    def test_reported_value_is_kept(self, raw, expected):
        assert parse_ev_status(dashboard({"acTempCelsiusVal": raw})).climate_target_temp == expected

    @pytest.mark.parametrize("raw", [None, "", "abc"])
    def test_unusable_value_is_none(self, raw):
        assert parse_ev_status(dashboard({"acTempCelsiusVal": raw})).climate_target_temp is None


class TestParseClimateStatus:
    def test_running_as_reported(self):
        assert parse_ev_status(dashboard(status={"isActive": True})).climate_active is True
        assert parse_ev_status(dashboard(status={"isActive": False})).climate_active is False

    def test_running_missing_is_none(self):
        dash = dashboard()
        del dash["climateControl"]["status"]["isActive"]
        assert parse_ev_status(dash).climate_active is None

    def test_remaining_time_and_can_be_enabled(self):
        ev = parse_ev_status(dashboard(status={"remainingTimeInMinutes": 12, "canBeEnabled": False}))
        assert ev.climate_remaining_time == 12
        assert ev.climate_can_be_enabled is False

    def test_missing_status_values_are_none(self):
        ev = parse_ev_status({"evStatus": {}})
        assert ev.climate_active is None
        assert ev.climate_remaining_time is None
        assert ev.climate_can_be_enabled is None

    @pytest.mark.parametrize("raw, expected", [
        ("not specified", -1), ("Not Specified", -1), ("10", 10), ("20", 20),
        ("30", None), ("unknown", None), (None, None),
    ])
    def test_total_time(self, raw, expected):
        assert parse_ev_status(dashboard({"acTotalTime": raw})).climate_total_time == expected

    def test_extension_values(self):
        options = [{"extensionTimeInMinutes": 10, "state": "enabled"}]
        ev = parse_ev_status(dashboard(control={
            "maxExtensionTimeInMinutes": 20,
            "currentExtensionTimeInMinutes": 10,
            "canBeExtendedMultipleTimes": False,
            "extensionOptions": options,
        }))
        assert ev.climate_max_extension_time == 20
        assert ev.climate_current_extension_time == 10
        assert ev.climate_can_be_extended_multiple_times is False
        assert ev.climate_extension_options == options

    def test_missing_extension_values(self):
        ev = parse_ev_status(dashboard())
        assert ev.climate_max_extension_time == 0
        assert ev.climate_current_extension_time == 0
        assert ev.climate_can_be_extended_multiple_times is None
        assert ev.climate_extension_options == []

    @pytest.mark.parametrize("raw, expected", [("15.5", 15), ("15", 15), ("-3.7", -3), ("unknown", None)])
    def test_interior_temperature_is_a_whole_number(self, raw, expected):
        interior = parse_ev_status(dashboard({"intTemp": raw})).interior_temp
        assert interior == expected
        assert interior is None or type(interior) is int


class TestExtensionAvailability:
    def _ev(self, options, current=0, multiple=None):
        control = {"extensionOptions": options, "currentExtensionTimeInMinutes": current}
        if multiple is not None:
            control["canBeExtendedMultipleTimes"] = multiple
        return parse_ev_status(dashboard(control=control))

    @pytest.mark.parametrize("state, offered, usable", [
        ("enabled", True, True),
        ("disabled", True, False),
        ("unsupported", False, False),
        ("other", False, False),
    ])
    def test_state(self, state, offered, usable):
        ev = self._ev([{"extensionTimeInMinutes": 10, "state": state}])
        assert ev.climate_extension_offered(10) is offered
        assert ev.climate_extension_usable(10) is usable

    def test_missing_entry_is_not_offered(self):
        ev = self._ev([{"extensionTimeInMinutes": 10, "state": "enabled"}])
        assert ev.climate_extension_offered(20) is False

    def test_minutes_must_be_a_number(self):
        ev = self._ev([{"extensionTimeInMinutes": "10", "state": "enabled"}])
        assert ev.climate_extension_offered(10) is False

    def test_only_the_first_matching_entry_counts(self):
        ev = self._ev([
            {"extensionTimeInMinutes": 20, "state": "unsupported"},
            {"extensionTimeInMinutes": 20, "state": "enabled"},
        ])
        assert ev.climate_extension_offered(20) is False

    def test_cannot_extend_again(self):
        options = [{"extensionTimeInMinutes": 10, "state": "enabled"}]
        assert self._ev(options, current=10, multiple=False).climate_extension_usable(10) is False
        assert self._ev(options, current=10, multiple=True).climate_extension_usable(10) is True
        assert self._ev(options, current=10).climate_extension_usable(10) is True
        assert self._ev(options, current=0, multiple=False).climate_extension_usable(10) is True


# -- Starting climate --------------------------------------------------------


def _start_bodies(server):
    return [b for b in server.bodies("/tsp/remote-climate?") if b.get("command") == "start"]


class TestStartFromDashboard:
    def test_uses_dashboard_values(self, clock):
        api, server = make_api(specific=True)
        api.remote_climate_start(VIN)
        assert _start_bodies(server) == [{
            "command": "start",
            "temperatureMode": "specific",
            "temperature": 21.5,
            "autoDefrosterSetting": "autoOn",
        }]

    @pytest.mark.parametrize("raw", ["def auto off", "unknown", None])
    def test_defrost_off_or_unknown_sends_auto_off(self, clock, raw):
        api, server = make_api(dashboard({"acDefAutoSetting": raw}))
        api.remote_climate_start(VIN)
        assert _start_bodies(server)[0]["autoDefrosterSetting"] == "autoOff"

    def test_reported_temperature_is_sent_as_is(self, clock):
        api, server = make_api(dashboard({"acTempCelsiusVal": "22"}))
        api.remote_climate_start(VIN)
        assert _start_bodies(server)[0]["temperature"] == "22"

    def test_reported_zero_is_kept(self, clock):
        api, server = make_api(dashboard({"acTempCelsiusVal": 0}))
        api.remote_climate_start(VIN)
        assert _start_bodies(server)[0]["temperature"] == 0

    def test_missing_temperature_uses_default(self, clock):
        dash = dashboard()
        del dash["evStatus"]["acTempCelsiusVal"]
        api, server = make_api(dash)
        api.remote_climate_start(VIN)
        assert _start_bodies(server)[0]["temperature"] == 20.0

    def test_missing_temperature_without_default_sends_zero(self, clock):
        dash = dashboard()
        del dash["evStatus"]["acTempCelsiusVal"]
        api, server = make_api(dash, ui=UIConfiguration())
        api.remote_climate_start(VIN)
        assert _start_bodies(server)[0]["temperature"] == 0

    def test_requires_remote_climate(self, clock):
        api, server = make_api(remote_climate=False)
        with pytest.raises(ValueError, match="remote_climate"):
            api.remote_climate_start(VIN)
        assert _start_bodies(server) == []


class TestStartRemoteEngine:
    def test_no_last_temperature_sends_none(self, clock):
        api, server = make_api(remote_engine=True, specific=True)
        api.remote_climate_start(VIN)
        assert "temperature" not in _start_bodies(server)[0]

    def test_reuses_last_temperature(self, clock):
        api, server = make_api(remote_engine=True, specific=True)
        api.remote_climate_start(VIN, temperature=23.0)
        api.remote_climate_start(VIN)
        assert [b.get("temperature") for b in _start_bodies(server)] == [23.0, 23.0]

    def test_extendable_vehicle_uses_dashboard_temperature(self, clock):
        api, server = make_api(dashboard(control={"canBeExtendedMultipleTimes": True}),
                               remote_engine=True, specific=True)
        api.remote_climate_start(VIN, temperature=23.0)
        api.remote_climate_start(VIN)
        assert _start_bodies(server)[1]["temperature"] == 21.5

    def test_last_temperature_is_recorded_before_the_result(self, clock):
        api, server = make_api(remote_engine=True, specific=True)
        command_id = api.remote_climate_start(VIN, temperature=23.0)
        server.poll_status[command_id] = "failure"
        run(api, command_id)
        api.remote_climate_start(VIN)
        assert _start_bodies(server)[1]["temperature"] == 23.0

    def test_last_temperature_is_saved_with_the_tokens(self, clock):
        api, server = make_api(remote_engine=True, specific=True)
        api.remote_climate_start(VIN, temperature=23.0)
        saved = api._storage.save_tokens.call_args.args[0]
        restored = HondaAPI()
        restored.tokens = AuthTokens.from_dict(saved)
        assert restored.tokens.climate[VIN]["last_temperature"] == 23.0

    def test_other_vehicles_record_nothing(self, clock):
        api, server = make_api(specific=True)
        api.remote_climate_start(VIN, temperature=23.0)
        api.remote_climate_start(VIN)
        assert _start_bodies(server)[1]["temperature"] == 21.5


class TestStartWithCallerValues:
    def test_caller_defrost_and_temperature(self, clock):
        api, server = make_api(specific=True)
        api.remote_climate_start(VIN, temperature=23.5, defrost=False)
        body = _start_bodies(server)[0]
        assert body["temperature"] == 23.5
        assert body["autoDefrosterSetting"] == "autoOff"

    def test_caller_defrost_on_overrides_dashboard(self, clock):
        api, server = make_api(dashboard({"acDefAutoSetting": "def auto off"}))
        api.remote_climate_start(VIN, defrost=True)
        assert _start_bodies(server)[0]["autoDefrosterSetting"] == "autoOn"

    def test_temperature_requires_specific_temperature(self, clock):
        api, server = make_api(specific=False)
        with pytest.raises(ValueError, match="specific_temperature"):
            api.remote_climate_start(VIN, temperature=21.5)
        assert _start_bodies(server) == []

    @pytest.mark.parametrize("temperature", [15.0, 15.5, 28.5, 29.0])
    def test_accepts_picker_values(self, clock, temperature):
        api, server = make_api(specific=True)
        api.remote_climate_start(VIN, temperature=temperature)
        assert _start_bodies(server)[0]["temperature"] == temperature

    @pytest.mark.parametrize("temperature", [14.5, 29.5, 21.3, 0])
    def test_rejects_other_values(self, clock, temperature):
        api, server = make_api(specific=True)
        with pytest.raises(ValueError, match="temperature"):
            api.remote_climate_start(VIN, temperature=temperature)
        assert _start_bodies(server) == []

    def test_maximum_only_when_the_steps_reach_it(self, clock):
        api, _ = make_api(specific=True, ui=UIConfiguration(
            climate_temp_min=15.0, climate_temp_max=16.0, climate_temp_step=0.75))
        api.remote_climate_start(VIN, temperature=15.75)
        with pytest.raises(ValueError, match="temperature"):
            api.remote_climate_start(VIN, temperature=16.0)

    def test_missing_limits_count_as_zero(self, clock):
        api, _ = make_api(specific=True, ui=UIConfiguration(climate_temp_min=18.0))
        api.remote_climate_start(VIN, temperature=18.0)
        with pytest.raises(ValueError, match="temperature"):
            api.remote_climate_start(VIN, temperature=18.5)


# -- Running state after a command -------------------------------------------


class TestDashboardFlags:
    def _api(self, **kwargs):
        return make_api(dashboard(status={"isActive": False}), remote_engine=True, **kwargs)

    def test_start_counts_as_running_for_20_seconds_from_sending(self, clock):
        api, server = self._api()
        command_id = api.remote_climate_start(VIN)
        clock.now += 15
        assert run(api, command_id).success
        dash = api.get_dashboard_cached(VIN)
        clock.now += 5.9
        assert api.get_ev_status(VIN, dash).climate_active is True
        clock.now += 0.2
        assert api.get_ev_status(VIN, dash).climate_active is False

    def test_stop_counts_as_stopped_for_30_seconds(self, clock):
        api, server = make_api(dashboard(status={"isActive": True}), remote_engine=True)
        command_id = api.remote_climate_stop(VIN)
        run(api, command_id)
        dash = api.get_dashboard_cached(VIN)
        clock.now += 30
        assert api.get_ev_status(VIN, dash).climate_active is False
        clock.now += 1
        assert api.get_ev_status(VIN, dash).climate_active is True

    def test_failed_command_sets_no_flag(self, clock):
        api, server = self._api()
        command_id = api.remote_climate_start(VIN)
        server.poll_status[command_id] = "failure"
        run(api, command_id)
        dash = api.get_dashboard_cached(VIN)
        assert api.get_ev_status(VIN, dash).climate_active is False

    def test_start_flag_wins_over_stop_flag(self, clock):
        api, server = self._api()
        run(api, api.remote_climate_stop(VIN))
        run(api, api.remote_climate_start(VIN))
        dash = api.get_dashboard_cached(VIN)
        assert api.get_ev_status(VIN, dash).climate_active is True

    def test_other_vehicles_have_no_flags(self, clock):
        api, server = make_api(dashboard(status={"isActive": False}))
        run(api, api.remote_climate_start(VIN))
        dash = api.get_dashboard_cached(VIN)
        assert api.get_ev_status(VIN, dash).climate_active is False

    def test_flags_are_saved_with_the_tokens(self, clock):
        api, server = self._api()
        run(api, api.remote_climate_start(VIN))
        saved = api._storage.save_tokens.call_args.args[0]
        assert saved["climate"][VIN]["flags"]["climateStart"] == clock.now


class TestLocalStateAfterCommand:
    @pytest.mark.parametrize("duration, expected", [("20", 20), ("not specified", -1), ("unknown", 10)])
    def test_start_sets_running_and_remaining_time(self, clock, duration, expected):
        dash = dashboard({"acDurationSetting": duration}, status={"isActive": False})
        api, server = make_api(dash)
        run(api, api.remote_climate_start(VIN))
        ev = api.get_ev_status(VIN, dash)
        assert ev.climate_active is True
        assert ev.climate_remaining_time == expected

    def test_stop_sets_stopped(self, clock):
        dash = dashboard(status={"isActive": True, "remainingTimeInMinutes": 7})
        api, server = make_api(dash)
        run(api, api.remote_climate_stop(VIN))
        ev = api.get_ev_status(VIN, dash)
        assert ev.climate_active is False
        assert ev.climate_remaining_time == 0

    def test_next_dashboard_read_clears_it(self, clock):
        dash = dashboard(status={"isActive": False})
        api, server = make_api(dash)
        run(api, api.remote_climate_start(VIN))
        fresh = api.get_dashboard_cached(VIN)
        assert api.get_ev_status(VIN, fresh).climate_active is False

    def test_public_dashboard_read_clears_it(self, clock):
        dash = dashboard(status={"isActive": False})
        api, server = make_api(dash)
        run(api, api.remote_climate_start(VIN))
        api.get_dashboard(VIN)
        assert api.get_ev_status(VIN, dash).climate_active is False

    @pytest.mark.parametrize("read", [
        lambda api: api.get_climate_schedule(VIN),
        lambda api: api.get_charge_schedule(VIN),
        lambda api: api.set_climate_schedule(VIN, [{}]),
        lambda api: api.set_climate_settings(VIN, duration=30),
    ])
    def test_reads_inside_other_methods_keep_it(self, clock, read):
        dash = dashboard(status={"isActive": False})
        api, server = make_api(dash)
        run(api, api.remote_climate_start(VIN))
        read(api)
        assert api.get_ev_status(VIN, dash).climate_active is True

    def test_extension_after_start_uses_it(self, clock):
        options = [{"extensionTimeInMinutes": 10, "state": "enabled"}]
        api, server = make_api(dashboard(status={"isActive": False}, control={"extensionOptions": options}))
        run(api, api.remote_climate_start(VIN))
        assert api.remote_climate_extend(VIN, 10)

    def test_settings_after_start_see_climate_running(self, clock):
        api, server = make_api(dashboard(status={"isActive": False}), schedule=False)
        run(api, api.remote_climate_start(VIN))
        with pytest.raises(ValueError, match="climate settings"):
            api.set_climate_settings(VIN, duration=10)

    def test_failed_command_changes_nothing(self, clock):
        dash = dashboard(status={"isActive": False})
        api, server = make_api(dash)
        command_id = api.remote_climate_start(VIN)
        server.poll_status[command_id] = "failure"
        run(api, command_id)
        assert api.get_ev_status(VIN, dash).climate_active is False

    def test_not_saved_with_the_tokens(self, clock):
        dash = dashboard(status={"isActive": False})
        api, server = make_api(dash)
        run(api, api.remote_climate_start(VIN))
        restored = HondaAPI()
        restored.tokens = AuthTokens.from_dict(api.tokens.to_dict())
        assert restored.get_ev_status(VIN, dash).climate_active is False


# -- Extending climate -------------------------------------------------------


def _running(options=None, **control):
    control.setdefault("extensionOptions", options if options is not None else [
        {"extensionTimeInMinutes": 10, "state": "enabled"},
        {"extensionTimeInMinutes": 20, "state": "enabled"},
    ])
    return dashboard(status={"isActive": True}, control=control)


class TestExtend:
    @pytest.mark.parametrize("minutes", [10, 20])
    def test_body(self, clock, minutes):
        api, server = make_api(_running())
        api.remote_climate_extend(VIN, minutes)
        assert server.bodies("/tsp/remote-climate?") == [
            {"command": "temporarySetting", "extend": str(minutes)}
        ]

    @pytest.mark.parametrize("minutes", [5, 30, "10"])
    def test_rejects_other_times(self, clock, minutes):
        api, server = make_api(_running())
        with pytest.raises(ValueError):
            api.remote_climate_extend(VIN, minutes)

    def test_requires_running_climate(self, clock):
        api, server = make_api(dashboard(status={"isActive": False}, control={
            "extensionOptions": [{"extensionTimeInMinutes": 10, "state": "enabled"}]}))
        with pytest.raises(ValueError, match="running"):
            api.remote_climate_extend(VIN, 10)
        assert server.sent("/tsp/remote-climate?") == 0

    def test_requires_offered_extension(self, clock):
        api, server = make_api(_running([{"extensionTimeInMinutes": 10, "state": "enabled"}]))
        with pytest.raises(ValueError, match="20"):
            api.remote_climate_extend(VIN, 20)

    def test_disabled_extension(self, clock):
        api, server = make_api(_running([{"extensionTimeInMinutes": 10, "state": "disabled"}]))
        with pytest.raises(ValueError, match="10"):
            api.remote_climate_extend(VIN, 10)

    def test_cannot_extend_twice(self, clock):
        api, server = make_api(_running(currentExtensionTimeInMinutes=10,
                                        canBeExtendedMultipleTimes=False))
        with pytest.raises(ValueError):
            api.remote_climate_extend(VIN, 10)

    def test_requires_remote_climate(self, clock):
        api, server = make_api(_running(), remote_climate=False)
        with pytest.raises(ValueError, match="remote_climate"):
            api.remote_climate_extend(VIN, 10)

    def test_success_refreshes_the_dashboard_then_sets_running(self, clock):
        dash = _running()
        api, server = make_api(dash)
        result = run(api, api.remote_climate_extend(VIN, 10))
        assert result.success
        assert server.sent("/tsp/dashboard?") == 1
        stale = dashboard({"acDurationSetting": "20"}, status={"isActive": False})
        ev = api.get_ev_status(VIN, stale)
        assert ev.climate_active is True
        assert ev.climate_remaining_time == 30

    def test_refresh_after_extension_is_not_awaited(self, clock):
        api, server = make_api(_running())
        assert run(api, api.remote_climate_extend(VIN, 10)).success
        polled = [path for method, path, _ in server.calls
                  if method == "GET" and path.startswith("/euw/tsp/async-command-status")]
        assert polled and all(path.endswith("id=cmd-1") for path in polled)

    def test_failed_refresh_does_not_undo_the_extension(self, clock):
        dash = _running()
        api, server = make_api(dash)
        server.fail_refresh = True
        assert run(api, api.remote_climate_extend(VIN, 10)).success
        assert api.get_ev_status(VIN, dashboard(status={"isActive": False})).climate_active is True

    def test_failed_extension_does_not_refresh(self, clock):
        api, server = make_api(_running())
        command_id = api.remote_climate_extend(VIN, 10)
        server.poll_status[command_id] = "failure"
        run(api, command_id)
        assert server.sent("/tsp/dashboard?") == 0


# -- Saving climate settings -------------------------------------------------


def _settings(server):
    return server.bodies("/tsp/remote-climate-settings")


class TestSettingsAccess:
    def test_allowed_with_remote_climate_when_not_running(self, clock):
        api, server = make_api(schedule=False)
        api.set_climate_settings(VIN, duration=10)
        assert len(_settings(server)) == 1

    def test_blocked_while_running_without_schedule(self, clock):
        api, server = make_api(dashboard(status={"isActive": True}), schedule=False)
        with pytest.raises(ValueError):
            api.set_climate_settings(VIN, duration=10)
        assert _settings(server) == []

    def test_blocked_when_settings_button_is_hidden_without_schedule(self, clock):
        api, server = make_api(schedule=False, ui=UIConfiguration(hide_climate_settings=True))
        with pytest.raises(ValueError):
            api.set_climate_settings(VIN, duration=10)

    def test_schedule_capability_allows_it_anyway(self, clock):
        api, server = make_api(dashboard(status={"isActive": True}), remote_climate=False,
                               ui=UIConfiguration(hide_climate_settings=True))
        api.set_climate_settings(VIN, duration=10)
        assert len(_settings(server)) == 1

    def test_blocked_without_either_capability(self, clock):
        api, server = make_api(remote_climate=False, schedule=False)
        with pytest.raises(ValueError):
            api.set_climate_settings(VIN, duration=10)


class TestSettingsWhenToSend:
    def test_nothing_changed_sends_nothing(self, clock):
        api, server = make_api()
        assert api.set_climate_settings(VIN) == ""
        assert api.set_climate_settings(VIN, temp="normal", duration=30, defrost=True) == ""
        assert _settings(server) == []

    @pytest.mark.parametrize("ev", [
        {"acTempVal": "unknown"},
        {"acDefAutoSetting": "unknown"},
    ])
    def test_unreported_preset_or_defrost_counts_as_changed(self, clock, ev):
        api, server = make_api(dashboard(ev))
        assert api.set_climate_settings(VIN) != ""
        assert len(_settings(server)) == 1

    @pytest.mark.parametrize("duration", ["unknown", None])
    def test_missing_duration_blocks_unless_chosen(self, clock, duration):
        api, server = make_api(dashboard({"acDurationSetting": duration}))
        assert api.set_climate_settings(VIN, temp="hotter") == ""
        assert _settings(server) == []
        api.set_climate_settings(VIN, temp="hotter", duration=20)
        assert _settings(server)[0]["acDurationSetting"] == "20"

    def test_not_specified_duration_does_not_block(self, clock):
        api, server = make_api(dashboard({"acDurationSetting": "not specified"}))
        api.set_climate_settings(VIN, temp="hotter")
        assert "acDurationSetting" not in _settings(server)[0]

    def test_unknown_vehicle_sends_nothing(self, clock):
        api, server = make_api(vehicles=False)
        assert api.set_climate_settings(VIN, duration=10) == ""
        assert _settings(server) == []


class TestSettingsRequest:
    def test_preset_vehicle(self, clock):
        api, server = make_api()
        api.set_climate_settings(VIN, temp="hotter")
        assert _settings(server) == [{
            "acDefSetting": "autoOn",
            "acTempVal": "03",
            "acDurationSetting": "30",
            "temperature": 21.5,
            "temperatureMode": "simple",
        }]

    def test_only_the_changed_setting_changes(self, clock):
        api, server = make_api(dashboard({"acTempVal": "cool", "acDurationSetting": "10",
                                          "acDefAutoSetting": "def auto off"}))
        api.set_climate_settings(VIN, duration=20)
        assert _settings(server)[0] == {
            "acDefSetting": "autoOff",
            "acTempVal": "05",
            "acDurationSetting": "20",
            "temperature": 21.5,
            "temperatureMode": "simple",
        }

    def test_no_preset_leaves_it_out(self, clock):
        api, server = make_api(dashboard({"acTempVal": "17"}), specific=True)
        api.set_climate_settings(VIN, temperature=22.0)
        body = _settings(server)[0]
        assert "acTempVal" not in body
        assert body["temperature"] == 22.0
        assert body["temperatureMode"] == "specific"

    def test_preset_vehicle_rejects_temperature(self, clock):
        api, server = make_api()
        with pytest.raises(ValueError, match="specific_temperature"):
            api.set_climate_settings(VIN, temperature=22.0)

    def test_specific_vehicle_rejects_preset(self, clock):
        api, server = make_api(specific=True)
        with pytest.raises(ValueError):
            api.set_climate_settings(VIN, temp="hotter")

    def test_specific_vehicle_rejects_temperature_outside_picker(self, clock):
        api, server = make_api(specific=True)
        with pytest.raises(ValueError, match="temperature"):
            api.set_climate_settings(VIN, temperature=22.2)

    def test_reported_temperature_is_sent_without_range_check(self, clock):
        api, server = make_api(dashboard({"acTempCelsiusVal": 40}), specific=True)
        api.set_climate_settings(VIN, defrost=False)
        assert _settings(server)[0]["temperature"] == 40

    @pytest.mark.parametrize("raw", [0, "", None])
    def test_zero_or_missing_temperature_starts_from_default(self, clock, raw):
        api, server = make_api(dashboard({"acTempCelsiusVal": raw}))
        api.set_climate_settings(VIN, duration=10)
        assert _settings(server)[0]["temperature"] == 20.0

    def test_choosing_the_default_again_is_no_change(self, clock):
        api, server = make_api(dashboard({"acTempCelsiusVal": 0}), specific=True)
        assert api.set_climate_settings(VIN, temperature=20.0) == ""

    @pytest.mark.parametrize("kwargs", [{"temp": "warm"}, {"duration": 15}, {"defrost": "yes"}])
    def test_rejects_invalid_arguments(self, clock, kwargs):
        api, server = make_api()
        with pytest.raises(ValueError):
            api.set_climate_settings(VIN, **kwargs)


# -- Climate schedule --------------------------------------------------------


def _schedule_dashboard(entries):
    dash = dashboard()
    dash["evStatus"]["acTimerSettings"] = entries
    return dash


def _entry(command="ON", days="mon", time_="0700"):
    return {"acTimerCommand": command, "acDayOfWeek": days,
            "acTimerOption": {"acStartTime1": time_}}


EMPTY = {"enabled": False, "days": [], "start_time": "00:00"}


class TestParseSchedule:
    def test_seven_empty_entries_by_default(self):
        assert parse_climate_schedule({}) == [EMPTY] * 7

    def test_entries_replace_the_defaults_in_order(self):
        rules = parse_climate_schedule(_schedule_dashboard([_entry(days="mon,tue", time_="0730")]))
        assert rules[0] == {"enabled": True, "days": ["mon", "tue"], "start_time": "07:30"}
        assert rules[1:] == [EMPTY] * 6

    @pytest.mark.parametrize("command", ["timer", "on", "OFF", "off", ""])
    def test_only_upper_case_on_is_active(self, command):
        rules = parse_climate_schedule(_schedule_dashboard([_entry(command=command)]))
        assert rules[0] == EMPTY

    @pytest.mark.parametrize("days", ["invalid", "unknown"])
    def test_no_days(self, days):
        assert parse_climate_schedule(_schedule_dashboard([_entry(days=days)]))[0]["days"] == []

    def test_only_exact_day_names_count(self):
        rules = parse_climate_schedule(_schedule_dashboard([_entry(days="mon, tue,WED,sun,sun,unknown")]))
        assert rules[0]["days"] == ["mon", "sun", "sun"]

    @pytest.mark.parametrize("raw, expected", [
        ("unknown", "00:00"), ("9999", "00:00"), ("0705", "07:05"),
        ("2500", "01:00"), ("0075", "01:15"),
    ])
    def test_start_time(self, raw, expected):
        rules = parse_climate_schedule(_schedule_dashboard([_entry(time_=raw)]))
        assert rules[0]["start_time"] == expected


def _schedule_bodies(server):
    return server.bodies("/tsp/remote-climate-schedule")


class TestSetSchedule:
    def _api(self, entries):
        return make_api(_schedule_dashboard(entries))

    def test_sends_the_dashboard_list_with_the_changes(self, clock):
        api, server = self._api([_entry(days="mon", time_="0700"),
                                 _entry(command="OFF", days="tue", time_="0800")])
        api.set_climate_schedule(VIN, [{}, {"enabled": True, "days": ["fri"], "start_time": "09:00"}])
        settings = _schedule_bodies(server)[0]["acTimerSettings"]
        assert settings[0] == {"acDayOfWeek": "mon", "acTimerCommand": "timer",
                               "acTimerOption": {"acStartTime1": "0700"}}
        assert settings[1] == {"acDayOfWeek": "fri", "acTimerCommand": "timer",
                               "acTimerOption": {"acStartTime1": "0900"}}
        assert settings[2] == {"acDayOfWeek": "", "acTimerCommand": "off",
                               "acTimerOption": {"acStartTime1": "0000"}}
        assert len(settings) == 7
        assert _schedule_bodies(server)[0]["vin"] == VIN

    def test_turning_an_entry_off_keeps_days_and_time(self, clock):
        api, server = self._api([_entry(days="mon,wed", time_="0700")])
        api.set_climate_schedule(VIN, [{"enabled": False}])
        assert _schedule_bodies(server)[0]["acTimerSettings"][0] == {
            "acDayOfWeek": "mon,wed", "acTimerCommand": "off",
            "acTimerOption": {"acStartTime1": "0700"},
        }

    def test_empty_list_turns_every_entry_off(self, clock):
        api, server = self._api([_entry(days="mon,wed", time_="0700"), _entry(days="fri", time_="0900")])
        assert api.set_climate_schedule(VIN, [])
        settings = _schedule_bodies(server)[0]["acTimerSettings"]
        assert [entry["acTimerCommand"] for entry in settings] == ["off"] * 7
        assert settings[0] == {"acDayOfWeek": "mon,wed", "acTimerCommand": "off",
                               "acTimerOption": {"acStartTime1": "0700"}}

    def test_empty_list_sends_nothing_when_every_entry_is_off(self, clock):
        api, server = self._api([_entry(command="OFF")])
        assert api.set_climate_schedule(VIN, []) == ""
        assert _schedule_bodies(server) == []

    def test_nothing_changed_sends_nothing(self, clock):
        api, server = self._api([_entry()])
        assert api.set_climate_schedule(VIN, [{"enabled": True, "days": "mon", "start_time": "0700"}]) == ""
        assert _schedule_bodies(server) == []

    def test_active_entry_needs_days(self, clock):
        api, server = self._api([])
        with pytest.raises(ValueError, match="day"):
            api.set_climate_schedule(VIN, [{"enabled": True, "days": [], "start_time": "07:00"}])
        assert _schedule_bodies(server) == []

    @pytest.mark.parametrize("other, mine, conflict", [
        (("mon", "0700"), ("mon", "07:39"), True),
        (("mon", "0700"), ("mon", "07:40"), False),
        (("sun", "2350"), ("mon", "00:10"), True),
        (("sat", "2350"), ("sun", "00:10"), False),
        (("mon,thu", "0700"), ("thu", "06:30"), True),
    ])
    def test_forty_minute_gap(self, clock, other, mine, conflict):
        api, server = self._api([_entry(days=other[0], time_=other[1])])
        rule = {"enabled": True, "days": [mine[0]], "start_time": mine[1]}
        if conflict:
            with pytest.raises(ValueError, match="40"):
                api.set_climate_schedule(VIN, [{}, rule])
            assert _schedule_bodies(server) == []
        else:
            api.set_climate_schedule(VIN, [{}, rule])
            assert len(_schedule_bodies(server)) == 1

    def test_gap_ignores_inactive_entries(self, clock):
        api, server = self._api([_entry(command="OFF", days="mon", time_="0700")])
        api.set_climate_schedule(VIN, [{}, {"enabled": True, "days": ["mon"], "start_time": "07:10"}])
        assert len(_schedule_bodies(server)) == 1

    def test_gap_checks_only_changed_entries(self, clock):
        api, server = self._api([_entry(days="mon", time_="0700"), _entry(days="mon", time_="0710")])
        api.set_climate_schedule(VIN, [{}, {}, {"enabled": True, "days": ["fri"], "start_time": "12:00"}])
        assert len(_schedule_bodies(server)) == 1

    @pytest.mark.parametrize("rule", [
        {"days": ["monday"]}, {"start_time": "24:00"}, {"start_time": "7"},
    ])
    def test_rejects_invalid_rules(self, clock, rule):
        api, server = self._api([])
        with pytest.raises(ValueError):
            api.set_climate_schedule(VIN, [dict({"enabled": True, "days": ["mon"], "start_time": "07:00"}, **rule)])

    def test_rejects_more_rules_than_entries(self, clock):
        api, server = self._api([])
        with pytest.raises(ValueError):
            api.set_climate_schedule(VIN, [{}] * 8)

    def test_requires_schedule_capability(self, clock):
        api, server = make_api(schedule=False)
        with pytest.raises(ValueError, match="climate_schedule"):
            api.set_climate_schedule(VIN, [])


# -- Lo / Hi temperature labels -----------------------------------------------

class TestClimateTemperatureLimit:
    """The app labels the minimum as "Lo" and the maximum as "Hi"."""

    @pytest.mark.parametrize("value, expected", [
        (16.0, "low"), (15.0, "low"),
        (30.0, "high"), (31.0, "high"),
        (16.5, None), (21.5, None), (29.5, None),
    ])
    def test_limits(self, value, expected):
        config = UIConfiguration(climate_temp_min=16.0, climate_temp_max=30.0, climate_temp_step=0.5)
        assert config.climate_temperature_limit(value) == expected

    @pytest.mark.parametrize("low, high, value, expected", [
        (None, 30.0, 10.0, None),   # no minimum: never "low"
        (0.0, 30.0, 0.0, None),     # a minimum of 0 counts as missing, as in the app
        (16.0, None, 40.0, None),   # no maximum: never "high"
        (16.0, 0.0, 20.0, None),
    ])
    def test_missing_limits_are_not_checked(self, low, high, value, expected):
        config = UIConfiguration(climate_temp_min=low, climate_temp_max=high)
        assert config.climate_temperature_limit(value) == expected

    def test_minimum_wins_when_limits_overlap(self):
        config = UIConfiguration(climate_temp_min=20.0, climate_temp_max=18.0)
        assert config.climate_temperature_limit(19.0) == "low"


class TestClimateTemperatureValues:
    def test_normal_step(self):
        config = UIConfiguration(climate_temp_min=16.0, climate_temp_max=30.0, climate_temp_step=0.5)
        values = config.climate_temperature_values()
        assert values[0] == 16.0 and values[-1] == 30.0 and len(values) == 29

    @pytest.mark.parametrize("step", [1e-20, 1e-7, 0.001])
    def test_step_too_small_gives_only_the_minimum(self, step):
        config = UIConfiguration(climate_temp_min=16.0, climate_temp_max=30.0, climate_temp_step=step)
        assert config.climate_temperature_values() == [16.0]


class TestNoStatusUrl:
    """An accepted request without a status URL isn't "nothing to send"."""

    def test_settings(self, clock):
        api, server = make_api(dashboard())
        server.no_status_uri = True
        with pytest.raises(HondaAPIError):
            api.set_climate_settings(VIN, defrost=False)
        assert len(_settings(server)) == 1

    def test_schedule(self, clock):
        api, server = make_api(dashboard())
        server.no_status_uri = True
        with pytest.raises(HondaAPIError):
            api.set_climate_schedule(VIN, [{"enabled": True, "days": ["mon"], "start_time": "07:00"}])
        assert server.sent("/tsp/remote-climate-schedule") == 1
