"""Unit tests for the EZHI cloud client.

No network, no Home Assistant: cloud.py is loaded by path and driven with a
scripted fake aiohttp session.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

_MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "apsystems_ezhi_local"
    / "cloud.py"
)
_spec = importlib.util.spec_from_file_location("ezhi_cloud", _MODULE_PATH)
cloud = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cloud)


class FakeResponse:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._body = body
        self.json_calls = 0

    async def json(self, content_type=None):
        self.json_calls += 1
        return self._body


class UnparsableResponse(FakeResponse):
    """A response whose body isn't JSON -- e.g. an HTML error page from a
    gateway/WAF in front of the API, which routinely happens on 401/403/502."""

    def __init__(self, status: int):
        super().__init__(status, body={})

    async def json(self, content_type=None):
        self.json_calls += 1
        raise ValueError("not JSON")


class FakeSession:
    """Scripted stand-in for aiohttp.ClientSession.

    `script` maps a URL substring to a list of FakeResponse. Each match pops the
    next response; the last one repeats forever.
    """

    def __init__(self, script: dict[str, list[FakeResponse]]):
        self.script = script
        self.calls: list[dict] = []

    async def request(self, method, url, params=None, data=None, headers=None):
        # Yield to the event loop so concurrent callers actually interleave --
        # without this a "concurrent" test runs strictly sequentially and would
        # pass even with the double-checked locking removed.
        await asyncio.sleep(0)
        self.calls.append(
            {"method": method, "url": url, "params": params, "data": data,
             "headers": headers}
        )
        for key, queue in self.script.items():
            if key in url:
                item = queue.pop(0) if len(queue) > 1 else queue[0]
                # A scripted Exception simulates a transport failure (e.g. a
                # dropped connection) instead of an HTTP response.
                if isinstance(item, Exception):
                    raise item
                return item
        raise AssertionError(f"unscripted call: {method} {url}")

    def calls_to(self, needle: str) -> list[dict]:
        return [c for c in self.calls if needle in c["url"]]


def ok(data: dict) -> FakeResponse:
    return FakeResponse(200, {"code": 0, "data": data})


def make_api(session, **kwargs):
    defaults = dict(
        device_id="D00000000000",
        access_token="BOOTSTRAP",
        refresh_token="RT-UUID",
    )
    defaults.update(kwargs)
    return cloud.EzhiCloudApi(session=session, **defaults)


CONFIG = {
    "systemMode": "2", "EPS": "1", "ECO": "0", "userSetPower": "200",
    "socMin": "10", "socMax": "100", "onOff": "0", "powerLimit": "1200",
}


def test_bootstrap_refresh_precedes_first_call():
    """The very first API call must fetch a token, using the bootstrap bearer."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG)],
    })
    api = make_api(session)

    result = asyncio.run(api.async_get_config())

    assert result == CONFIG
    refreshes = session.calls_to("refreshToken")
    assert len(refreshes) == 1
    # The refresh authenticates with the (possibly expired) bootstrap token...
    assert refreshes[0]["headers"]["Authorization"] == "Bearer BOOTSTRAP"
    assert refreshes[0]["data"]["refresh_token"] == "RT-UUID"
    # ...and the actual call uses the fresh one.
    gets = session.calls_to("systemMode")
    assert len(gets) == 1
    assert gets[0]["headers"]["Authorization"] == "Bearer JWT-1"


def test_401_triggers_exactly_one_refresh_and_retry():
    """A rejected token is refreshed once and the call retried once."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"}), ok({"access_token": "JWT-2"})],
        "systemMode": [FakeResponse(401, {}), ok(CONFIG)],
    })
    api = make_api(session)

    result = asyncio.run(api.async_get_config())

    assert result == CONFIG
    assert len(session.calls_to("refreshToken")) == 2   # bootstrap + after the 401
    gets = session.calls_to("systemMode")
    assert len(gets) == 2                                # original + one retry
    assert gets[1]["headers"]["Authorization"] == "Bearer JWT-2"


def test_second_401_is_not_retried_again():
    """One retry, not a loop. A 401 that survives the retry means the stored
    credentials are dead, not transient -- that must surface as an auth error
    so the caller can offer reauth instead of retrying forever."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [FakeResponse(401, {})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudAuthError):
        asyncio.run(api.async_get_config())

    assert len(session.calls_to("systemMode")) == 2
    assert len(session.calls_to("refreshToken")) == 2


