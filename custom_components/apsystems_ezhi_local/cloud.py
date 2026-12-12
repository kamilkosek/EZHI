"""Cloud control client for the APsystems EZHI (EMA cloud).

Control commands are cloud-only: the local HTTP API exposes five read endpoints
plus setPower and nothing else. Verified exhaustively 2026-07-30/31.

Endpoint paths and the systemMode field vocabulary come from the vendor
app's own bundled API client, read out of the decompiled APK, not from a
packet capture. Where a capture and the app source disagreed, the app source
won -- an early transcription of the base URL dropped the /api/v2 segment,
which every endpoint answers with a misleading "Internal Server Error".

Deliberately free of homeassistant imports so it can be unit-tested standalone.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://app.api.apsystemsema.com:9223"
# The /api/v2 segment is mandatory and measured, not inferred: without it every
# remote/ezInverter endpoint answers HTTP 200 with body code 4 "Internal Server
# Error" -- which reads like a cloud outage, not a wrong path. Probed 2026-08-01
# across six read endpoints, all six code 4 -> code 0 with the segment. The
# reference doc contradicted itself here; test_api_url_carries_the_v2_segment
# pins it so a future edit cannot quietly drop it again.
API_URL = f"{BASE_URL}/aps-api-web/api/v2"
# The token endpoint is NOT under /aps-api-web and NOT versioned. Verified live.
TOKEN_URL = f"{BASE_URL}/api/token/refreshToken"
LOGIN_URL = f"{BASE_URL}/api/token/generateToken/user/loginEncrypt"

# Login credentials from the vendor app, recovered from the decompiled APK
# (S0/c.java, called from com/apsystems/apeasypower/http/d.java). They are
# constants of the app, identical for every user, and trivially extractable
# from the APK by anyone -- but see the README: shipping them is what removes
# the HTTPS-proxy capture from the setup instructions.
LOGIN_APP_ID = "4029817264d4821d0164d4821dd80015"
LOGIN_APP_SECRET = "EZAd2023"
# RSA-2048 public key the app wraps the per-login AES key and IV in.
LOGIN_PUBLIC_KEY_DER_B64 = (
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAgdwBhVodMQ84lYZhDSGOUDQAks+NMa7WQ83mR1OyHiIW"
    "tZ1wWAh4H7fclkdNS3lWCmDH9ldF7Kf6JlEvZTc0Textv+YMLXO2gdDIoBvg7vlhY4HxOjXUIFQ+s7cWRrmEIgVV"
    "nTBLZU1GMC8zld7WH9v9EYCAqK7rvGJP0STZ/g6BP8RGJKhdpY6b+ndMXRUBYwkqy8m1SDJHm1FeHSLQWTaWbP5p"
    "z1yrGkkwvx+pib6wli+WE70/uPHp0zXZK5iUwmRQfOkTjDOGJyEE1dqkfHDTqne5ED81M4fCIEFYhyvnr1rifVJK"
    "HCDRGYQpJ0CiffjjH1ZOGSIN4JPG1EEIjQIDAQAB"
)

# The JWT lives 2 h. Refresh well before that rather than waiting for a 401 —
# the 401 path stays as the backstop. This is our refresh cadence, not the
# token's actual lifetime.
TOKEN_REFRESH_AFTER_SECONDS = 6000

# The cloud reports a dead refresh_token as one of these.
AUTH_ERROR_CODES = {3000, 3001, 3002, 3003, 3004}
# The device is not reachable over MQTT.
DEVICE_OFFLINE_CODE = 1001


class EzhiCloudError(Exception):
    """A cloud call failed: transport, HTTP status or a non-zero body code."""


class EzhiCloudAuthError(EzhiCloudError):
    """The refresh_token is dead — the user has to capture a new one."""


class EzhiCloudOfflineError(EzhiCloudError):
    """The inverter is not reachable by the cloud (MQTT disconnected)."""


# The systemMode POST MERGES into the cloud's existing params, it does not
# replace the blob. Settled 2026-08-01 from two independent directions: the
# vendor app sends a different, partial field set per mode (mode 4 sends only
# systemMode/stayOn/thirdLink, mode 3 sometimes only systemMode/tax), which
# under replace semantics would wipe SOC bounds and EPS on every mode switch
# in the app itself; and a live mode-4 write from the app left EPS,
# dischargeProtection, socMin/socMax and powerLimit all untouched.
#
# Carrying these forward is therefore belt-and-braces rather than load-
# bearing. It stays because re-writing a just-read value costs nothing --
# but see SYSTEM_MODE_SETTABLE_KEYS for the case where it costs plenty.
#
# Required: a config that doesn't have these yet is refused rather than
# guessed at, since a wrong guess drives real hardware and all four always
# exist once the cloud has answered even once.
SYSTEM_MODE_KEYS = ("systemMode", "EPS", "ECO", "userSetPower")
# Carried forward when present, never required: dischargeProtection is a real
# battery deep-discharge floor (live value seen: 12%), and a config lacking
# any of these must not block a mode write.
#
# The full write vocabulary comes from the vendor app's own payload builders.
# Deliberately NOT included:
# outputPowerStrategy and outputPowerStrategyWeekly. Those are lists, and
# every value here goes through wire_str -- carrying a schedule forward as
# str(list) would corrupt it.
#
# stayOn used to be here and was moved to SYSTEM_MODE_SETTABLE_KEYS -- see there.
SYSTEM_MODE_OPTIONAL_KEYS = ("dischargeProtection", "governmentLevies", "area")

# Accepted in `changes`, but deliberately NOT carried forward on their own.
#
# powerLimit is why this third category exists. It is the high-power setting
# (800 vs 1200 W), and 1200 W is the one the app gates behind a disclaimer
# about exceeding regulatory feed-in limits. Carrying it forward would re-
# assert that value on every unrelated mode switch or SOC edit -- turning a
# deliberate, acknowledged choice into something the integration keeps
# re-asserting on the user's behalf, and putting it on the wire during writes
# that have nothing to do with it. Under the merge semantics the cloud actually
# has, carrying it buys nothing anyway: the cloud keeps the value regardless.
#
# Set it only through async_set_high_power, which is what the acknowledgement
# gate in the service handler guards.
#
# singlePhase and thirdLink are topology, not preferences: re-writing them
# from a poll is pointless and their coupling to the rest is unverified.
#
# stayOn (Stay on, inverted: "0" = enabled) moved here from the carried set
# because of issue #22, where Stay on turns itself off after mode changes.
# Carrying it meant every mode switch or SOC edit from Home Assistant put a
# stayOn write on the wire, so this integration was one of the writers that
# could reset it -- from a stale or misread value, or on a firmware that
# treats any stayOn write differently. Not carrying it takes the integration
# out of that list by construction. Leaving it out is safe for the same reason
# as powerLimit: the write merges, and the vendor app itself omits stayOn in
# several modes. Set it only through the Stay On switch.
SYSTEM_MODE_SETTABLE_KEYS = (
    "powerLimit", "singlePhase", "thirdLink", "socMin", "stayOn",
)

# The firmware treats ECO and EPS as mutually exclusive: ECO=1 forces EPS=0
# (verified 2026-07-31). Both always travel in one write so the pair can never
# be observed, even briefly, in a state the device would not accept.
ECO_EPS_EXCLUSIVE = True

# The app's own rule for the deep-discharge floor: "the effective discharge
# protection threshold must be at least 2% above the configured minimum SOC".
DISCHARGE_PROTECTION_MARGIN = 2

# The app's rule for "Stay on": it refuses to enable it while the minimum SOC is
# below 10% (its "stayOnSocTooLowTip"). Enabling it from here under that floor
# would be a combination the app never produces, with an effect nobody has
# measured -- the device may well move socMin itself. See _check_stay_on_soc.
STAY_ON_MIN_SOC = 10

# "High power mode" in the vendor app is nothing but these two values of
# powerLimit -- currentPower is only ever assigned minPower or maxPower, never
# anything between. maxPowerFlag stays "0" either way; the app never sets it to
# "1" anywhere in its bundle, and remote/ezInverter/maxPower/{userId} is a GET
# that asks what ceiling this account is allowed, not a write.
#
# 1200 is the app's built-in maxPower default. It can in principle be lowered
# per account by that GET, so a device that clamps 1200 to something else is
# possible -- the post-write re-read is what tells the truth.
STANDARD_POWER_LIMIT = 800
HIGH_POWER_LIMIT = 1200


def _trailing_power(text: Any) -> int | None:
    """The watt value at the tail of a schedule entry, or None if it doesn't fit.

    Format decoded from the app's own strategy handling: HHMMSS start, HHMMSS
    end, one mode digit, then four digits of watts -- "07000021000020050" is
    07:00:00-21:00:00, mode 2, 50 W. Only the trailing power is needed, so
    nothing else is parsed and a string that does not fit is skipped rather than
    guessed at.
    """
    s = str(text)
    return int(s[-4:]) if len(s) >= 4 and s[-4:].isdigit() else None


def weekly_schedule_powers(config: dict) -> list[int]:
    """The watt values encoded in the weekly output schedule.

    The weekly schedule is a list of {"strategy": [str, ...], "weekly": [...]}
    blocks; the daily outputPowerStrategy is handled by daily_schedule_powers.
    """
    powers = []
    for block in config.get("outputPowerStrategyWeekly") or []:
        if not isinstance(block, dict):
            continue
        for entry in block.get("strategy") or []:
            if (p := _trailing_power(entry)) is not None:
                powers.append(p)
    return powers


def daily_schedule_powers(config: dict) -> list[int]:
    """The watt values encoded in the daily outputPowerStrategy.

    Same trailing-power encoding as the weekly schedule -- the app builds each
    daily entry as start("HHMM")+"00"+stop("HHMM")+"00"+type+power and sets
    isOPStrategy:"1" (rebuilt from the app bundle 2026-10-14). Its entries were
    empty on every captured config, so the exact container shape is unproven and
    handled defensively: an entry may be a bare encoded string or, like the
    weekly one, a {"strategy": [...]} block -- anything fitting neither is
    skipped rather than guessed at. This closes the gap the guard below used to
    have: a daily entry above a newly lowered ceiling no longer slips past it.
    """
    powers = []
    for entry in config.get("outputPowerStrategy") or []:
        strategies = entry.get("strategy") if isinstance(entry, dict) else [entry]
        for s in strategies or []:
            if (p := _trailing_power(s)) is not None:
                powers.append(p)
    return powers


def _check_power_limit_vs_schedule(config: dict, changes: dict) -> None:
    """Refuse a power limit that would leave schedule entries above the ceiling.

    Covers both the weekly and the daily output schedule. The vendor app handles
    this by silently rewriting every schedule entry above the new limit down to
    it. This refuses instead. Two reasons: a schedule the user built is not ours
    to rewrite as a side effect of a different setting, and we have never written
    an output schedule to this cloud -- doing it for the first time inside an
    unrelated call, on a format decoded by inspection, is how schedules get
    corrupted.
    """
    if "powerLimit" not in changes:
        return
    limit = _as_int(changes["powerLimit"])
    if limit is None:
        return
    powers = weekly_schedule_powers(config) + daily_schedule_powers(config)
    over = sorted({p for p in powers if p > limit})
    if over:
        raise EzhiCloudError(
            f"refusing to set the power limit to {limit} W: the output schedule "
            f"still has entries at {', '.join(f'{p} W' for p in over)}. "
            "Lower those in the APsystems app first -- this integration will not "
            "rewrite a schedule as a side effect of a power-limit change"
        )


def _as_int(value: Any) -> int | None:
    """Best-effort int from a cloud field, which is a string more often than not."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _check_soc_window(soc_min: int, soc_max: int) -> None:
    """Refuse an impossible SOC window. This writes real hardware config."""
    if not 0 <= soc_min < soc_max <= 100:
        raise EzhiCloudError(
            f"refusing an implausible SOC window {soc_min}..{soc_max}"
        )


