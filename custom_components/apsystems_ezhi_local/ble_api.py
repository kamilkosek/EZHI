"""The cloud API's surface, spoken over Bluetooth.

Same method names on purpose: entities and coordinator call
coordinator.api.async_set_*, so the two transports are drop-in replacements for
each other and nothing above has to know which one is active.

The validation is imported from cloud.py rather than repeated. The SOC window,
the discharge-protection floor and the power-limit-versus-schedule rule are
properties of the inverter, not of the wire it is reached over -- a copy here
would drift, and the copy that drifted would be the one guarding real hardware.
Two of those helpers are private to cloud.py; importing them inside the same
integration is the lesser evil against duplicating them.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from . import ble_protocol
from .ble_link import EzhiBleError
from .cloud import (
    HIGH_POWER_LIMIT,
    STANDARD_POWER_LIMIT,
    _check_discharge_protection,
    _check_power_limit_vs_schedule,
    _check_soc_window,
    _to_int,
    build_system_mode_params,
    control_device,
    control_output,
)

_LOGGER = logging.getLogger(__name__)

# The app's own message ids. They are echoed back in the reply, so keeping them
# makes a capture of this integration read like a capture of the app.
MSG_ID_SYSTEM_MODE_GET = "33"


# --- the outputData sensors --------------------------------------------------
# (Named "BLE-only" until 2026-08-11, when a `get outputData` over MQTT turned
# out to be answered the same way. The table lives here for historical reasons
# and because ble_api.py is already the HA-free home for field tables; the
# sensors themselves are created on both local transports, see sensor.py.)
# Which outputData fields become sensors, and how they present. Lives here and
# not in sensor.py so the table and its parsing are testable without Home
# Assistant; sensor.py maps the plain strings onto its enums (the string
# values ARE the enum values). unit/device_class/state_class come from the
# 2026-08-08 empirics against the real device
# (docs/ezhi-onoff-mqtt-session-2026-08-08.md).
#
# Two kinds of field live in this table, and the difference is the point.
#
# Measured: unit, device_class and state_class are filled in, because what the
# field means was established against the real device. A sensor built on a
# guess reads as truth, so nothing gets a unit on a hunch.
#
# Raw: the field is exposed under its wire name (batCT is called "batCT") with
# none of the three set. The meaning is exactly what is not known, and a name
# like "Battery Cycles" would be a guess wearing the clothes of a fact -- while
# "batCT" claims nothing at all. Diagnostic, and off by default: nobody should
# silently gain ten cryptic entities. Work one out, and it moves up into the
# measured half. (Decision 2026-08-11; before that these were left out
# entirely and reachable only through the ble_raw_get diagnostic service.)

@dataclass(frozen=True)
class OutputField:
    key: str           # field name in the outputData reply
    uid: str           # unique-id suffix (EzhiCloudEntity convention)
    name: str          # display name; HA prefixes the device name
    # None on a raw field: each of these three IS a claim about meaning.
    unit: str | None = None            # native unit of measurement
    device_class: str | None = None    # SensorDeviceClass value
    state_class: str | None = None     # SensorStateClass value
    diagnostic: bool = False           # EntityCategory.DIAGNOSTIC
    enabled: bool = True               # entity_registry_enabled_default


OUTPUT_SENSOR_FIELDS: tuple[OutputField, ...] = (
    # DC battery -- the local HTTP API only has the power (batP).
    OutputField("batV", "ble_battery_voltage", "Battery Voltage",
                "V", "voltage", "measurement"),
    # Signed, taken raw (sample: -0.4 A while lightly charging). Which sign
    # means charge and which discharge is NOT verified -- do not flip it here;
    # flipping would bake a guess into recorded history.
    OutputField("batC", "ble_battery_current", "Battery Current",
                "A", "current", "measurement"),
    # Per-string PV -- the local API only has the summed pvP. No pv3P: the
    # reply reports power for strings 1 and 2 only. All strings stay exposed
    # for the community integration; an install with a dark string reads 0
    # there (a real value, not "missing") and can hide it at the dashboard --
    # that is install-specific and deliberately not baked in here.
    OutputField("pv1V", "ble_pv1_voltage", "PV1 Voltage",
                "V", "voltage", "measurement"),
    OutputField("pv1C", "ble_pv1_current", "PV1 Current",
                "A", "current", "measurement"),
    OutputField("pv1P", "ble_pv1_power", "PV1 Power",
                "W", "power", "measurement"),
    OutputField("pv2V", "ble_pv2_voltage", "PV2 Voltage",
                "V", "voltage", "measurement"),
    OutputField("pv2C", "ble_pv2_current", "PV2 Current",
                "A", "current", "measurement"),
    OutputField("pv2P", "ble_pv2_power", "PV2 Power",
                "W", "power", "measurement"),
    OutputField("pv3V", "ble_pv3_voltage", "PV3 Voltage",
                "V", "voltage", "measurement"),
    OutputField("pv3C", "ble_pv3_current", "PV3 Current",
                "A", "current", "measurement"),
    # Two more temperatures beside the local API's devTemp.
    OutputField("devTemp2", "ble_device_temperature_2", "Device Temperature 2",
                "°C", "temperature", "measurement"),
    OutputField("devTemp3", "ble_device_temperature_3", "Device Temperature 3",
                "°C", "temperature", "measurement"),
    # Grid quality (sample: 233.3 V / 50.0 Hz).
    OutputField("ogV", "ble_grid_voltage", "Grid Voltage",
                "V", "voltage", "measurement"),
    OutputField("gF", "ble_grid_frequency", "Grid Frequency",
                "Hz", "frequency", "measurement"),
    # Lifetime energy per string. 0.0 is a real value (a dark string), and
    # total_increasing handles it as such.
    OutputField("pv1TE", "ble_pv1_total_energy", "PV1 Total Energy",
                "kWh", "energy", "total_increasing"),
    OutputField("pv2TE", "ble_pv2_total_energy", "PV2 Total Energy",
                "kWh", "energy", "total_increasing"),
    OutputField("pv3TE", "ble_pv3_total_energy", "PV3 Total Energy",
                "kWh", "energy", "total_increasing"),
    # The off-grid branch had only its power (ofgP) until now. These two are
    # the exact counterparts of ogV and batC, both sensors already.
    # Sample 2026-08-11: 232.1 V / 0.2 A.
    OutputField("ofgV", "ble_off_grid_voltage", "Off-Grid Voltage",
                "V", "voltage", "measurement"),
    OutputField("ofgC", "ble_off_grid_current", "Off-Grid Current",
                "A", "current", "measurement"),
    # Seconds since the device last restarted -- measured, not assumed: two
    # reads 75 s of wall clock apart differed by exactly 75 (94801 -> 94876,
    # 2026-08-11). It is the only way to notice an EZHI reboot at all; the
    # device has no other tell, and a restart is what strands the integration.
    #
    # Deliberately NOT total_increasing, even though it counts up: the value
    # drops to 0 on restart, and that drop is the entire signal. Long-term
    # statistics would read the drop as a counter wrap, add the pre-restart
    # total on top, and hide exactly the event worth seeing.
    OutputField("rTime", "ble_uptime", "Uptime",
                "s", "duration", "measurement"),

    # --- raw fields: named after the wire, because the meaning is unmeasured --
    # Values in the comments are 2026-08-11 samples, for whoever picks up the
    # thread. Promote a field upward once its meaning is established.
    OutputField("batCT", "raw_batct", "batCT",            # 234, constant over 75 s
                diagnostic=True, enabled=False),
    OutputField("cMode", "raw_cmode", "cMode",            # 7; offset 26 in pcsOriginalData
                diagnostic=True, enabled=False),
    OutputField("rS", "raw_rs", "rS",                     # 1001
                diagnostic=True, enabled=False),
    OutputField("mode", "raw_mode", "mode",               # 4 -- not systemMode
                diagnostic=True, enabled=False),
    OutputField("reUpdate", "raw_reupdate", "reUpdate",   # 0
                diagnostic=True, enabled=False),
    # metL1-3/metDC read 0 here, on an install with no meter wired. Whether
    # they are per-phase meter readings is a guess, which is why they carry
    # neither a unit nor a name that says so.
    OutputField("metL1", "raw_metl1", "metL1",
                diagnostic=True, enabled=False),
    OutputField("metL2", "raw_metl2", "metL2",
                diagnostic=True, enabled=False),
    OutputField("metL3", "raw_metl3", "metL3",
                diagnostic=True, enabled=False),
    OutputField("metDC", "raw_metdc", "metDC",
                diagnostic=True, enabled=False),
    # Free heap, in whatever unit the firmware counts. Samples ranged
    # 43992-50328 inside one minute, so a single reading says nothing -- a
    # falling trend across days would say "leak".
    #
    # The one raw field that is ON by default (2026-08-11). It is the only
    # value in the whole diagnostic set that moves, which makes it the early
    # warning for a firmware memory leak -- and a leak is the kind of failure
    # nobody goes looking for until the device has already stopped answering.
    # deviceInfo carries the same field and deliberately does NOT get a table
    # entry for it in device_fields.py: two entities of one name on one device
    # is update damage, and HA would suffix one of them _2.
    OutputField("freeRam", "raw_freeram", "freeRam",
                diagnostic=True, enabled=True),
)


# Fields read from the raw pvOriginalData frame that rides in the same outputData
# reply. The JSON rounds these two currents to 0.1 A, the frame carries 0.01 A --
# at a resting battery current of -0.4 A that is the difference between 25 % error
# and 2.5 %. Only these two: every other decoded field is as coarse in the frame
# as in the JSON, and reading it there would add parsing and nothing else.
# Recipe from the 2026-08-12 decode (docs/ezhi-pcsoriginaldata-samples.md): batC
# matched 42 of 42 samples with intercept 0, the CRC 84 of 84 frames.
#   key: (offset, length, signed, scale), little-endian
FRAME_FIELDS: dict[str, tuple[int, int, bool, float]] = {
    "batC": (39, 2, True, -0.01),   # sign flipped to match the JSON's convention
    "ofgC": (45, 1, False, 0.01),
}
FRAME_LENGTH = 95


def crc16_xmodem(data: bytes) -> int:
    """CRC-16/XMODEM: poly 0x1021, init 0, no reflection, no final XOR."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return crc


