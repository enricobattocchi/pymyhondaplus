"""Tests for HondaAPI HTTP layer — auth headers, token refresh, error handling."""

import time
from unittest.mock import MagicMock

import pytest
import requests

from pymyhondaplus.api import AuthTokens, HondaAPI, HondaAPIError, HondaAuthError, _response_error


def _make_api(**token_overrides):
    """Create a HondaAPI instance with fake tokens and no storage."""
    api = HondaAPI()
    defaults = dict(
        access_token="tok123",
        refresh_token="ref456",
        expires_at=time.time() + 3600,
        personal_id="pid789",
        user_id="uid",
    )
    defaults.update(token_overrides)
    api.tokens = AuthTokens(**defaults)
    return api


def _mock_response(status_code=200, json_data=None, text=""):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.json.return_value = json_data or {}
    resp.text = text or ""
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(response=resp)
    return resp


class TestRequestAuth:
    """_request() sets correct auth headers and handles 401 retry."""

    def test_sets_bearer_and_personal_id(self):
        api = _make_api()
        resp = _mock_response(200, {"ok": True})
        api.session.request = MagicMock(return_value=resp)

        api._request("GET", "/test")

        _, kwargs = api.session.request.call_args
        assert kwargs["headers"]["authorization"] == "Bearer tok123"
        assert kwargs["headers"]["x-app-personal-id"] == "pid789"

    def test_sets_bearer_without_personal_id(self):
        api = _make_api(personal_id="")
        resp = _mock_response(200)
        api.session.request = MagicMock(return_value=resp)

        api._request("GET", "/test")

        _, kwargs = api.session.request.call_args
        assert kwargs["headers"]["authorization"] == "Bearer tok123"
        assert "x-app-personal-id" not in kwargs["headers"]

    def test_retries_on_401_with_token_refresh(self):
        api = _make_api()
        resp_401 = _mock_response(401)
        resp_ok = _mock_response(200, {"data": "fresh"})
        api.session.request = MagicMock(side_effect=[resp_401, resp_ok])

        # Mock _refresh_auth_locked to update the token
        def fake_refresh():
            api.tokens.access_token = "newtok"
            return api.tokens
        api._refresh_auth_locked = fake_refresh

        result = api._request("GET", "/test")

        assert result == resp_ok
        assert api.session.request.call_count == 2
        # Second call should use refreshed token
        _, kwargs2 = api.session.request.call_args_list[1]
        assert kwargs2["headers"]["authorization"] == "Bearer newtok"

    def test_raises_without_tokens(self):
        api = _make_api(access_token="")
        with pytest.raises(HondaAPIError, match="No tokens configured"):
            api._request("GET", "/test")


class TestPutMethods:
    """PUT methods send correct payloads and return command IDs."""

    def _setup_put(self, api):
        """Set up session mock for PUT methods."""
        resp = _mock_response(202, {
            "statusQueryGetUri": "https://example.com/status?id=cmd-abc-123"
        })
        api.session.put = MagicMock(return_value=resp)
        # Also mock session.request for methods that go through _request
        api.session.request = MagicMock(return_value=resp)
        return resp

    def test_set_charge_limit_payload(self):
        api = _make_api()
        self._setup_put(api)

        result = api.set_charge_limit("VIN123", home=85, away=95)

        assert result == "cmd-abc-123"
        # Verify the PUT was called (either directly or via _request)
        put_call = api.session.put if api.session.put.called else None
        req_call = api.session.request if api.session.request.called else None
        called = put_call or req_call
        assert called is not None

    def test_set_charge_limit_invalid(self):
        api = _make_api()
        with pytest.raises(ValueError, match="Charge limits must be one of"):
            api.set_charge_limit("VIN123", home=77, away=90)

    def test_set_charge_schedule_payload(self):
        api = _make_api()
        self._setup_put(api)

        rules = [{"days": "mon,tue", "location": "all",
                  "start_time": "07:00", "end_time": "08:00"}]
        result = api.set_charge_schedule("VIN123", rules)

        assert result == "cmd-abc-123"

    def test_set_climate_schedule_payload(self):
        api = _make_api()
        self._setup_put(api)
        api._fetch_dashboard_cached = MagicMock(return_value={})

        rules = [{"days": "mon,fri", "start_time": "07:00"}]
        result = api.set_climate_schedule("VIN123", rules)

        assert result == "cmd-abc-123"
        body = api.session.request.call_args.kwargs["json"]
        assert body["acTimerSettings"][0] == {
            "acDayOfWeek": "mon,fri", "acTimerCommand": "timer",
            "acTimerOption": {"acStartTime1": "0700"},
        }

    def test_put_methods_use_request_for_401_retry(self):
        """PUT methods go through _request() and get automatic 401 retry."""
        api = _make_api()
        resp_401 = _mock_response(401)
        resp_ok = _mock_response(202, {
            "statusQueryGetUri": "https://example.com/status?id=retried-ok"
        })
        api.session.request = MagicMock(side_effect=[resp_401, resp_ok])

        def fake_refresh():
            api.tokens.access_token = "refreshed"
            return api.tokens
        api._refresh_auth_locked = fake_refresh

        result = api.set_charge_limit("VIN123", home=80, away=90)

        assert result == "retried-ok"
        assert api.session.request.call_count == 2