def _check_discharge_protection(config: dict, changes: dict) -> None:
    """Refuse a deep-discharge floor the device would silently clamp.

    The vendor app enforces `dischargeProtection >= socMin + 2`. Both write
    paths that can move either value call this: async_set_system_mode and
    async_set_soc_limit. It used to be only the first, and this docstring
    claimed that was the only way in -- while the shipped SOC Minimum entity
    went through the second and skipped the check entirely. Checked against
    the config that was just re-read, so a socMin changed from the app a
    minute ago still counts.

    Only checks when the caller is actually moving one of the two -- a mode
    switch that merely carries an already-out-of-range pair forward must not
    be blocked by a value it did not set.
    """
    if "dischargeProtection" not in changes and "socMin" not in changes:
        return
    floor = _as_int(changes.get("dischargeProtection", config.get("dischargeProtection")))
    soc_min = _as_int(changes.get("socMin", config.get("socMin")))
    if floor is None or soc_min is None:
        return
    if floor < soc_min + DISCHARGE_PROTECTION_MARGIN:
        raise EzhiCloudError(
            f"discharge protection {floor}% must be at least "
            f"{DISCHARGE_PROTECTION_MARGIN}% above the minimum SOC ({soc_min}%) "
            f"-- use {soc_min + DISCHARGE_PROTECTION_MARGIN}% or higher, or lower "
            "the minimum SOC first"
        )