def frame_value(output: Any, key: str) -> float | None:
    """`key` from the pvOriginalData frame, or None if the frame does not check out.

    The frame is used only when its CRC-16/XMODEM over bytes [2:91] matches the
    little-endian trailer at [91:93]. Anything else -- no frame, not hex, wrong
    length, a flipped bit on the radio -- is None, and output_value falls back to
    the JSON field. A bad frame must never outrank a good JSON value.
    """
    spec = FRAME_FIELDS.get(key)
    raw = (output or {}).get("pvOriginalData")
    if spec is None or not isinstance(raw, str):
        return None
    try:
        frame = bytes.fromhex(raw)
    except ValueError:
        return None
    if len(frame) != FRAME_LENGTH or crc16_xmodem(frame[2:91]) != int.from_bytes(
            frame[91:93], "little"):
        return None
    offset, length, signed, scale = spec
    value = int.from_bytes(frame[offset:offset + length], "little", signed=signed)
    return round(value * scale, 2)


def output_value(output: Any, key: str) -> float | None:
    """One field of an outputData payload as a float, or None.

    None for missing or unparsable -- never a default: these sensors feed
    recorded history, and a fabricated 0 V is indistinguishable from a real
    one. 0.0 itself is a value (a dark PV string reports exactly that).

    batC and ofgC come from the CRC-checked raw frame when it is there and
    intact (0.01 A instead of 0.1 A), otherwise from the JSON as before.
    """
    refined = frame_value(output, key)
    if refined is not None:
        return refined
    raw = (output or {}).get(key)
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


