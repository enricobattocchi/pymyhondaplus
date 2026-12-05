"""Tests for capability checks on API methods."""

import time
from unittest.mock import MagicMock

import pytest

from pymyhondaplus.api import (
    AuthTokens,
    HondaAPI,
    HondaAPIError,
    HondaAuthError,
    UIConfiguration,
    Vehicle,
    VehicleCapabilities,
)


def _make_api_with_vehicle(**cap_overrides):
    """Create a HondaAPI with a vehicle that has specific capabilities."""
    api = HondaAPI()
    api.tokens = AuthTokens(
        access_token="tok",
        refresh_token="ref",
        expires_at=time.time() + 3600,
    )
    caps = VehicleCapabilities(**cap_overrides)
    vehicle = Vehicle(vin="VIN123", name="Test", capabilities=caps)
    api.tokens.vehicles = [vehicle]
    return api


def _make_api_without_vehicles():
    """Create a HondaAPI with no vehicle data loaded."""
    api = HondaAPI()
    api.tokens = AuthTokens(
        access_token="tok",
        refresh_token="ref",
        expires_at=time.time() + 3600,
    )
    return api


class TestCapabilityCheckBlocks:
    """Methods should raise ValueError when capability is disabled."""

    def test_remote_lock_blocked(self):
        api = _make_api_with_vehicle(remote_lock=False)
        with pytest.raises(ValueError, match="remote_lock"):
            api.remote_lock("VIN123")

    def test_remote_unlock_blocked(self):
        api = _make_api_with_vehicle(remote_lock=False)
        with pytest.raises(ValueError, match="remote_lock"):
            api.remote_unlock("VIN123")

    def test_remote_horn_blocked(self):
        api = _make_api_with_vehicle(remote_horn=False)
        with pytest.raises(ValueError, match="remote_horn"):
            api.remote_horn_lights("VIN123")

    def test_remote_climate_start_blocked(self):
        api = _make_api_with_vehicle(remote_climate=False)
        with pytest.raises(ValueError, match="remote_climate"):
            api.remote_climate_start("VIN123")

    def test_remote_climate_stop_blocked(self):
        api = _make_api_with_vehicle(remote_climate=False)
        with pytest.raises(ValueError, match="remote_climate"):
            api.remote_climate_stop("VIN123")

    def test_climate_settings_blocked(self):
        api = _make_api_with_vehicle(remote_climate=False, climate_schedule=False)
        with pytest.raises(ValueError, match="remote_climate or climate_schedule"):
            api.set_climate_settings("VIN123")

    def test_remote_charge_start_blocked(self):
        api = _make_api_with_vehicle(remote_charge=False)
        with pytest.raises(ValueError, match="remote_charge"):
            api.remote_charge_start("VIN123")

    def test_remote_charge_stop_blocked(self):
        api = _make_api_with_vehicle(remote_charge=False)
        with pytest.raises(ValueError, match="remote_charge"):
            api.remote_charge_stop("VIN123")

    def test_charge_limit_blocked(self):
        api = _make_api_with_vehicle(max_charge=False)
        with pytest.raises(ValueError, match="max_charge"):
            api.set_charge_limit("VIN123")

    def test_charge_schedule_blocked(self):
        api = _make_api_with_vehicle(charge_schedule=False)
        with pytest.raises(ValueError, match="charge_schedule"):
            api.set_charge_schedule("VIN123", [])

    def test_climate_schedule_blocked(self):
        api = _make_api_with_vehicle(climate_schedule=False)
        with pytest.raises(ValueError, match="climate_schedule"):
            api.set_climate_schedule("VIN123", [])

    def test_geofence_get_blocked(self):
        api = _make_api_with_vehicle(geo_fence=False)
        with pytest.raises(ValueError, match="geo_fence"):
            api.get_geofence("VIN123")

    def test_geofence_set_blocked(self):
        api = _make_api_with_vehicle(geo_fence=False)
        with pytest.raises(ValueError, match="geo_fence"):
            api.set_geofence("VIN123", 41.89, 12.49)

    def test_geofence_clear_blocked(self):
        api = _make_api_with_vehicle(geo_fence=False)
        with pytest.raises(ValueError, match="geo_fence"):
            api.clear_geofence("VIN123")


class TestCapabilityCheckPasses:
    """Methods should not raise when capability is enabled (will fail on HTTP instead)."""

    def test_lock_passes_with_capability(self):
        api = _make_api_with_vehicle(remote_lock=True)
        api.session.post = lambda *a, **k: None  # will fail later, that's fine
        with pytest.raises(Exception, match="(?!remote_lock)"):
            api.remote_lock("VIN123")

    def test_geofence_passes_with_capability(self):
        api = _make_api_with_vehicle(geo_fence=True)
        with pytest.raises(Exception, match="(?!geo_fence)"):
            api.get_geofence("VIN123")