def wire_str(value: Any) -> str:
    """Format a value the way the cloud expects it: "1"/"0", never "True".

    Public (no leading underscore): select.py's current_option reads the same
    systemMode payload this normalises for writes, and needs to agree with it
    -- a raw `str(2.0)` gives "2.0", not the "2" this produces.
    """
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _is_truthy(value: Any) -> bool:
    """Accept a JSON bool or its string spelling: the cloud sends both.

    Write responses are unverified by the Task 5 live probe (it only checks
    the GET), and every field of the GET payload turned out to be a string --
    that is precisely why wire_str exists. bool("false") is True in plain
    Python, so a naive truthy check would silently count a rejected write as
    a success.
    """
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "null")
    return bool(value)


def _to_int(value: Any, field: str) -> int:
    """Parse a cloud-config field to int.

    int(float(value)), not int(value): the read side (number.py's
    _safe_float) is fine with a value like "100.0", and the write side must
    accept exactly what the read side just displayed -- otherwise editing one
    SOC bound legitimately fails because the *other*, untouched bound came
    back from the cloud as "100.0" and int() alone rejects it outright.

    Wraps a malformed value in EzhiCloudError instead of letting a bare
    ValueError escape: this runs on data read back from the cloud (untrusted),
    not on a value we constructed ourselves, so it belongs with the other
    "the cloud sent something we didn't expect" cases, not the programming-
    error list _http() deliberately leaves unwrapped.
    """
    try:
        return int(float(value))
    except (TypeError, ValueError) as err:
        raise EzhiCloudError(
            f"cloud config field {field!r} is not numeric: {value!r}"
        ) from err


def is_running(on_off_value: Any) -> bool | None:
    """Read the inverted onOff field: "0" means the inverter is running.

    Tolerates the spellings the cloud might use for the same value -- the
    payload types are not verified until the live probe runs, and
    tests/test_cloud.py already disagrees with itself about whether socMin
    (a sibling field of the same GET payload) is a string or an int. Routed
    through wire_str rather than a bare `str(...) == "0"` comparison so a
    bool or float value normalises the same way async_set_on_off's own
    request body does.

    Returns None -- not a guess -- for a value that normalises to neither "0"
    nor "1". A default of False here would report "off" with full confidence
    while the inverter might be running, and an is_state(..., 'off') ->
    turn_on automation would then fire a hardware write on bad information.
    select.py's current_option and number.py's _safe_float already refuse to
    guess the same way for their own unmapped/unparsable values.
    """
    if on_off_value is None:
        return None
    wire = wire_str(on_off_value)
    if wire == "0":
        return True
    if wire == "1":
        return False
    return None


def is_stay_on(stay_on_value: Any) -> bool | None:
    """Read the inverted stayOn field: "0" means Stay on is ENABLED.

    Same inversion as onOff, and just as easy to get backwards. Taken from the
    vendor app, which both reads and writes it that way:
    `stayOnSwitch = (stayOn ?? "1") == "0"` on load and
    `stayOn: stayOnSwitch ? "0" : "1"` on save. The raw value is also visible
    as the `stayOn` attribute of the Control Transport sensor, where "0" looks
    like "off" and is not.

    None for a missing or unmapped value, for the reason is_running gives.
    """
    if stay_on_value is None:
        return None
    wire = wire_str(stay_on_value)
    if wire == "0":
        return True
    if wire == "1":
        return False
    return None


def stay_on_wire(on: bool) -> str:
    """The stayOn value to write: "0" enables Stay on, "1" disables it."""
    return "0" if on else "1"