class TestErrorTypes:
    """All API methods raise HondaAPIError on HTTP errors."""

    def test_get_user_info_raises_honda_error_on_failure(self):
        api = _make_api()
        resp = _mock_response(500, text="Internal Server Error")
        api.session.request = MagicMock(return_value=resp)

        with pytest.raises(HondaAPIError):
            api.get_user_info()

    def test_get_trips_raises_honda_error_on_failure(self):
        api = _make_api()
        resp = _mock_response(403, text="Forbidden")
        api.session.request = MagicMock(return_value=resp)

        with pytest.raises(HondaAPIError):
            api.get_trips("VIN123", month_start="2026-03-01T00:00:00.000Z")

    def test_remote_command_raises_honda_error(self):
        api = _make_api()
        resp = _mock_response(500, text="Server Error")
        api.session.request = MagicMock(return_value=resp)

        with pytest.raises(HondaAPIError):
            api.remote_lock("VIN123")

    def test_set_charge_limit_raises_honda_error_on_failure(self):
        api = _make_api()
        resp = _mock_response(400, text="Bad Request")
        api.session.put = MagicMock(return_value=resp)
        api.session.request = MagicMock(return_value=resp)

        with pytest.raises(HondaAPIError):
            api.set_charge_limit("VIN123", home=80, away=90)


class TestRefreshErrorClassification:
    """Token refresh distinguishes auth errors (4xx) from server errors (5xx)."""

    def test_refresh_4xx_raises_auth_error(self):
        api = _make_api(expires_at=0)
        resp = _mock_response(401, text="Invalid refresh token")
        api.session.post = MagicMock(return_value=resp)

        with pytest.raises(HondaAuthError):
            api._refresh_auth_locked()

    def test_refresh_5xx_raises_api_error_not_auth_error(self):
        api = _make_api(expires_at=0)
        resp = _mock_response(502, text="Bad Gateway")
        api.session.post = MagicMock(return_value=resp)

        with pytest.raises(HondaAPIError, match="502"):
            api._refresh_auth_locked()
        # Must NOT be HondaAuthError
        try:
            api._refresh_auth_locked()
        except HondaAuthError:
            pytest.fail("5xx during refresh should not raise HondaAuthError")
        except HondaAPIError:
            pass  # expected

    def test_refresh_503_raises_api_error(self):
        api = _make_api(expires_at=0)
        resp = _mock_response(503, text="Service Unavailable")
        api.session.post = MagicMock(return_value=resp)

        with pytest.raises(HondaAPIError) as exc_info:
            api._refresh_auth_locked()
        assert not isinstance(exc_info.value, HondaAuthError)