class TestCapabilityCheckWithoutVehicles:
    """Methods should pass through when no vehicle data is loaded."""

    def test_lock_without_vehicles(self):
        api = _make_api_without_vehicles()
        # No vehicles loaded — check should pass, fail on HTTP
        with pytest.raises(Exception, match="(?!remote_lock)"):
            api.remote_lock("VIN123")

    def test_unknown_vin(self):
        api = _make_api_with_vehicle(remote_lock=False)
        # VIN doesn't match — check should pass
        with pytest.raises(Exception, match="(?!remote_lock)"):
            api.remote_lock("UNKNOWN_VIN")


def _make_climate_api(ui_config=None, dashboard=None, **cap_overrides):
    """Create a HondaAPI whose only vehicle supports remote climate."""
    api = _make_api_with_vehicle(remote_climate=True, **cap_overrides)
    if ui_config is not None:
        api.tokens.vehicles[0].ui_config = ui_config
    api._remote_command = MagicMock(return_value="cmd-1")
    api.get_vehicles = MagicMock(return_value=list(api.tokens.vehicles))
    api._fetch_dashboard_cached = MagicMock(return_value=dashboard or {"evStatus": {}})
    return api


RANGE_16_TO_30 = UIConfiguration(climate_temp_min=16.0, climate_temp_max=30.0, climate_temp_step=0.5)


class TestRemoteClimateStartTemperature:
    @pytest.mark.parametrize("temperature", [16, 16.0, 16.5, 21.5, 30, 30.0])
    def test_accepts_values_in_vehicle_range(self, temperature):
        api = _make_climate_api(RANGE_16_TO_30, specific_temperature=True)
        api.remote_climate_start("VIN123", temperature=temperature)
        assert api._remote_command.call_args.kwargs["temperature"] == temperature

    @pytest.mark.parametrize("temperature", [0, 15.5, 30.5, 21.3])
    def test_rejects_values_outside_vehicle_range(self, temperature):
        api = _make_climate_api(RANGE_16_TO_30, specific_temperature=True)
        with pytest.raises(ValueError, match="temperature must be"):
            api.remote_climate_start("VIN123", temperature=temperature)
        api._remote_command.assert_not_called()

    @pytest.mark.parametrize("temperature", [True, "21.5", float("nan"), float("inf")])
    def test_rejects_non_numeric_values(self, temperature):
        api = _make_climate_api(RANGE_16_TO_30, specific_temperature=True)
        with pytest.raises(ValueError, match="must be a number"):
            api.remote_climate_start("VIN123", temperature=temperature)
        api._remote_command.assert_not_called()

    def test_vehicle_without_range_offers_only_zero(self):
        api = _make_climate_api(specific_temperature=True)
        api.remote_climate_start("VIN123", temperature=0)
        assert api._remote_command.call_args.kwargs["temperature"] == 0
        with pytest.raises(ValueError, match="temperature must be"):
            api.remote_climate_start("VIN123", temperature=21.3)

    def test_unknown_vehicle_offers_only_zero(self):
        api = _make_api_without_vehicles()
        api._remote_command = MagicMock(return_value="cmd-1")
        api._fetch_dashboard_cached = MagicMock(return_value={})
        with pytest.raises(ValueError, match="temperature must be"):
            api.remote_climate_start("VIN123", temperature=21.5)
        api._remote_command.assert_not_called()

    def test_rejects_non_bool_defrost(self):
        api = _make_climate_api()
        with pytest.raises(ValueError, match="defrost"):
            api.remote_climate_start("VIN123", defrost="on")