def _check_stay_on_soc(config: dict, changes: dict) -> None:
    """Refuse to enable Stay on while the minimum SOC is below STAY_ON_MIN_SOC.

    Mirrors the vendor app, which shows "stayOnSocTooLowTip" and keeps the
    switch off in that case. Only turning it ON is checked, and only when this
    write sets stayOn itself: switching it off is never blocked, and a write that
    does not set stayOn (it is no longer carried forward) is not affected.

    socMin comes from the same write if it moves, else from the config that was
    just re-read. A socMin that is missing or not a number skips the check
    rather than guessing -- the device has the final word either way.
    """
    if "stayOn" not in changes or is_stay_on(changes["stayOn"]) is not True:
        return
    soc_min = _as_int(changes.get("socMin", config.get("socMin")))
    if soc_min is None:
        return
    if soc_min < STAY_ON_MIN_SOC:
        raise EzhiCloudError(
            f"Stay on needs a minimum SOC of at least {STAY_ON_MIN_SOC}% "
            f"(currently {soc_min}%) -- raise the minimum SOC first, as the "
            "vendor app requires"
        )


# --- the control coordinator's poll cycle -----------------------------------
# Home Assistant's coordinator class lives in __init__.py and cannot be
# imported by the tests (they run without homeassistant installed), so the
# whole poll policy sits here as a plain function and the coordinator body is
# one line. Duck-typed on async_get_output_data rather than isinstance: the
# cloud API simply does not have the method, and this module must not import
# ble_api (ble_api imports from here).

async def poll_control_data(api: Any) -> dict:
    """One poll of the control API: the config, plus outputData and deviceInfo
    where the transport has them.

    The result is the coordinator's data: {"config": <systemMode payload>,
    "output": <outputData payload or {}>, "device": <deviceInfo payload or {}>,
    "extras": {<identifier>: <payload>}}. Every part but the config is empty
    where the transport has no such read (all of them on cloud, "extras" on
    Bluetooth) or where the read failed -- empty, never guessed, because the
    sensors built on them go unavailable on empty and would otherwise show
    stale hardware values as live.

    A config failure still fails the whole poll (unchanged contract; the
    coordinator turns it into UpdateFailed). A failure of only an extra read is
    logged and degraded instead: the extra sensors must never cost the control
    entities their availability.

    Cost: on BLE this is three round trips per cycle instead of two, roughly
    +0.3-1.5 s per poll. Accepted because deviceInfo is small and the poll is
    60 s. If that ever bites, throttle deviceInfo (it carries RSSI and firmware
    strings -- nothing that needs per-cycle freshness) rather than dropping it.
    """
    # A transport that can do the whole cycle in one round of requests does it,
    # and adds the six diagnostic reads for free while it is there. Only MQTT
    # can: its replies are correlated by corr_id, so any number of requests may
    # be open at once. Bluetooth is a serial link and keeps the sequential path
    # below -- a gather there would push nine requests into one wire.
    #
    # This is also what keeps the first refresh inside its 20 s budget
    # (__init__.py, asyncio.timeout(20)): nine sequential reads at the measured
    # 5.05 s each would not fit in it. In one gather the cycle costs one
    # firmware tick.
    poll_all = getattr(api, "async_poll_all", None)
    if poll_all is not None:
        return await poll_all()

    config = await api.async_get_config()
    output: dict = {}
    read_output = getattr(api, "async_get_output_data", None)
    if read_output is not None:
        try:
            output = await read_output()
        except EzhiCloudError as err:
            _LOGGER.warning(
                "EZHI outputData poll failed; the BLE output sensors go "
                "unavailable until the next successful poll: %s", err,
            )
    device: dict = {}
    read_device = getattr(api, "async_get_device_info", None)
    if read_device is not None:
        try:
            device = await read_device()
        except EzhiCloudError as err:
            _LOGGER.warning(
                "EZHI deviceInfo poll failed; the link-health sensors go "
                "unavailable until the next successful poll: %s", err,
            )
    # extras is empty on every transport that took this path, and that is the
    # point: reading the six diagnostic identifiers serially is exactly what
    # must not happen on a serial link. Both paths return the same shape so no
    # consumer has to know which one ran.
    return {"config": config, "output": output, "device": device, "extras": {}}


def control_config(data: Any) -> dict:
    """The systemMode payload out of a control-coordinator poll result.

    Tolerates None (before the first refresh) and partial shapes; every
    consumer calls .get() on the result and must never crash on "no data yet".
    """
    return (data or {}).get("config") or {}


def control_output(data: Any) -> dict:
    """The BLE outputData payload out of a poll result -- {} on the cloud
    transport, {} until the first successful BLE read."""
    return (data or {}).get("output") or {}


def control_device(data: Any) -> dict:
    """The BLE deviceInfo payload out of a poll result -- {} on the cloud
    transport, {} until the first successful BLE read."""
    return (data or {}).get("device") or {}


def control_extras(data: Any) -> dict:
    """The {identifier: payload} map of the diagnostic reads out of a poll
    result.

    {} on every transport that has no async_poll_all (Bluetooth, cloud), and
    an identifier is missing from it whenever its own read failed this cycle --
    which is how the entities built on it go unavailable rather than stale.
    """
    return (data or {}).get("extras") or {}