class TestResponseErrorDetails:
    @pytest.mark.parametrize(("body", "expected"), [
        ('{"errorCode":10001,"errorMessage":"Vehicle not found"}', "10001: Vehicle not found"),
        ('{"error":"device-authenticator-not-registered","message":"Register device"}',
         "device-authenticator-not-registered: Register device"),
        ('{"data":"locked-account","errorMessage":"Too many attempts"}',
         "locked-account: Too many attempts"),
        ('{"errorCode":0,"data":"invalid-credentials"}', "invalid-credentials"),
        ('"Reset is currently blocked"', "Reset is currently blocked"),
        ("plain error", "plain error"),
        ("", "the request failed."),
        ("<html>bad gateway</html>", "the request failed."),
        ('{"message":"<html>bad gateway</html>"}', "the request failed."),
        ("[]", "the request failed."),
    ])
    def test_safe_details(self, body, expected):
        resp = requests.Response()
        resp.status_code = 400
        resp._content = body.encode()

        error = _response_error(resp)

        assert str(error) == f"HTTP 400: {expected}"
        assert error.body == body

    def test_long_text_is_bounded(self):
        resp = requests.Response()
        resp.status_code = 400
        resp._content = b"x" * 1000

        error = _response_error(resp)

        assert len(str(error)) < 220
        assert error.body == "x" * 1000

    @pytest.mark.parametrize(("status", "error_type"), [
        (401, HondaAuthError), (502, HondaAPIError),
    ])
    def test_refresh_retains_html_without_displaying_it(self, status, error_type):
        api = _make_api(expires_at=0)
        resp = requests.Response()
        resp.status_code = status
        resp._content = b"<html>gateway error</html>"
        api.session.post = MagicMock(return_value=resp)

        with pytest.raises(error_type) as exc:
            api._refresh_auth_locked()
        assert type(exc.value) is error_type
        assert exc.value.body == resp.text
        assert "<html>" not in str(exc.value)

    def test_401_after_refresh_retains_body(self):
        api = _make_api()
        resp = requests.Response()
        resp.status_code = 401
        resp._content = b"<html>unauthorized</html>"
        api.session.request = MagicMock(return_value=resp)
        api._refresh_auth_locked = MagicMock()

        with pytest.raises(HondaAuthError) as exc:
            api._request("GET", "/test")
        assert str(exc.value) == "HTTP 401: Authentication failed after token refresh."
        assert exc.value.body == resp.text

    def test_api_endpoint_retains_html_without_displaying_it(self):
        api = _make_api()
        resp = requests.Response()
        resp.status_code = 503
        resp._content = b"<html>gateway error</html>"
        api.session.request = MagicMock(return_value=resp)

        with pytest.raises(HondaAPIError) as exc:
            api.get_user_info()
        assert exc.value.body == resp.text
        assert "<html>" not in str(exc.value)


class TestTimeoutAdapter:
    """TimeoutAdapter applies default timeout to all requests."""

    def test_applies_default_timeout(self):
        from unittest.mock import patch

        from requests import PreparedRequest

        from pymyhondaplus.http import DEFAULT_REQUEST_TIMEOUT, TimeoutAdapter

        adapter = TimeoutAdapter()
        with patch("requests.adapters.HTTPAdapter.send") as mock_send:
            request = PreparedRequest()
            request.prepare(method="GET", url="https://example.com")
            adapter.send(request)
            _, call_kwargs = mock_send.call_args
            assert call_kwargs["timeout"] == DEFAULT_REQUEST_TIMEOUT

    def test_respects_explicit_timeout(self):
        from unittest.mock import patch

        from requests import PreparedRequest

        from pymyhondaplus.http import TimeoutAdapter

        adapter = TimeoutAdapter()
        with patch("requests.adapters.HTTPAdapter.send") as mock_send:
            request = PreparedRequest()
            request.prepare(method="GET", url="https://example.com")
            adapter.send(request, timeout=10)
            _, call_kwargs = mock_send.call_args
            assert call_kwargs["timeout"] == 10

    def test_honda_api_uses_configured_timeout(self):
        api = HondaAPI(request_timeout=3.5)
        adapter = api.session.get_adapter("https://example.com")

        assert api.request_timeout == 3.5
        assert adapter._timeout == 3.5


class TestRetryPolicy:
    """HondaAPI retries only configured HTTP status responses."""

    def test_retries_status_responses_but_not_transport_errors(self):
        api = HondaAPI()
        adapter = api.session.get_adapter("https://example.com")
        retry = adapter.max_retries

        assert retry.total is None
        assert retry.status == 3
        assert retry.connect == 0
        assert retry.read == 0
        assert retry.other == 0
        assert retry.status_forcelist == (500, 502, 503, 504)