# No EZHI gets near this: 2.4 kW non-stop for 47 years. Issue #14 read 5.1e12.
LIFETIME_COUNTER_CEILING_KWH = 1_000_000


def lifetime_counter(raw: Any, previous: float | None) -> float | None:
    """A lifetime energy counter as a float, or None.

    previous is the highest value that got through. A lifetime counter cannot
    fall, and on a state_class total sensor HA books every fall as negative
    energy and the return as positive. Two kinds of fall reach us:

    - About every 10 h the device drops its connections (HTTP reset and MQTT
      session takeover in the same second, while its uptime rTime runs on --
      no reboot) and then sends every counter as "0.0000" for about a minute
      (raw reply logged 2026-09-26 05:43). That is None.
    - pvTE wanders down by 10-40 Wh while the strings produce little (issue
      #18), and a resting counter flips by 0.1 Wh (ogITE 1434.2018 <->
      1434.2017, 2026-09-26). That keeps previous: as None it held a resting
      counter at unknown for hours, until it next rose past its high.

    The line between them is HA's own reset rule for total_increasing: below
    90 % of previous is a drop, anything closer is noise.

    A value above the ceiling is None too, and never becomes previous -- else
    one corrupt reading would hide every real one after it.

    A counter that has never read above zero keeps its 0: a fresh device, or a
    string that never produced, reports exactly that.
    """
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value > LIFETIME_COUNTER_CEILING_KWH:
        return None
    if previous is None or value >= previous:
        return value
    # ponytail: a genuine reset (swapped device, counters cleared) stays unknown
    # until the new counter climbs past the old high -- for a swapped inverter
    # under the same entry that is months. The sensor restores previous across
    # restarts and reloads. An escape hatch (accept a drop that persists well beyond the ~1 min of
    # zeros) would close this.
    if value < previous * 0.9:
        return None
    return previous