def build_system_mode_params(config: dict, **changes: Any) -> dict[str, str]:
    """Read-modify-write: carry the current config forward, override `changes`.

    `config` is the payload of a systemMode GET. Raises rather than defaulting a
    required field that's missing — a wrong guess here would reconfigure real
    hardware. Also raises on an unknown field name in `changes`, e.g. a typo,
    which would otherwise sail through as a silent no-op.

    The SYSTEM_MODE_OPTIONAL_KEYS travel along too when the config has
    them, but their absence is never an error: see the module comment above
    SYSTEM_MODE_KEYS for why both required-and-strict and optional-and-best-
    effort are correct for the same unresolved merge-vs-replace question.
    """
    known_fields = (set(SYSTEM_MODE_KEYS) | set(SYSTEM_MODE_OPTIONAL_KEYS)
                    | set(SYSTEM_MODE_SETTABLE_KEYS))
    unknown = set(changes) - known_fields
    if unknown:
        raise EzhiCloudError(f"unknown systemMode field(s) {sorted(unknown)}")
    # Here rather than beside _check_discharge_protection in each transport:
    # every transport builds its payload through this function from a freshly
    # re-read config, so this is the one place all three pass through.
    _check_stay_on_soc(config, changes)

    params = {
        key: wire_str(config[key])
        for key in SYSTEM_MODE_KEYS
        if config.get(key) is not None
    }
    params.update({
        key: wire_str(config[key])
        for key in SYSTEM_MODE_OPTIONAL_KEYS
        if config.get(key) is not None
    })
    params.update({key: wire_str(value) for key, value in changes.items()})

    missing = [key for key in SYSTEM_MODE_KEYS if key not in params]
    if missing:
        raise EzhiCloudError(
            f"cannot build a systemMode payload, the cloud config is missing "
            f"{missing} — refusing to write a partial configuration"
        )
    return params


async def _http_request(
    session: Any,
    timeout: int,
    method: str,
    url: str,
    *,
    params: dict | None = None,
    data: dict | None = None,
    headers: dict[str, str],
) -> tuple[int, dict]:
    """One HTTP round trip: timeout, transport-error wrapping, tolerant parse.

    The token endpoint, the API endpoints and the login all go through here.
    They used to carry their own copies of this error handling, and a fix
    applied to one copy but not the other cost us two separate bugs. Module
    level rather than a method because login runs before there is a client.
    """
    try:
        async with asyncio.timeout(timeout):
            response = await session.request(
                method, url, params=params, data=data, headers=headers,
            )
            # A non-JSON body (e.g. an HTML error page from a gateway/WAF,
            # common on 401/403/502) must not stop the caller from seeing
            # the HTTP status.
            try:
                body = await response.json(content_type=None)
            except ValueError:
                body = {}
            return response.status, body
    except EzhiCloudError:
        raise
    except (TypeError, AttributeError, NameError, KeyError, IndexError):
        raise                      # our bug, not the network's
    except TimeoutError as err:
        raise EzhiCloudError(
            f"the EZHI cloud did not respond within {timeout}s "
            f"({method} {url}): {err!r}"
        ) from err
    except Exception as err:
        # Everything else coming out of session.request/response.json is a
        # transport failure by definition -- we cannot import aiohttp here to
        # catch its ClientError family by name, so this catches broadly and
        # re-wraps. The URL is included so a token-endpoint failure and an
        # API-endpoint failure don't read identically in the HA log.
        raise EzhiCloudError(
            f"transport failure talking to the EZHI cloud ({method} {url}): {err!r}"
        ) from err


# --- login ------------------------------------------------------------------
#
# The app does not send the password in the clear. Per login it draws a random
# AES-256 key and IV, RSA-wraps both under a public key baked into the APK, and
# sends the credentials AES-CBC encrypted. Reproduced from S0/c.java; the odd
# parts are faithful to the app and not cleanups waiting to happen:
#
#   * the AES key is the *hex text* of 16 random bytes (32 chars -> AES-256),
#     not the bytes themselves; the IV is a 16-digit decimal string
#   * padding is manual zero-fill, and on an exact block multiple the app adds
#     a whole extra block of zeros. PKCS7 here would be rejected.
#
# A wrong reproduction of either fails as "wrong password", so both are pinned
# by tests against fixed key/IV vectors.


def _aes_hex(plain: str, key: str, iv: str) -> str:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    raw = plain.encode()
    raw += b"\0" * (16 - len(raw) % 16)
    encryptor = Cipher(algorithms.AES(key.encode()), modes.CBC(iv.encode())).encryptor()
    return (encryptor.update(raw) + encryptor.finalize()).hex()


def _rsa_b64(text: str) -> str:
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    public_key = serialization.load_der_public_key(
        base64.b64decode(LOGIN_PUBLIC_KEY_DER_B64)
    )
    return base64.b64encode(
        public_key.encrypt(text.encode(), padding.PKCS1v15())
    ).decode()


def build_login_params(
    username: str, password: str, *, key: str | None = None, iv: str | None = None,
) -> dict[str, str]:
    """The form body for loginEncrypt.

    key/iv are injectable so the crypto can be tested against fixed vectors;
    production always draws them fresh.
    """
    import os
    import secrets

    if key is None:
        key = os.urandom(16).hex()                       # 32 chars -> AES-256
    if iv is None:
        iv = f"{secrets.randbelow(10 ** 16):016d}"       # 16 chars -> CBC IV
    return {
        "app_id": LOGIN_APP_ID,
        "app_secret": LOGIN_APP_SECRET,
        "key": _rsa_b64(key),
        "version": _rsa_b64(iv),
        "username": _aes_hex(username, key, iv),
        "password": _aes_hex(password, key, iv),
    }


async def async_login(
    session: Any,
    username: str,
    password: str,
    language: str = "en",
    timeout: int = 15,
) -> dict[str, str]:
    """Trade EMA account credentials for a token pair.

    Returns ``{"access_token": ..., "refresh_token": ...}``. The refresh_token
    does not rotate, so this only has to succeed once -- but doing it here
    rather than telling the user to run an HTTPS proxy is the difference
    between a setup a person can complete and one they cannot.

    The password is used to build the request and is never stored or logged.
    """
    status, body = await _http_request(
        session,
        timeout,
        "POST",
        LOGIN_URL,
        data={**build_login_params(username, password), "language": language},
        headers={"Accept-Language": language},
    )

    if status != 200:
        # 5xx/429 is the cloud being unwell, not a bad password. Saying
        # "wrong credentials" here would send the user to change a password
        # that was fine.
        raise EzhiCloudError(f"loginEncrypt -> HTTP {status}")

    code = body.get("code")
    if code != 0:
        raise EzhiCloudAuthError(
            f"login rejected by the EZHI cloud (code={code}): "
            f"{body.get('message') or 'check the username -- the account username, '
                                     'not the e-mail address -- and the password'}"
        )

    data = body.get("data") or {}
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    if not access_token or not refresh_token:
        raise EzhiCloudAuthError(
            "login succeeded but the response carried no token pair"
        )
    _LOGGER.debug("EZHI cloud: login succeeded, token pair obtained")
    return {"access_token": access_token, "refresh_token": refresh_token}