def test_dead_refresh_token_raises_auth_error():
    """Codes 3000-3004 mean the refresh_token itself is gone."""
    session = FakeSession({
        "refreshToken": [FakeResponse(200, {"code": 3001, "message": "token expired"})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudAuthError):
        asyncio.run(api.async_get_config())

    # A dead refresh_token must short-circuit before ever touching the
    # actual endpoint.
    assert session.calls_to("systemMode") == []


def test_dead_refresh_token_with_unparsable_body_raises_auth_error():
    """Gateways/WAFs routinely return an HTML error page, not JSON, for a 401
    or 403. The status check must still run even when the body can't be
    parsed -- otherwise the ValueError gets swallowed by the broad transport
    catch and the caller never learns the credentials are dead."""
    session = FakeSession({
        "refreshToken": [UnparsableResponse(401)],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudAuthError):
        asyncio.run(api.async_get_config())


def test_refresh_token_401_raises_auth_error():
    """401 on the token endpoint means the credentials themselves are
    rejected."""
    session = FakeSession({
        "refreshToken": [FakeResponse(401, {})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudAuthError):
        asyncio.run(api.async_get_config())


def test_refresh_token_403_raises_auth_error():
    """403, like 401, means the credentials are rejected."""
    session = FakeSession({
        "refreshToken": [FakeResponse(403, {})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudAuthError):
        asyncio.run(api.async_get_config())


def test_refresh_token_502_is_retryable_not_auth_error():
    """A transient 5xx from the cloud is not a dead credential. Escalating
    this to EzhiCloudAuthError would (via the coordinator) stop HA polling
    and send the user on a pointless token re-capture that cannot fix a
    server-side outage -- and it would never recover on its own."""
    session = FakeSession({
        "refreshToken": [FakeResponse(502, {})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError) as exc_info:
        asyncio.run(api.async_get_config())

    assert not isinstance(exc_info.value, cloud.EzhiCloudAuthError)


def test_refresh_token_429_is_retryable_not_auth_error():
    """429 (rate limited) is the cloud being unwell, not the credentials
    being dead -- same reasoning as the 502 case."""
    session = FakeSession({
        "refreshToken": [FakeResponse(429, {})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError) as exc_info:
        asyncio.run(api.async_get_config())

    assert not isinstance(exc_info.value, cloud.EzhiCloudAuthError)


def test_cached_token_is_reused():
    """A second call inside the TTL must not refresh again."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG)],
    })
    api = make_api(session)

    async def two_calls():
        # One event loop for both: the api holds an asyncio.Lock, which must not
        # be carried across loops.
        await api.async_get_config()
        await api.async_get_config()

    asyncio.run(two_calls())

    assert len(session.calls_to("refreshToken")) == 1
    assert len(session.calls_to("systemMode")) == 2


def test_non_200_response_still_reads_body_to_release_connection():
    """response.json() must be awaited even on failure. In real aiohttp that
    is what releases the connection back to the pool; it also means the
    server's error message is available instead of silently discarded."""
    response = FakeResponse(400, {"message": "bad request"})
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [response],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError):
        asyncio.run(api.async_get_config())

    assert response.json_calls == 1


def test_non_200_status_raises_even_when_body_code_is_zero():
    """A 5xx with a body that (oddly) claims code:0 must still raise on the
    HTTP status. Without this, test_non_200_response_still_reads_body_to_-
    release_connection is caught by two guards at once (status!=200, and the
    code!=0 fallback since its body has no "code" key) and pins neither --
    this isolates the status!=200 guard specifically."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [FakeResponse(500, {"code": 0})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError):
        asyncio.run(api.async_get_config())


def test_api_call_with_auth_error_code_raises_auth_error():
    """The body-code route is exactly how dead credentials get reported --
    covered on the token endpoint, but this pins it on an API endpoint too.
    Without a test, `if code in AUTH_ERROR_CODES` can be deleted from _call
    and every test still passes: it silently falls through to the generic
    code!=0 branch instead of the specific auth one."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [FakeResponse(200, {"code": 3001, "message": "bad"})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudAuthError):
        asyncio.run(api.async_get_config())


def test_api_call_with_offline_code_raises_offline_error():
    """Same gap as above, for `if code == DEVICE_OFFLINE_CODE`."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [FakeResponse(200, {"code": 1001, "message": "offline"})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudOfflineError):
        asyncio.run(api.async_get_config())


def test_transport_error_is_wrapped_as_cloud_error():
    """Nothing coming out of session.request may escape the exception
    hierarchy raw -- every caller downstream only knows about EzhiCloudError
    and its subclasses."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [OSError("boom")],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError):
        asyncio.run(api.async_get_config())


class FakeClientError(Exception):
    """Stands in for aiohttp.ClientError, which cloud.py cannot import to
    catch by name. An OSError-only test would miss a narrowed `except
    OSError` that still wraps every real-world transport failure it needs
    to; this is not an OSError, so it forces the catch to stay broad."""


def test_non_os_transport_error_is_also_wrapped():
    """A genuine aiohttp.ClientError (modelled here, since we cannot import
    it) must be wrapped exactly like an OSError is -- the transport catch
    must not be narrowly OSError-shaped."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [FakeClientError("connection reset")],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError):
        asyncio.run(api.async_get_config())


def test_programming_error_propagates_unwrapped():
    """A bug in our own code (e.g. a malformed data payload raising
    TypeError) must surface as itself, not get misdiagnosed as a network
    problem -- the coordinator maps EzhiCloudError to a silent forever-retry,
    which would bury the traceback that shows the actual bug."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [TypeError("boom")],
    })
    api = make_api(session)

    with pytest.raises(TypeError):
        asyncio.run(api.async_get_config())


def test_timeout_error_message_names_the_budget():
    """A bare 'transport failure talking to the EZHI cloud: TimeoutError()'
    doesn't tell the user we gave up after N seconds -- name the configured
    timeout budget specifically for this case."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [TimeoutError("timed out")],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError, match="15"):
        asyncio.run(api.async_get_config())


def test_transport_failure_message_includes_the_url():
    """Token and API failures must not read identically in the HA log --
    include the URL so a transport failure on the token endpoint is
    distinguishable from one on an API endpoint."""
    session = FakeSession({
        "refreshToken": [OSError("boom")],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError, match="refreshToken"):
        asyncio.run(api.async_get_config())


def test_build_params_carries_untouched_fields_forward():
    """A mode switch must not silently drop the EPS/backup release."""
    params = cloud.build_system_mode_params(CONFIG, systemMode="4")

    assert params == {
        "systemMode": "4", "EPS": "1", "ECO": "0", "userSetPower": "200",
    }


def test_build_params_stringifies_and_ignores_extra_config_keys():
    config = {"systemMode": 2, "EPS": 1, "ECO": 0, "userSetPower": 200,
              "socMin": 10, "powerLimit": 1200}

    params = cloud.build_system_mode_params(config)

    assert params == {
        "systemMode": "2", "EPS": "1", "ECO": "0", "userSetPower": "200",
    }


def test_build_params_fails_loud_on_incomplete_config():
    """Never guess a default for a field that drives real hardware."""
    with pytest.raises(cloud.EzhiCloudError, match="EPS"):
        cloud.build_system_mode_params({"systemMode": "2", "ECO": "0",
                                        "userSetPower": "200"})


def test_build_params_rejects_unknown_kwargs():
    """A typo like `systemmode=` must not sail through as a silent no-op."""
    with pytest.raises(cloud.EzhiCloudError, match="systemmode"):
        cloud.build_system_mode_params(CONFIG, systemmode="4")


def test_build_params_normalises_bool_to_wire_string():
    """str(True) is "True" -- the cloud expects "1"/"0"."""
    config = {"systemMode": "2", "EPS": True, "ECO": "0", "userSetPower": "200"}

    params = cloud.build_system_mode_params(config)

    assert params["EPS"] == "1"


def test_build_params_carries_optional_fields_when_present():
    """dischargeProtection (a real battery deep-discharge floor, live value
    seen: 12%), governmentLevies and area are carried forward when the config
    has them. stayOn is not, since #22 -- see the next test. Merge-vs-replace is unresolved for this endpoint --
    carrying these is harmless if the cloud merges and essential if it
    replaces."""
    config = {**CONFIG, "dischargeProtection": "12", "stayOn": "0",
              "governmentLevies": "1", "area": "DE"}

    params = cloud.build_system_mode_params(config, systemMode="4")

    assert params["dischargeProtection"] == "12"
    assert params["governmentLevies"] == "1"
    assert params["area"] == "DE"


def test_build_params_does_not_carry_stay_on_forward():
    """#22: Stay on turns itself off after mode changes. A mode switch from
    here must not put stayOn on the wire at all, so this integration cannot be
    the writer that resets it -- not from a stale value, not on a firmware that
    treats any stayOn write differently."""
    config = {**CONFIG, "stayOn": "0"}

    params = cloud.build_system_mode_params(config, systemMode="4")

    assert "stayOn" not in params


def test_build_params_optional_fields_absence_does_not_raise():
    """Unlike the required four, a config lacking the optional four must not
    block a mode write."""
    params = cloud.build_system_mode_params(CONFIG, systemMode="4")

    assert "dischargeProtection" not in params
    assert "stayOn" not in params
    assert "governmentLevies" not in params
    assert "area" not in params


def test_is_truthy_accepts_json_bool_and_string_spelling():
    """The capture suggests real JSON booleans for write responses, but every
    field of the GET payload is a string -- the cloud plausibly sends both
    spellings, and bool("false") is True in plain Python."""
    assert cloud._is_truthy(True) is True
    assert cloud._is_truthy(False) is False
    assert cloud._is_truthy("true") is True
    assert cloud._is_truthy("1") is True
    assert cloud._is_truthy("false") is False
    assert cloud._is_truthy("0") is False
    assert cloud._is_truthy("") is False
    assert cloud._is_truthy(None) is False


def test_is_running_true_for_the_zero_spellings():
    """"0" (the capture), 0, False and 0.0 all mean "the inverter is
    running" -- switch.py's is_on and this must agree on what onOff's payload
    type actually is, and the test fixtures in this very file disagree with
    each other about it (line ~98 has a string socMin, line ~410 an int).
    Routed through wire_str, the same normalisation async_set_on_off's
    request body already relies on."""
    assert cloud.is_running("0") is True
    assert cloud.is_running(0) is True
    assert cloud.is_running(False) is True
    assert cloud.is_running(0.0) is True


def test_is_running_false_for_the_one_spellings():
    assert cloud.is_running("1") is False
    assert cloud.is_running(1) is False
    assert cloud.is_running(True) is False


def test_is_running_none_when_unknown():
    """No data yet -- not "off", which would tell an is_state('off')
    automation the wrong thing before the first poll has landed."""
    assert cloud.is_running(None) is None


def test_is_running_none_for_an_unmapped_value():
    """A value that normalises to neither "0" nor "1" must not be reported as
    "off" with false confidence -- the previous implementation's implicit
    `else False` would fail on the dangerous side: is_state(..., 'off') ->
    turn_on firing a hardware write while the inverter might be running."""
    assert cloud.is_running("2") is None
    assert cloud.is_running("") is None


def test_api_url_carries_the_v2_segment():
    """Every endpoint hangs off /aps-api-web/api/v2 -- measured, not inferred.

    Drop the segment and the cloud answers HTTP 200 with body code 4 "Internal
    Server Error" on every call: it looks like an outage, so the wrong path
    would be blamed on APsystems rather than on us. `endswith` assertions on the
    endpoint alone cannot catch that, hence this one pins the prefix.
    """
    assert cloud.API_URL == "https://app.api.apsystemsema.com:9223/aps-api-web/api/v2"
    # The token endpoint sits outside both the app path and the versioning.
    assert cloud.TOKEN_URL == "https://app.api.apsystemsema.com:9223/api/token/refreshToken"

    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG)],
    })
    api = make_api(session)
    asyncio.run(api.async_get_config())

    assert session.calls_to("systemMode")[0]["url"] == (
        "https://app.api.apsystemsema.com:9223"
        "/aps-api-web/api/v2/remote/ezInverter/systemMode"
    )


def test_turn_on_sends_status_zero_via_set_remote():
    """ON rides the generic setRemote channel with identifier onOff.

    Not the dedicated remote/ezInverter/onOff/{deviceId} endpoint: that one
    answers code 4001 ("parameter wrong") in both directions and never reaches
    the device -- measured 2026-08-08. status=0 is ON (inverted), and the
    format is live-verified: the sibling status=1 write over this exact route
    really powered the inverter down the same evening.
    """
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "setRemote": [ok({"flag": "0"})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_on_off(True))

    calls = session.calls_to("setRemote")
    assert len(calls) == 1
    call = calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("remote/common/setRemote")
    assert call["data"]["identifier"] == "onOff"
    # params travels as a JSON string inside the form payload.
    assert json.loads(call["data"]["params"]) == {"status": "0"}


def test_turn_off_sends_status_one_via_set_remote():
    """status=1 is OFF -- measured 2026-08-08: this exact write took the
    inverter off the network (ping dead 21:40:33, battery-button recovery).

    The scripted flag "0" is the measured SUCCESS shape on this channel, same
    as btOnOff (code 0, flag 0) -- under the old dedicated-endpoint writer a
    falsy flag raised, so this passing is what pins that flag is not read as
    a success bit here."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "setRemote": [ok({"flag": "0"})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_on_off(False))

    calls = session.calls_to("setRemote")
    assert len(calls) == 1
    assert calls[0]["data"]["identifier"] == "onOff"
    assert json.loads(calls[0]["data"]["params"]) == {"status": "1"}


def test_on_off_reject_propagates_as_cloud_error():
    """A rejected on/off surfaces through _call's non-zero-code check.

    setRemote carries no usable flag/reason semantics for onOff (flag is 0 on
    measured success), so the dedicated endpoint's reason:1 offline diagnosis
    -- battery-button advice included -- went away with that endpoint. A
    non-zero body code is the one real reject signal on this route; 4001 is
    exactly what the dead endpoint used to answer. An offline device still
    maps to EzhiCloudOfflineError via _call's code-1001 branch, pinned by
    test_api_call_with_offline_code_raises_offline_error."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "setRemote": [FakeResponse(
            200, {"code": 4001, "message": "Parameter information is wrong"}
        )],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError):
        asyncio.run(api.async_set_on_off(True))

    assert len(session.calls_to("setRemote")) == 1


def test_set_system_mode_posts_full_params_json():
    """async_set_system_mode fetches its own fresh config rather than trusting
    a cached one -- a poll can be up to a minute old, and writing a stale
    EPS/ECO back would undo a change made from the vendor app meanwhile."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        # GET (fresh config) then POST (the write), same URL substring.
        "systemMode": [ok(CONFIG), ok({"flag": True})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_system_mode(systemMode="4"))

    calls = session.calls_to("systemMode")
    assert len(calls) == 2
    get_call, post_call = calls
    assert get_call["method"] == "GET"
    assert post_call["method"] == "POST"
    assert post_call["data"]["deviceId"] == "D00000000000"
    assert post_call["data"]["identifierType"] == "1"
    assert post_call["data"]["maxPowerFlag"] == "0"
    assert json.loads(post_call["data"]["params"]) == {
        "systemMode": "4", "EPS": "1", "ECO": "0", "userSetPower": "200",
    }


def test_set_system_mode_raises_on_rejection():
    """flag:false is a failure, never a success -- a rejected mode change
    must not silently count as one. The flag check already exists in the
    code but, before this test, deleting it left the suite green: the only
    existing test scripted flag:True and only asserted the payload."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG), ok({"flag": False})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError):
        asyncio.run(api.async_set_system_mode(systemMode="4"))


def test_set_soc_limit_sends_both_bounds():
    """The socLimit endpoint takes both bounds, so both always travel."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG)],
        "socLimit": [ok({"flag": True})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_soc_limit(20, 95))

    calls = session.calls_to("socLimit")
    assert len(calls) == 1
    assert calls[0]["data"]["socMin"] == "20"
    assert calls[0]["data"]["socMax"] == "95"


def test_rejected_write_raises():
    """flag:false is a failure, never a success."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG)],
        "socLimit": [ok({"flag": False})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError):
        asyncio.run(api.async_set_soc_limit(20, 95))

    assert len(session.calls_to("socLimit")) == 1


def test_rejected_write_with_string_flag_still_raises():
    """Task 5 only probes the GET, never a write response -- the capture
    suggests real JSON booleans for `flag`, but every field of the GET
    payload is a string, so a write response plausibly sends "false" too.
    bool("false") is True in plain Python: a rejected write would silently
    count as success without a spelling-tolerant check."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "socLimit": [ok({"flag": "false"})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError):
        asyncio.run(api.async_set_soc_limit(20, 95))


def test_set_soc_limit_rejects_implausible_bounds():
    """This writes real hardware config -- validate at the boundary even
    though the number entity will validate too. Must fail before any network
    call, not after."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "socLimit": [ok({"flag": True})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError):
        asyncio.run(api.async_set_soc_limit(95, 20))

    assert session.calls == []


def test_raising_soc_min_past_the_discharge_floor_is_refused_here_too():
    """The bug this pair of tests exists for.

    The guard lived only on the systemMode path, while the shipped SOC Minimum
    entity writes through socLimit -- so the entity could set a floor the app
    refuses and the device then silently clamps. Live config at the time:
    dischargeProtection 12, socMin 10.
    """
    config = {**CONFIG, "socMin": "10", "dischargeProtection": "12"}
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(config)],
        "socLimit": [ok({"flag": True})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError, match="discharge protection"):
        asyncio.run(api.async_set_soc_limit(soc_min=30))

    assert session.calls_to("socLimit") == []   # refused before the write


def test_soc_max_alone_is_not_blocked_by_an_existing_bad_pair():
    """Only the value the caller moves is judged.

    A config that already violates the rule must not make an unrelated socMax
    change impossible -- the same carry-forward exemption the systemMode path
    has.
    """
    config = {**CONFIG, "socMin": "30", "dischargeProtection": "12"}
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(config)],
        "socLimit": [ok({"flag": True})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_soc_limit(soc_max=90))

    assert len(session.calls_to("socLimit")) == 1


def test_set_soc_limit_re_reads_even_when_given_both_bounds():
    """This used to skip the GET when nothing had to be filled in.

    That optimisation is what let the shipped SOC Minimum entity write a floor
    the discharge-protection guard would have refused: the guard needs the
    current dischargeProtection, which only the config carries. One GET is
    cheaper than a rule that holds on one write path and not its twin.
    """
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG)],
        "socLimit": [ok({"flag": True})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_soc_limit(20, 95))

    assert len(session.calls_to("systemMode")) == 1
    assert len(session.calls_to("socLimit")) == 1


def test_set_soc_limit_fetches_the_omitted_bound():
    """Setting only socMax must not trust a cached socMin -- a poll can be up
    to a minute old, and writing a stale bound back would revert a change
    made from the vendor app meanwhile. Same freshness rule as
    async_set_system_mode, now applied to its twin endpoint too."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        # The socLimit-fetch GET reuses the systemMode endpoint (async_get_config).
        "systemMode": [ok(CONFIG)],
        "socLimit": [ok({"flag": True})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_soc_limit(soc_max=90))

    assert len(session.calls_to("systemMode")) == 1
    post_call = session.calls_to("socLimit")[0]
    assert post_call["data"]["socMin"] == "10"  # CONFIG's socMin, freshly read
    assert post_call["data"]["socMax"] == "90"


def test_set_soc_limit_fetches_the_omitted_min_bound():
    """The mirror of test_set_soc_limit_fetches_the_omitted_bound, and the
    exact path number.EzhiCloudSocNumber's async_set_native_value takes on
    every single write of *_soc_minimum: only soc_min supplied, soc_max
    fetched fresh."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG)],
        "socLimit": [ok({"flag": True})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_soc_limit(soc_min=15))

    assert len(session.calls_to("systemMode")) == 1
    post_call = session.calls_to("socLimit")[0]
    assert post_call["data"]["socMin"] == "15"
    assert post_call["data"]["socMax"] == "100"  # CONFIG's socMax, freshly read


def test_set_soc_limit_accepts_a_float_style_string_bound():
    """The read side (number.py's _safe_float) is fine with "100.0"; the
    write side must accept exactly what the read side just displayed. Before
    this, editing only socMin failed whenever the untouched socMax came back
    from the cloud as "100.0", because _to_int's plain int() rejects it."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok({**CONFIG, "socMax": "100.0"})],
        "socLimit": [ok({"flag": True})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_soc_limit(soc_min=15))

    post_call = session.calls_to("socLimit")[0]
    assert post_call["data"]["socMax"] == "100"


def test_set_soc_limit_raises_when_fetched_config_lacks_the_bound():
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok({"onOff": "0"})],  # no socMin/socMax in this payload
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError, match="socMin/socMax"):
        asyncio.run(api.async_set_soc_limit(soc_max=90))


def test_set_soc_limit_rejects_non_numeric_config_field():
    """A malformed cloud value must surface as EzhiCloudError, not a bare
    ValueError escaping past the client's documented exception contract."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok({**CONFIG, "socMin": "not-a-number"})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError, match="socMin"):
        asyncio.run(api.async_set_soc_limit(soc_max=90))


def test_concurrent_first_calls_trigger_exactly_one_refresh():
    """Two callers racing on an unrefreshed token must not both refresh --
    this is the declared risk area for the double-checked locking in
    _ensure_token, and was previously only exercised sequentially."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG)],
    })
    api = make_api(session)

    async def both():
        return await asyncio.gather(
            api.async_get_config(), api.async_get_config()
        )

    results = asyncio.run(both())

    assert results == [CONFIG, CONFIG]
    assert len(session.calls_to("refreshToken")) == 1
    assert len(session.calls_to("systemMode")) == 2


def test_get_config_uses_deviceId_type_language_params():
    """Pin the systemMode GET parameter shape -- the plan's one declared open
    guess (docs/ezhi-cloud-api-map.md doesn't capture the query params). If
    Task 5's live probe finds a different shape, this test must be the thing
    that changes, deliberately."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG)],
    })
    api = make_api(session)

    asyncio.run(api.async_get_config())

    call = session.calls_to("systemMode")[0]
    assert call["params"] == {
        "deviceId": "D00000000000", "type": "EZHI", "language": "en",
    }


# --- ECO/EPS interlock -------------------------------------------------
#
# The firmware rejects ECO=1 together with EPS=1. switch.py cannot be tested
# here (no HA harness), so the pairing lives in cloud.py and is pinned below.


def _system_mode_params(session):
    """The params blob of the one systemMode POST the session recorded."""
    posts = [c for c in session.calls_to("systemMode") if c["method"] == "POST"]
    assert len(posts) == 1, f"expected exactly one POST, got {len(posts)}"
    return json.loads(posts[0]["data"]["params"])


def _mode_session(config=None):
    return FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        # First call is the read-modify-write GET, second the POST.
        "systemMode": [ok(config or CONFIG), ok({"flag": True})],
    })


def test_enabling_backup_power_clears_eco_in_the_same_write():
    """EPS=1 and ECO=1 together is a state the device rejects."""
    session = _mode_session({**CONFIG, "EPS": "0", "ECO": "1"})
    api = make_api(session)

    asyncio.run(api.async_set_backup_power(True))

    params = _system_mode_params(session)
    assert params["EPS"] == "1"
    assert params["ECO"] == "0"


def test_disabling_backup_power_does_not_enable_eco():
    """Off is off -- not "switch to the other one"."""
    session = _mode_session({**CONFIG, "EPS": "1", "ECO": "0"})
    api = make_api(session)

    asyncio.run(api.async_set_backup_power(False))

    params = _system_mode_params(session)
    assert params["EPS"] == "0"
    assert params["ECO"] == "0"


def test_enabling_eco_clears_backup_power_in_the_same_write():
    session = _mode_session({**CONFIG, "EPS": "1", "ECO": "0"})
    api = make_api(session)

    asyncio.run(api.async_set_eco(True))

    params = _system_mode_params(session)
    assert params["ECO"] == "1"
    assert params["EPS"] == "0"


def test_disabling_eco_does_not_enable_backup_power():
    session = _mode_session({**CONFIG, "EPS": "0", "ECO": "1"})
    api = make_api(session)

    asyncio.run(api.async_set_eco(False))

    params = _system_mode_params(session)
    assert params["ECO"] == "0"
    assert params["EPS"] == "0"


# --- discharge protection floor ----------------------------------------


def test_discharge_protection_below_soc_min_plus_margin_is_refused():
    """The app enforces socMin+2; this write path is the only other way in."""
    session = _mode_session({**CONFIG, "socMin": "10", "dischargeProtection": "12"})
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError, match="at least"):
        asyncio.run(api.async_set_system_mode(dischargeProtection=11))

    assert [c for c in session.calls_to("systemMode") if c["method"] == "POST"] == []


def test_discharge_protection_exactly_at_the_margin_is_allowed():
    session = _mode_session({**CONFIG, "socMin": "10", "dischargeProtection": "20"})
    api = make_api(session)

    asyncio.run(api.async_set_system_mode(dischargeProtection=12))

    assert _system_mode_params(session)["dischargeProtection"] == "12"


def test_a_plain_mode_switch_is_not_blocked_by_a_preexisting_bad_floor():
    """Never refuse a write over a value the caller did not set."""
    session = _mode_session({**CONFIG, "socMin": "50", "dischargeProtection": "12"})
    api = make_api(session)

    asyncio.run(api.async_set_system_mode(systemMode="4"))

    assert _system_mode_params(session)["systemMode"] == "4"


def test_lowering_soc_min_under_the_floor_is_also_checked():
    """The rule couples two fields, so moving either one has to be checked."""
    session = _mode_session({**CONFIG, "socMin": "10", "dischargeProtection": "12"})
    api = make_api(session)

    # socMin 11 would leave the existing floor of 12 only 1% above it.
    with pytest.raises(cloud.EzhiCloudError, match="at least"):
        asyncio.run(api.async_set_system_mode(socMin=11))


# --- the widened write vocabulary --------------------------------------


def test_power_limit_is_a_settable_system_mode_field():
    """powerLimit needs no separate endpoint -- it is a params field."""
    session = _mode_session()
    api = make_api(session)

    asyncio.run(api.async_set_system_mode(powerLimit=800))

    assert _system_mode_params(session)["powerLimit"] == "800"


def test_schedule_lists_are_not_carried_forward():
    """wire_str would turn a schedule into str(list) and corrupt it."""
    assert "outputPowerStrategyWeekly" not in cloud.SYSTEM_MODE_OPTIONAL_KEYS
    assert "outputPowerStrategy" not in cloud.SYSTEM_MODE_OPTIONAL_KEYS

    config = {**CONFIG, "outputPowerStrategyWeekly": [{"weekly": ["MON"]}]}
    params = cloud.build_system_mode_params(config, systemMode="4")
    assert "outputPowerStrategyWeekly" not in params


def test_a_typo_in_a_field_name_is_still_refused():
    """Widening the vocabulary must not turn typos into silent no-ops."""
    with pytest.raises(cloud.EzhiCloudError, match="unknown"):
        cloud.build_system_mode_params(CONFIG, powerLimits=800)


def test_power_limit_is_not_carried_forward_into_an_unrelated_write():
    """The regression this category was created for.

    The POST hardcodes maxPowerFlag="0", and the device only allows a limit
    above 800 W while high-power mode is on. Re-asserting a live 1200 under
    that flag risks the device clamping it -- so a mode switch must not send
    powerLimit at all unless the caller set it.
    """
    session = _mode_session({**CONFIG, "powerLimit": "1200"})
    api = make_api(session)

    asyncio.run(api.async_set_system_mode(systemMode="4"))

    assert "powerLimit" not in _system_mode_params(session)


def test_setting_power_limit_explicitly_still_sends_it():
    """Not carried forward is not the same as not settable."""
    session = _mode_session({**CONFIG, "powerLimit": "1200"})
    api = make_api(session)

    asyncio.run(api.async_set_system_mode(powerLimit=800))

    assert _system_mode_params(session)["powerLimit"] == "800"


# --- high power mode ----------------------------------------------------

SCHEDULE_50W = [{"weekly": ["MON"], "strategy": ["07000021000020050"]}]
SCHEDULE_1000W = [{"weekly": ["MON"], "strategy": ["07000021000021000"]}]


def test_schedule_powers_decode_the_trailing_watts():
    """"07000021000020050" is 07:00:00-21:00:00, mode 2, 50 W."""
    assert cloud.weekly_schedule_powers(
        {"outputPowerStrategyWeekly": SCHEDULE_50W}) == [50]
    assert cloud.weekly_schedule_powers(
        {"outputPowerStrategyWeekly": SCHEDULE_1000W}) == [1000]


def test_schedule_powers_tolerate_junk_instead_of_guessing():
    """A string that doesn't fit the shape is skipped, not misread."""
    config = {"outputPowerStrategyWeekly": [
        {"strategy": ["nonsense", "", None]},
        {"no_strategy_key": 1},
        "not even a dict",
    ]}
    assert cloud.weekly_schedule_powers(config) == []
    assert cloud.weekly_schedule_powers({}) == []


def test_high_power_on_writes_1200():
    session = _mode_session({**CONFIG, "powerLimit": "800"})
    api = make_api(session)

    asyncio.run(api.async_set_high_power(True))

    assert _system_mode_params(session)["powerLimit"] == "1200"


def test_high_power_off_writes_800():
    session = _mode_session({**CONFIG, "powerLimit": "1200"})
    api = make_api(session)

    asyncio.run(api.async_set_high_power(False))

    assert _system_mode_params(session)["powerLimit"] == "800"


def test_lowering_the_limit_under_a_schedule_entry_is_refused():
    """Never silently rewrite a schedule as a side effect of another setting."""
    session = _mode_session({
        **CONFIG, "powerLimit": "1200",
        "outputPowerStrategyWeekly": SCHEDULE_1000W,
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError, match="1000 W"):
        asyncio.run(api.async_set_high_power(False))


def test_daily_schedule_powers_decode_both_shapes():
    """The daily outputPowerStrategy may be bare strings or {"strategy":[...]}
    blocks; both decode to the trailing watts, junk is skipped."""
    assert cloud.daily_schedule_powers(
        {"outputPowerStrategy": ["07000021000021000"]}) == [1000]
    assert cloud.daily_schedule_powers(
        {"outputPowerStrategy": [{"strategy": ["07000021000020050"]}]}) == [50]
    assert cloud.daily_schedule_powers(
        {"outputPowerStrategy": ["nonsense", "", None, {"no_strategy": 1}]}) == []
    assert cloud.daily_schedule_powers({}) == []


def test_lowering_the_limit_under_a_daily_schedule_entry_is_refused():
    """The ceiling guard now covers the daily schedule, not only the weekly one."""
    session = _mode_session({
        **CONFIG, "powerLimit": "1200",
        "outputPowerStrategy": ["07000021000021000"],   # 1000 W daily entry
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError, match="1000 W"):
        asyncio.run(api.async_set_high_power(False))

    assert [c for c in session.calls_to("systemMode") if c["method"] == "POST"] == []


def test_lowering_the_limit_over_a_small_schedule_entry_is_fine():
    session = _mode_session({
        **CONFIG, "powerLimit": "1200",
        "outputPowerStrategyWeekly": SCHEDULE_50W,
    })
    api = make_api(session)

    asyncio.run(api.async_set_high_power(False))

    assert _system_mode_params(session)["powerLimit"] == "800"


def test_raising_the_limit_is_never_blocked_by_the_schedule():
    """The guard is about lowering below an entry, not about the schedule
    existing at all."""
    session = _mode_session({
        **CONFIG, "powerLimit": "800",
        "outputPowerStrategyWeekly": SCHEDULE_1000W,
    })
    api = make_api(session)

    asyncio.run(api.async_set_high_power(True))

    assert _system_mode_params(session)["powerLimit"] == "1200"


def test_the_schedule_itself_is_never_written_back():
    """It is a list; wire_str would send it as str(list)."""
    session = _mode_session({**CONFIG, "outputPowerStrategyWeekly": SCHEDULE_50W})
    api = make_api(session)

    asyncio.run(api.async_set_high_power(True))

    assert "outputPowerStrategyWeekly" not in _system_mode_params(session)


# --- concurrent writes ------------------------------------------------------

def test_two_writes_do_not_interleave_their_read_modify_write():
    """Setting SOC minimum and maximum back to back must not lose one.

    Both calls are GET-then-POST. Without a lock held across the pair, the
    second GET can land before the first POST, so the second write carries the
    pre-change value and silently undoes the first -- with both reporting
    success. The FakeSession yields to the loop on every request, so an
    unlocked implementation really does interleave here.
    """
    order: list[str] = []

    class TracingSession(FakeSession):
        async def request(self, method, url, params=None, data=None, headers=None):
            if "systemMode" in url and method == "GET":
                order.append("read")
            elif "socLimit" in url:
                order.append("write")
            return await super().request(method, url, params, data, headers)

    session = TracingSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "systemMode": [ok(CONFIG)],
        "socLimit": [ok({"flag": True})],
    })
    api = make_api(session)

    async def both():
        await asyncio.gather(
            api.async_set_soc_limit(soc_min=15),
            api.async_set_soc_limit(soc_max=90),
        )

    asyncio.run(both())

    # Each write's read must be immediately followed by its own write.
    assert order == ["read", "write", "read", "write"], order


# --- setRemote, the generic control channel ---------------------------------


def test_set_remote_posts_the_five_form_fields():
    """The wake path rides on this endpoint, so its shape is pinned here.

    Form: deviceId, type=EZHI, language, identifier, params (JSON string) --
    read off the app's own bundle and confirmed by the 2026-08-05 capture.
    """
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "setRemote": [ok({"flag": "0"})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_remote("btOnOff", {"status": "0"}))

    calls = session.calls_to("setRemote")
    assert len(calls) == 1
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"].endswith("remote/common/setRemote")
    assert calls[0]["data"] == {
        "deviceId": "D00000000000",
        "type": "EZHI",
        "language": "en",
        "identifier": "btOnOff",
        "params": json.dumps({"status": "0"}),
    }


def test_set_remote_does_not_read_flag_as_failure():
    """btOnOff answers code 0 with flag 0 and still switches the radio on.

    Measured 2026-08-05: both writes came back flag 0, and the device started
    advertising right after. Treating flag as the success bit here -- as the
    systemMode and onOff writers do -- would turn a working wake into an error.
    """
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "setRemote": [ok({"flag": "0"})],
    })
    api = make_api(session)

    asyncio.run(api.async_set_remote("btOnOff", {"status": "1"}))   # must not raise


def test_set_remote_still_raises_on_an_error_code():
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "setRemote": [FakeResponse(200, {"code": 1001, "message": "offline"})],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError):
        asyncio.run(api.async_set_remote("btOnOff", {"status": "0"}))


# --- re-login when the refresh_token has expired ---------------------------
#
# The EMA refresh_token lives seven days server-side and refreshToken does not
# extend it. The vendor app persists the account credentials and logs in again
# on codes 3000-3004; with credentials stored, the client does the same.

DEAD_REFRESH = FakeResponse(200, {"code": 3004, "message": "token invalid"})
LOGIN_OK = ok({"user_id": "u1", "access_token": "JWT-LOGIN",
               "refresh_token": "RT-NEW"})


def test_dead_refresh_token_relogs_in_when_credentials_are_stored():
    persisted: list[dict] = []
    session = FakeSession({
        "refreshToken": [DEAD_REFRESH],
        "loginEncrypt": [LOGIN_OK],
        "systemMode": [ok(CONFIG)],
    })
    api = make_api(session, username="ema-user", password="secret",
                   on_tokens=persisted.append)

    result = asyncio.run(api.async_get_config())

    assert result == CONFIG
    assert len(session.calls_to("loginEncrypt")) == 1
    gets = session.calls_to("systemMode")
    assert gets[0]["headers"]["Authorization"] == "Bearer JWT-LOGIN"
    # The new pair is handed out exactly once, so the caller can persist it.
    assert persisted == [{"access_token": "JWT-LOGIN", "refresh_token": "RT-NEW"}]


def test_relogin_swaps_in_the_new_refresh_token():
    session = FakeSession({
        "refreshToken": [DEAD_REFRESH, ok({"access_token": "JWT-2"})],
        "loginEncrypt": [LOGIN_OK],
        "systemMode": [ok(CONFIG)],
    })
    api = make_api(session, username="ema-user", password="secret")
    asyncio.run(api.async_get_config())

    api._token_expires = 0.0  # cadence elapsed -> next call refreshes again
    asyncio.run(api.async_get_config())

    refreshes = session.calls_to("refreshToken")
    assert len(refreshes) == 2
    assert refreshes[1]["data"]["refresh_token"] == "RT-NEW"
    assert refreshes[1]["headers"]["Authorization"] == "Bearer JWT-LOGIN"
    assert len(session.calls_to("loginEncrypt")) == 1


def test_rejected_relogin_is_an_auth_error_and_persists_nothing():
    persisted: list[dict] = []
    session = FakeSession({
        "refreshToken": [DEAD_REFRESH],
        "loginEncrypt": [FakeResponse(200, {"code": 3002, "message": "bad"})],
    })
    api = make_api(session, username="ema-user", password="wrong",
                   on_tokens=persisted.append)

    with pytest.raises(cloud.EzhiCloudAuthError):
        asyncio.run(api.async_get_config())
    assert persisted == []


def test_dead_refresh_token_without_credentials_does_not_try_to_log_in():
    session = FakeSession({
        "refreshToken": [DEAD_REFRESH],
        "loginEncrypt": [LOGIN_OK],
    })
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudAuthError):
        asyncio.run(api.async_get_config())
    assert session.calls_to("loginEncrypt") == []


def test_clear_alarm_posts_the_code_without_identifiertype():
    """clearAlarm is the setParam base form MINUS identifierType/maxPowerFlag
    (unlike systemMode) -- reconstructed from the app bundle 2026-10-14."""
    session = FakeSession({
        "refreshToken": [ok({"access_token": "JWT-1"})],
        "clearAlarm": [ok({"flag": True})],
    })
    api = make_api(session)

    asyncio.run(api.async_clear_alarm("VRP"))

    posts = session.calls_to("clearAlarm")
    assert len(posts) == 1
    data = posts[0]["data"]
    assert data["deviceId"] == "D00000000000"
    assert data["type"] == "EZHI"
    assert json.loads(data["params"]) == {"VRP": "1"}
    assert "identifierType" not in data
    assert "maxPowerFlag" not in data


# --- Stay on (stayOn, inverted) ----------------------------------------------

def test_is_stay_on_reads_the_inverted_field():
    """"0" is ENABLED -- the vendor app's own reading, and the easy one to flip."""
    assert cloud.is_stay_on("0") is True
    assert cloud.is_stay_on(0) is True
    assert cloud.is_stay_on("1") is False
    assert cloud.is_stay_on(1.0) is False


def test_is_stay_on_does_not_guess():
    assert cloud.is_stay_on(None) is None
    assert cloud.is_stay_on("2") is None
    assert cloud.is_stay_on("") is None


def test_stay_on_wire_is_the_inverse_of_the_reader():
    assert cloud.stay_on_wire(True) == "0"
    assert cloud.stay_on_wire(False) == "1"
    for on in (True, False):
        assert cloud.is_stay_on(cloud.stay_on_wire(on)) is on


def test_enabling_stay_on_writes_zero():
    session = _mode_session({**CONFIG, "socMin": "10", "stayOn": "1"})
    api = make_api(session)

    asyncio.run(api.async_set_system_mode(stayOn=cloud.stay_on_wire(True)))

    assert _system_mode_params(session)["stayOn"] == "0"


def test_enabling_stay_on_below_the_soc_floor_is_refused():
    """The vendor app refuses this too ("stayOnSocTooLowTip")."""
    session = _mode_session({**CONFIG, "socMin": "5", "stayOn": "1"})
    api = make_api(session)

    with pytest.raises(cloud.EzhiCloudError, match="minimum SOC"):
        asyncio.run(api.async_set_system_mode(stayOn="0"))

    assert [c for c in session.calls_to("systemMode") if c["method"] == "POST"] == []


def test_disabling_stay_on_below_the_soc_floor_is_allowed():
    session = _mode_session({**CONFIG, "socMin": "5", "stayOn": "0"})
    api = make_api(session)

    asyncio.run(api.async_set_system_mode(stayOn="1"))

    assert _system_mode_params(session)["stayOn"] == "1"


def test_a_mode_switch_is_not_blocked_by_a_low_soc_floor_with_stay_on():
    """The check is for writes that set stayOn. A mode switch leaves it out
    entirely, so a low socMin with Stay on enabled must not lock mode changes."""
    session = _mode_session({**CONFIG, "socMin": "5", "stayOn": "0"})
    api = make_api(session)

    asyncio.run(api.async_set_system_mode(systemMode="4"))

    params = _system_mode_params(session)
    assert "stayOn" not in params
    assert params["systemMode"] == "4"


def test_stay_on_check_skips_an_unreadable_soc_floor():
    config = {k: v for k, v in CONFIG.items() if k != "socMin"}
    params = cloud.build_system_mode_params({**config, "stayOn": "1"}, stayOn="0")
    assert params["stayOn"] == "0"