class TestStoredVehicleWithoutClimateRange:
    def _fresh_vehicle(self):
        return Vehicle(vin="VIN123", name="Test",
                       capabilities=VehicleCapabilities(remote_climate=True, specific_temperature=True),
                       ui_config=RANGE_16_TO_30)

    def _make_api(self):
        api = _make_climate_api(specific_temperature=True)
        api._storage = MagicMock()
        return api

    def test_rereads_saves_and_validates(self):
        api = self._make_api()
        api.get_vehicles.return_value = [self._fresh_vehicle()]
        with pytest.raises(ValueError, match="up to 30.0"):
            api.remote_climate_start("VIN123", temperature=40)
        api._remote_command.assert_not_called()
        assert api.tokens.vehicles[0].ui_config.climate_temp_min == 16.0
        api._storage.save_tokens.assert_called_once()

    def test_refresh_marks_all_returned_vehicles_as_refreshed(self):
        api = self._make_api()
        api.get_vehicles.return_value = [
            Vehicle(vin="VIN123", name="Test",
                    capabilities=VehicleCapabilities(remote_climate=True, specific_temperature=True)),
            Vehicle(vin="VIN456", name="Other"),
        ]
        api.remote_climate_start("VIN123", temperature=0)
        assert api._climate_config_refreshed == {"VIN123", "VIN456"}

    def test_rereads_once_when_vehicle_reports_no_range(self):
        api = self._make_api()
        api.get_vehicles.return_value = [
            Vehicle(vin="VIN123", name="Test",
                    capabilities=VehicleCapabilities(remote_climate=True, specific_temperature=True)),
        ]
        api.remote_climate_start("VIN123", temperature=0)
        api.remote_climate_start("VIN123", temperature=0)
        api.get_vehicles.assert_called_once()
        assert api._remote_command.call_count == 2

    def test_keeps_range_when_already_stored(self):
        api = _make_climate_api(RANGE_16_TO_30, specific_temperature=True)
        api.remote_climate_start("VIN123", temperature=21.5)
        api.get_vehicles.assert_not_called()

    def test_failed_reread_stops_before_starting(self):
        api = self._make_api()
        api.get_vehicles.side_effect = HondaAPIError(500, "boom")
        with pytest.raises(HondaAPIError, match="boom"):
            api.remote_climate_start("VIN123", temperature=21.5)
        api._remote_command.assert_not_called()
        api._storage.save_tokens.assert_not_called()

    def test_retries_reread_after_failure(self):
        api = self._make_api()
        api.get_vehicles.side_effect = [HondaAPIError(500, "boom"), [self._fresh_vehicle()]]
        with pytest.raises(HondaAPIError, match="boom"):
            api.remote_climate_start("VIN123", temperature=21.5)
        with pytest.raises(ValueError, match="up to 30.0"):
            api.remote_climate_start("VIN123", temperature=40)
        assert api.get_vehicles.call_count == 2
        api._remote_command.assert_not_called()

    def test_auth_error_propagates(self):
        api = self._make_api()
        api.get_vehicles.side_effect = HondaAuthError(401, "expired")
        with pytest.raises(HondaAuthError):
            api.remote_climate_start("VIN123", temperature=21.5)
        api._remote_command.assert_not_called()

    def test_reread_without_this_vehicle_stops_before_starting(self):
        api = self._make_api()
        original = list(api.tokens.vehicles)
        api.get_vehicles.return_value = [Vehicle(vin="OTHER", name="Other")]
        with pytest.raises(ValueError, match="Could not refresh climate configuration"):
            api.remote_climate_start("VIN123", temperature=21.5)
        assert api.tokens.vehicles == original
        api._remote_command.assert_not_called()

    @pytest.mark.parametrize("temperature", [True, "21.5", float("nan"), float("inf")])
    def test_invalid_value_stops_before_reread(self, temperature):
        api = self._make_api()
        api.get_vehicles.side_effect = HondaAuthError(401, "expired")
        with pytest.raises(ValueError, match="must be a number"):
            api.remote_climate_start("VIN123", temperature=temperature)
        api.get_vehicles.assert_not_called()
        api._remote_command.assert_not_called()

    def test_no_reread_when_the_dashboard_reports_a_temperature(self):
        api = self._make_api()
        api._fetch_dashboard_cached.return_value = {"evStatus": {"acTempCelsiusVal": 21.5}}
        api.remote_climate_start("VIN123")
        api.get_vehicles.assert_not_called()


class TestValidateClimateTemperature:
    @pytest.mark.parametrize("temperature", [16.0, 21.5, 30, 30.0])
    def test_accepts_values_inside_the_range(self, temperature):
        RANGE_16_TO_30.validate_climate_temperature(temperature)

    @pytest.mark.parametrize(
        "temperature, message",
        [
            (15.5, "16.0 plus a multiple of 0.5, up to 30.0"),
            (30.5, "16.0 plus a multiple of 0.5, up to 30.0"),
            (21.25, "16.0 plus a multiple of 0.5, up to 30.0"),
            (0, "16.0 plus a multiple of 0.5, up to 30.0"),
            (True, "must be a number"),
            ("21.5", "must be a number"),
            (float("nan"), "must be a number"),
            (float("inf"), "must be a number"),
        ],
    )
    def test_rejects_invalid_values(self, temperature, message):
        with pytest.raises(ValueError, match=message):
            RANGE_16_TO_30.validate_climate_temperature(temperature)

    def test_values_follow_the_app_picker(self):
        assert RANGE_16_TO_30.climate_temperature_values()[:3] == [16.0, 16.5, 17.0]
        assert RANGE_16_TO_30.climate_temperature_values()[-1] == 30.0
        assert UIConfiguration().climate_temperature_values() == [0.0]
        assert UIConfiguration(climate_temp_min=18.0, climate_temp_max=20.0).climate_temperature_values() == [18.0]
        assert UIConfiguration(climate_temp_min=20.0, climate_temp_max=18.0,
                               climate_temp_step=0.5).climate_temperature_values() == []

    def test_steps_that_drift_still_match(self):
        config = UIConfiguration(climate_temp_min=15.0, climate_temp_max=16.0, climate_temp_step=0.1)
        config.validate_climate_temperature(15.3)