def ble_output_available(coordinator_data: Any) -> bool:
    """Whether the output sensors have real data to show.

    False on the cloud transport (its polls always carry output={}) and after
    a failed BLE extra read -- unavailable, not a held-over stale value.
    """
    return bool(control_output(coordinator_data))


def ble_device_available(coordinator_data: Any) -> bool:
    """Whether the deviceInfo-backed sensors have real data to show.

    Same contract as ble_output_available: False on the cloud transport and
    after a failed BLE deviceInfo read, never a held-over stale value.
    """
    return bool(control_device(coordinator_data))


class EzhiBleApi:
    """Control the inverter over its BluFi channel instead of the cloud."""

    def __init__(self, link: Any, device_id: str, cloud: Any | None = None) -> None:
        self._link = link
        self._device_id = device_id
        # The cloud object the connect path holds anyway. Only async_set_on_off
        # uses it -- see there for why that one command does not go over BLE.
        self._cloud = cloud
        # The link serialises single commands; this serialises the read-modify-
        # write pairs, so two entities cannot each read the config, then each
        # write their own field back over the other's.
        self._write_lock = asyncio.Lock()

    @property
    def device_id(self) -> str:
        return self._device_id

    async def _send(self, command: dict) -> dict:
        reply = await self._link.async_send(command)
        code = reply.get("code")
        if code != 200:
            raise EzhiBleError(
                f"the inverter rejected {command.get('method')} "
                f"{command.get('identifier')}: {reply}"
            )
        # Note for anyone reading a green result here: code 200 means the
        # device parsed the command, not that it acted on it. It answers
        # SUCCESS for writes it ignores -- only the effect proves the effect.
        return reply

    # --- public API -------------------------------------------------------

    async def async_get_config(self) -> dict:
        """The full controllable config -- the same payload the cloud GET returns."""
        reply = await self._send(
            ble_protocol.cmd_get(
                self._device_id, "systemMode", MSG_ID_SYSTEM_MODE_GET)
        )
        return reply.get("data") or {}

    async def async_get_output_data(self) -> dict:
        """The BLE outputData reply, unwrapped -- live values the local HTTP
        API does not have.

        Measured 2026-08-08 against the local getOutputData+getPower pair: the
        BLE reply carries 35 extra fields, among them the DC-side battery
        numbers (batV, batC), per-string PV values (pv1V..pv3C, pv1P/pv2P,
        pv1TE..pv3TE), two more temperatures (devTemp2/devTemp3) and grid
        quality (ogV, gF). A first-class method rather than async_get_raw so
        the coordinator's poll does not ride a diagnostic tool.

        Not available on the cloud transport, which has no such read -- the
        sensors built on it go unavailable there instead of guessing. MQTT has
        its own async_get_output_data since 2026-08-11; what is BLE-specific
        here is the wire, not the data.
        """
        reply = await self._send(
            ble_protocol.cmd_get(self._device_id, "outputData"))
        return reply.get("data") or {}

    async def async_get_device_info(self) -> dict:
        """The BLE deviceInfo reply, unwrapped -- identity, firmware and link
        health.

        Carries `rssi` (int, dBm), the only WiFi signal reading the device
        offers. Measured 2026-08-10: `wifiStatus` returns just connetStatus and
        ssid, so despite its name it is the wrong read for signal strength --
        deviceInfo is where the number lives, alongside ip, MACs, the firmware
        versions (devVer/dspVer/batFwVer) and freeRam.

        A first-class method rather than async_get_raw for the same reason as
        async_get_output_data: the coordinator's poll must not ride the
        diagnostic tool. MQTT has its own equivalent.
        """
        reply = await self._send(
            ble_protocol.cmd_get(self._device_id, "deviceInfo"))
        return reply.get("data") or {}

    async def async_get_raw(self, identifier: str) -> dict:
        """Diagnostic read of any get-identifier over BLE, reply untouched.

        The BLE `outputData` reply carries pcsOriginalData -- raw inverter
        frames the local HTTP API does not expose. Nothing is parsed here: this
        is a capture tool, and the point is the bytes exactly as the device
        sent them.

        The claim this docstring used to make -- that the raw frames are
        BLE-exclusive -- is wrong, and the correction matters for anyone
        reverse-engineering them: a `get outputData` over MQTT returns
        pcsOriginalData AND pvOriginalData, 95 bytes each, alongside the ~48
        decoded fields in the same reply (verified 2026-08-11). That is a
        better capture rig than this one, because frame and ground truth come
        from the same instant with no radio window to hit. EzhiMqttApi has its
        own async_get_raw for it.
        """
        return await self._send(ble_protocol.cmd_get(self._device_id, identifier))

    async def async_set_system_mode(self, **changes: Any) -> None:
        """Write systemMode, carrying every untouched field forward.

        Reads the current config first rather than trusting a cached one, for
        the same reason the cloud path does: a poll can be a minute old, and
        writing a stale EPS/ECO back would undo a change made from the vendor
        app in the meantime.
        """
        async with self._write_lock:
            config = await self.async_get_config()
            _check_discharge_protection(config, changes)
            _check_power_limit_vs_schedule(config, changes)
            params = build_system_mode_params(config, **changes)
            await self._send(
                ble_protocol.cmd_set_system_mode(self._device_id, params))

    async def async_set_on_off(self, on: bool) -> None:
        """Turn the inverter on or off -- over the cloud, even on this transport.

        Deliberately not BLE, now for a measured reason (2026-08-08). The BLE
        onOff frame is verified: an iOS HCI snoop of the vendor app's own
        BLE-direct "off" decrypts to exactly what cmd_set_on_off builds
        (byte-identical ciphertext). But that same "off" takes the whole ESP32
        down -- a lockstep ping monitor showed the device off the network for
        ~3 min (WLAN, BLE and the local HTTP API all dead), recoverable only by
        the 3 s battery button. WLAN and BLE MACs are neighbours; killing one
        kills the other. So the frame works and is exactly why we must not send
        it. onOff stays on the cloud. (The dedicated cloud onOff endpoint
        answers code 4001, so the cloud client routes onOff over setRemote --
        see docs/ezhi-onoff-mqtt-session-2026-08-08.md.)
        """
        if self._cloud is None:
            raise EzhiBleError(
                "onOff is not sent over Bluetooth: the frame is verified, but "
                "it takes the whole radio down and only the battery button "
                "brings it back. No cloud client is configured to route it "
                "instead"
            )
        await self._cloud.async_set_on_off(on)

    async def async_set_backup_power(self, on: bool) -> None:
        """Turn EPS (backup / emergency power) on or off.

        Enabling backup also clears ECO in the same write: the firmware treats
        them as mutually exclusive. Disabling backup does NOT set ECO.
        """
        changes = {"EPS": "1", "ECO": "0"} if on else {"EPS": "0"}
        await self.async_set_system_mode(**changes)

    async def async_set_eco(self, on: bool) -> None:
        """Mirror image of async_set_backup_power -- see there for the pairing."""
        changes = {"ECO": "1", "EPS": "0"} if on else {"ECO": "0"}
        await self.async_set_system_mode(**changes)

    async def async_set_high_power(self, enable: bool) -> None:
        """Switch the output ceiling between 800 W and 1200 W.

        The acknowledgement gate for 1200 W lives in the service handler, as on
        the cloud path -- picking Bluetooth must not be a way around it.
        """
        await self.async_set_system_mode(
            powerLimit=HIGH_POWER_LIMIT if enable else STANDARD_POWER_LIMIT
        )

    async def async_clear_alarm(self, code: str) -> None:
        """Acknowledge one pending alarm over Bluetooth.

        Same envelope as every other BLE write: set clearAlarm {<code>: "1"}.
        Present for surface parity with the cloud and MQTT transports -- the
        entities and the service call coordinator.api.async_clear_alarm
        regardless of which one is active. Not independently verified over BLE;
        the local MQTT path is the one measured (2026-10-15), and this inherits
        the shared "200 means parsed, not cleared" caveat as well as BLE's
        radio-window reality.
        """
        await self._send(ble_protocol.cmd_clear_alarm(self._device_id, code))

    async def async_set_soc_limit(
        self, soc_min: int | None = None, soc_max: int | None = None
    ) -> None:
        """Write the SOC bounds.

        There is no separate socLimit command over Bluetooth. The app's own
        setSocLimit() posts {socMax, socMin, dischargeProtection} through the
        systemMode setter, so that is what happens here -- and it is why this
        does not go through async_set_system_mode: build_system_mode_params
        knows socMin but not socMax, because on the cloud side socMax belongs
        to a different endpoint.
        """
        requested = {
            key: value
            for key, value in (("socMin", soc_min), ("socMax", soc_max))
            if value is not None
        }
        if not requested:
            raise EzhiBleError("async_set_soc_limit needs at least one bound")
        if soc_min is not None and soc_max is not None:
            _check_soc_window(_to_int(soc_min, "socMin"), _to_int(soc_max, "socMax"))
        async with self._write_lock:
            config = await self.async_get_config()
            if soc_min is None:
                soc_min = config.get("socMin")
            if soc_max is None:
                soc_max = config.get("socMax")
            if soc_min is None or soc_max is None:
                raise EzhiBleError(
                    "cannot build a socLimit payload, the config is missing "
                    "socMin/socMax -- refusing to write a partial configuration"
                )
            soc_min = _to_int(soc_min, "socMin")
            soc_max = _to_int(soc_max, "socMax")
            _check_soc_window(soc_min, soc_max)
            # Raising socMin above dischargeProtection - 2 is refused here too;
            # otherwise the SOC Minimum entity would be a way around the guard.
            _check_discharge_protection(config, requested)
            # The app's own BLE setSocLimit() sends only {socMax, socMin,
            # dischargeProtection} -- and measured 2026-08-07 00:32 on the real
            # device, that subset is never answered (2x reproduced; the write
            # does not land either). The full merged field set, the shape every
            # verified write uses, answers in ~8-10 s. That reconstructed app
            # path never appeared in the capture, so the device's measured
            # behaviour wins. socMax is added past build_system_mode_params'
            # typo guard on purpose: the cloud-side builder does not know it,
            # because on the cloud socMax belongs to the separate socLimit
            # endpoint that Bluetooth does not have.
            params = build_system_mode_params(config, socMin=str(soc_min))
            params["socMax"] = str(soc_max)
            await self._send(
                ble_protocol.cmd_set_system_mode(self._device_id, params))