class EzhiCloudApi:
    """Authenticated client for the EMA cloud control endpoints."""

    def __init__(
        self,
        session: Any,
        device_id: str,
        access_token: str,
        refresh_token: str,
        language: str = "en",
        timeout: int = 15,
        username: str = "",
        password: str = "",
        on_tokens: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        self._session = session
        self._device_id = device_id
        # The account behind the tokens, when the user gave one. The
        # refresh_token lives seven days server-side and refreshToken does not
        # extend it; with an account stored, its death costs a login instead of
        # a reauth dialog -- which is exactly what the vendor app does.
        self._username = username
        self._password = password
        # Told the new pair after such a login, so the caller can persist it.
        self._on_tokens = on_tokens
        # Bootstrap bearer from the capture. refreshToken accepts an expired one,
        # which is the only reason a single capture keeps working forever.
        self._token = access_token
        self._refresh_token = refresh_token
        self._language = language
        self._timeout = timeout
        self._token_expires = 0.0  # forces a refresh on the first call
        self._lock = asyncio.Lock()
        # Separate from the token lock, and held across a whole read-modify-
        # write. Both write paths GET the config, change a field and POST the
        # result; two of them interleaving means the second POST carries the
        # first one's pre-change read, and both report success. Setting SOC
        # minimum and maximum in quick succession is enough to hit it.
        self._write_lock = asyncio.Lock()

    # --- HTTP plumbing ------------------------------------------------------

    async def _http(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        data: dict | None = None,
        headers: dict[str, str],
    ) -> tuple[int, dict]:
        return await _http_request(
            self._session, self._timeout, method, url,
            params=params, data=data, headers=headers,
        )

    # --- token handling ---------------------------------------------------

    async def _fetch_access_token(self) -> None:
        """Exchange the refresh_token for a new access_token.

        The refresh_token does not rotate, so it is never overwritten here.
        """
        status, body = await self._http(
            "POST",
            TOKEN_URL,
            data={"refresh_token": self._refresh_token,
                  "language": self._language},
            headers={"Authorization": f"Bearer {self._token}",
                     "Accept-Language": self._language},
        )

        code = body.get("code")
        if status in (401, 403) or code in AUTH_ERROR_CODES:
            if self._username and self._password:
                await self._login_again()
                return
            raise EzhiCloudAuthError(
                f"refreshToken rejected (HTTP {status}, code {code}): the stored "
                "refresh_token is no longer valid — log in again or capture a "
                "new pair from the app"
            )
        if status != 200:
            # 5xx/429 means the cloud is unwell, not that our credentials are.
            # Escalating here would stop HA polling and send the user on a
            # pointless token re-capture that cannot fix anything.
            raise EzhiCloudError(f"refreshToken -> HTTP {status}")
        if code != 0:
            raise EzhiCloudError(
                f"refreshToken failed: code={code} msg={body.get('message')}"
            )

        token = (body.get("data") or {}).get("access_token")
        if not token:
            raise EzhiCloudAuthError("refreshToken returned no access_token")

        self._token = token
        self._token_expires = time.monotonic() + TOKEN_REFRESH_AFTER_SECONDS
        _LOGGER.debug("EZHI cloud: access token refreshed")

    async def _login_again(self) -> None:
        """Replace the dead token pair with a fresh one from the stored account.

        A rejected login propagates as EzhiCloudAuthError (the password has
        changed -- nothing here can fix that); a sick cloud stays a retryable
        EzhiCloudError, both straight out of async_login.
        """
        tokens = await async_login(
            self._session, self._username, self._password,
            self._language, self._timeout,
        )
        self._token = tokens["access_token"]
        self._refresh_token = tokens["refresh_token"]
        self._token_expires = time.monotonic() + TOKEN_REFRESH_AFTER_SECONDS
        _LOGGER.info(
            "EZHI cloud: the refresh token had expired; logged in again with "
            "the stored account"
        )
        if self._on_tokens is not None:
            self._on_tokens(tokens)

    async def _ensure_token(self) -> None:
        if time.monotonic() < self._token_expires:
            return
        async with self._lock:
            # Another task may have refreshed while we waited for the lock.
            if time.monotonic() < self._token_expires:
                return
            await self._fetch_access_token()

    # --- request plumbing -------------------------------------------------

    async def _send_once(
        self, method: str, path: str, params: dict | None, data: dict | None,
        token: str,
    ) -> tuple[int, dict]:
        # Takes the bearer token as an explicit parameter rather than reading
        # self._token: the caller (_call) decides which token a given attempt
        # uses. That keeps the "first attempt uses the pre-refresh token,
        # the retry uses the fresh one" invariant structural instead of
        # relying on nothing suspending between the two reads of self._token.
        url = f"{API_URL}/{path.lstrip('/')}"
        return await self._http(
            method,
            url,
            params=params,
            data=data,
            headers={"Authorization": f"Bearer {token}",
                     "Accept-Language": self._language},
        )

    async def _call(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        data: dict | None = None,
    ) -> dict:
        """One authenticated call. A 401 buys exactly one refresh + retry."""
        # ponytail: worst case here is ~4x self._timeout (ensure_token, first
        # send, ensure_token again, retry send) with no wrapping deadline.
        # HA's DataUpdateCoordinator won't start an overlapping refresh, so
        # this can't compound -- add a wrapping deadline only if it ever does.
        await self._ensure_token()
        token_used = self._token
        status, body = await self._send_once(method, path, params, data, token_used)

        if status == 401:
            # ponytail: this capture-then-invalidate dance is untested -- no
            # dedicated test drives two concurrent callers into a 401 at the
            # same time. Left uncovered deliberately: the failure mode if it
            # regressed is a couple of wasted refresh calls, not a loop or a
            # correctness bug, and building the interleaving needed to hit
            # this window on purpose wasn't judged worth the ceremony.
            async with self._lock:
                # Only invalidate if nobody else refreshed while we waited --
                # otherwise a concurrent caller's fresh token gets discarded.
                if self._token == token_used:
                    self._token_expires = 0.0
            await self._ensure_token()
            # The retry must use the freshly refreshed token, not the one
            # captured above -- reusing token_used here would defeat the
            # refresh that was just forced.
            status, body = await self._send_once(method, path, params, data, self._token)

        if status == 401:
            raise EzhiCloudAuthError(
                f"{method} {path} -> HTTP 401 even with a freshly refreshed "
                "token; the stored credentials are no longer accepted"
            )

        if status != 200:
            raise EzhiCloudError(f"{method} {path} -> HTTP {status}")

        code = body.get("code")
        if code == DEVICE_OFFLINE_CODE:
            raise EzhiCloudOfflineError(
                f"{method} {path} -> the inverter is offline (code {code})"
            )
        if code in AUTH_ERROR_CODES:
            raise EzhiCloudAuthError(f"{method} {path} -> auth code {code}")
        if code != 0:
            raise EzhiCloudError(
                f"{method} {path} -> code={code} msg={body.get('message')}"
            )

        return body.get("data") or {}

    # --- public API -------------------------------------------------------

    async def async_get_config(self) -> dict:
        """The full controllable config.

        One GET covers everything v1 needs: onOff, systemMode, EPS, ECO,
        socMin, socMax. There is a separate socLimit GET, but it is a subset.
        """
        return await self._call(
            "GET",
            "remote/ezInverter/systemMode",
            params={"deviceId": self._device_id, "type": "EZHI",
                    "language": self._language},
        )

    async def async_set_on_off(self, on: bool) -> None:
        """Turn the inverter on or off, over the generic setRemote channel.

        The wire format is inverted: status=0 is ON, status=1 is OFF.

        Not the dedicated remote/ezInverter/onOff/{deviceId} endpoint: that
        one answers code 4001 ("parameter wrong") in both directions and never
        reaches the device -- measured 2026-08-08 against live hardware. The
        working route is the same identifier over remote/common/setRemote,
        verified the same evening: status "1" answered code 0 AND really
        powered the inverter down (ping dead 21:40:33, battery-button
        recovery); status "0" answered code 0 as well. See
        docs/ezhi-onoff-mqtt-session-2026-08-08.md (in the HA config repo).

        No flag/reason evaluation, on purpose: setRemote answers code 0 with
        flag 0 on a measured success, exactly like btOnOff, so flag is not a
        success bit on this route. `_call` raising on a non-zero body code is
        the real reject signal. The old endpoint's reason:1 offline diagnosis
        went away with the endpoint; an offline device still surfaces as
        EzhiCloudOfflineError through _call's code-1001 branch.

        Turning ON only works while the inverter still answers over MQTT. Once it
        is really powered down the cloud cannot wake it — that needs PV/DC input
        or a 3 s press on the battery button. Verified 2026-07-31.
        """
        await self.async_set_remote("onOff", {"status": "0" if on else "1"})

    async def async_set_system_mode(self, **changes: Any) -> None:
        """Write systemMode, carrying every untouched field forward.

        Reads the current config first rather than trusting a cached one: a
        poll can be up to a minute old, and writing a stale EPS/ECO back would
        undo a change made from the vendor app in the meantime.
        """
        async with self._write_lock:
            config = await self.async_get_config()
            _check_discharge_protection(config, changes)
            _check_power_limit_vs_schedule(config, changes)
            params = build_system_mode_params(config, **changes)
            data = await self._call(
                "POST",
                "remote/ezInverter/systemMode",
                data={
                    "deviceId": self._device_id,
                    "type": "EZHI",
                    "identifierType": "1",
                    "maxPowerFlag": "0",
                    "language": self._language,
                    "params": json.dumps(params),
                },
            )
        if not _is_truthy(data.get("flag")):
            raise EzhiCloudError(f"the inverter rejected systemMode={params}: {data}")

    async def async_set_backup_power(self, on: bool) -> None:
        """Turn EPS (backup / emergency power) on or off.

        Enabling backup also clears ECO in the same write: the firmware treats
        them as mutually exclusive, so sending EPS alone would leave the pair
        in a state the device rejects or silently corrects. Disabling backup
        does NOT set ECO -- off is off, not "switch to the other one".

        The vendor app only exposes this in modes 1, 2 and 5, but the write
        does land in Local mode (4) too: measured 2026-08-01, EPS went 1 -> 0
        -> 1 from Home Assistant while the device stayed in mode 4, with no
        change to any other config field. The app hiding the switch is a UI
        decision, not an API restriction.
        """
        changes = {"EPS": "1", "ECO": "0"} if on else {"EPS": "0"}
        await self.async_set_system_mode(**changes)

    async def async_set_eco(self, on: bool) -> None:
        """Turn ECO mode on or off, clearing EPS when enabling it.

        Mirror image of async_set_backup_power -- see there for why the pair
        travels together.
        """
        changes = {"ECO": "1", "EPS": "0"} if on else {"ECO": "0"}
        await self.async_set_system_mode(**changes)

    async def async_set_high_power(self, enable: bool) -> None:
        """Switch the output ceiling between 800 W and 1200 W.

        This is the app's "high power mode", which is not a mode at all -- just
        these two values of powerLimit. Enabling it carries the app's own
        disclaimer: 1200 W "may cause the device output to exceed regulatory
        limits for grid connection", with the legal risk on the operator. The
        acknowledgement gate lives in the service handler, not here, so any
        other caller has to make that decision explicitly too.

        Lowering back to 800 W is refused while the weekly schedule still has
        entries above it -- see _check_power_limit_vs_schedule.
        """
        await self.async_set_system_mode(
            powerLimit=HIGH_POWER_LIMIT if enable else STANDARD_POWER_LIMIT
        )

    async def async_set_soc_limit(
        self, soc_min: int | None = None, soc_max: int | None = None
    ) -> None:
        """Write the SOC bounds. The endpoint takes them as a pair.

        Re-reads the current config rather than trusting a cached one: a poll
        can be up to a minute old, and writing a stale bound back would undo a
        change made from the vendor app in the meantime -- the same freshness
        rule async_set_system_mode already applies to systemMode/EPS/ECO/
        userSetPower. The re-read is unconditional, because the discharge
        protection check needs the current floor even when the caller supplied
        both bounds.
        """
        # What the caller is actually moving, as opposed to what the payload
        # carries: this endpoint always sends both bounds, but a bound that is
        # only being carried forward must not trip a guard it did not move.
        requested = {
            key: value
            for key, value in (("socMin", soc_min), ("socMax", soc_max))
            if value is not None
        }
        if soc_min is not None and soc_max is not None:
            # The caller already gave us everything needed to judge the window,
            # so an impossible one is refused without touching the network.
            _check_soc_window(_to_int(soc_min, "socMin"), _to_int(soc_max, "socMax"))
        async with self._write_lock:
            config = await self.async_get_config()
            if soc_min is None:
                soc_min = config.get("socMin")
            if soc_max is None:
                soc_max = config.get("socMax")
            if soc_min is None or soc_max is None:
                raise EzhiCloudError(
                    "cannot build a socLimit payload, the cloud config is missing "
                    "socMin/socMax -- refusing to write a partial configuration"
                )
            soc_min = _to_int(soc_min, "socMin")
            soc_max = _to_int(soc_max, "socMax")
            _check_soc_window(soc_min, soc_max)
            # Same rule as on the systemMode path. Raising socMin above
            # dischargeProtection - 2 is refused here too, otherwise the shipped
            # SOC Minimum entity would be a way around the guard.
            _check_discharge_protection(config, requested)
            data = await self._call(
                "POST",
                "remote/ezInverter/socLimit",
                data={
                    "deviceId": self._device_id,
                    "type": "EZHI",
                    "language": self._language,
                    "socMin": str(soc_min),
                    "socMax": str(soc_max),
                },
            )
        if not _is_truthy(data.get("flag")):
            raise EzhiCloudError(
                f"the inverter rejected socLimit {soc_min}..{soc_max}: {data}"
            )

    async def async_clear_alarm(self, code: str) -> None:
        """Acknowledge one pending alarm by its getAlarm field name (e.g. "VRP").

        The vendor app's clearAlarmInfo: POST remote/ezInverter/clearAlarm with
        params {<alarmParam>: "1"}. alarmParam is the per-alarm key the app
        reads from data.alarmList[]; the getAlarm/si field name is used as that
        key -- the same token the alarm entities and the local si read use.
        Reconstructed from the app bundle 2026-10-14; the reconstructed success
        is {code: 0, data: {flag: true}}. _call raises on any non-zero body
        code, which is the reject signal -- and, as everywhere on this hardware,
        a code-0 reply says the device parsed the command, not that an alarm was
        actually latched and then cleared.

        The envelope is the setParam base form {deviceId, type, params}, here
        deliberately WITHOUT the identifierType/maxPowerFlag that systemMode
        carries. Flag-checked like its remote/ezInverter siblings
        (async_set_system_mode, async_set_soc_limit), NOT like async_set_remote:
        that one skips the flag because its own endpoint (remote/common/
        setRemote) was live-measured answering code 0 with flag 0 on success,
        which is not this endpoint. The reconstructed clearAlarm success is
        {code: 0, data: {flag: true}}, so a code-0 reply with a false flag is a
        reject and must raise.
        """
        data = await self._call(
            "POST",
            "remote/ezInverter/clearAlarm",
            data={
                "deviceId": self._device_id,
                "type": "EZHI",
                "language": self._language,
                "params": json.dumps({code: "1"}),
            },
        )
        if not _is_truthy(data.get("flag")):
            raise EzhiCloudError(f"the inverter rejected clearAlarm {code!r}: {data}")

    async def async_set_remote(self, identifier: str, params: dict) -> dict:
        """The vendor's generic control channel, POST remote/common/setRemote.

        Deliberately thin: the identifier space behind this endpoint includes
        `reset` and `clearWifi`, so this method does not try to be a friendly
        wrapper around any of them. Two callers in this integration: the
        Bluetooth wake path (`btOnOff`) and async_set_on_off (`onOff`, since
        the dedicated onOff endpoint died with code 4001 -- see there).

        No flag check, unlike the systemMode and socLimit writers. `btOnOff`
        answers code 0 with flag 0 and switches the radio on regardless
        (measured 2026-08-05, both edges, device advertising right after);
        reading flag as the success bit here would turn a working wake into an
        error. `_call` still raises on a non-zero code, which is what actually
        signals a rejected command on this endpoint.
        """
        return await self._call(
            "POST",
            "remote/common/setRemote",
            data={
                "deviceId": self._device_id,
                "type": "EZHI",
                "language": self._language,
                "identifier": identifier,
                "params": json.dumps(params),
            },
        )
