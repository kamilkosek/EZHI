"""Keep a battery lifetime counter counting while the device's counter stands.

On some days the inverter's counters freeze: batCTE moved 0.1 kWh over a whole
day (2026-11-14/16/18/20/22) while batP showed 5-7 kWh going into the battery.
The next day the device falls back to an older stand and counts on from there,
so the missing day never shows up -- not in HA's state, not in InfluxDB, not in
the energy dashboard. batP stays correct throughout, so the energy that went
through can be counted from it.

The device refreshes its counters only about every 300 s (history 2026-11-21:
08:01:42, 08:06:42, 08:11:44 ...), while the integration polls every 5 s. A
counter that has not moved for a few polls therefore says nothing. The
comparison runs per device report instead: a report is a rise of the
device's value past NOISE_KWH, a fall past ROLLBACK_KWH, or REPORT_TIMEOUT_S
without either -- a 0.1 Wh flip of a resting counter is none of them, else six
flips would close a 30 s block with power in it and no counter step, and fill
a counter that counted fine. A block is n_reports reports
and always ends on one, so power and counter cover the same stretch. When the
counter moved by less than stall_ratio of what batP says flowed, the block is
filled up to the power energy.

A block also ends at the first report after n_reports report periods. A frozen
device does not change at all, so only the timeout reports it -- every 600 s,
which would stretch a 6-report block to an hour and leave a frozen half hour
unfilled.

The first reading of a counter that has no high yet (fresh install) only
anchors, and the block starts there: power from before it has no counter to be
compared with. A 0 is never that first reading -- a fresh install during the
device's minute of zeros would otherwise start at 0 and take the real counter
for a jump. After a restart the restored high is there, and the first reading
is an ordinary one.

A single rise is capped at JUMP_CAP_KWH plus what P_MAX_W could have delivered
in the time no power was integrated since the counter last stepped (a poll
outage, the device off the WLAN, an HA restart): the device counted that
energy, batP was not there to see it, so the catch-up is real. A batP beyond
P_IMPLAUSIBLE_W is a corrupt reading and counts as none. Without that allowance a 30 min
outage at 2 kW lost its 1 kWh to the cap.

Everything here is Home-Assistant-free so the tests (and the replay of the
recorded freeze days) can drive it directly.
"""
from __future__ import annotations

import math

from .ble_api import lifetime_counter

# The device's own refresh period, and how long without a change counts as a
# report with nothing in it.
REPORT_PERIOD_S = 300
REPORT_TIMEOUT_S = 600
# Below this mean power a block is never filled: resting standby draw and the
# 0.1 Wh flips of a resting counter must not turn into energy. Not higher: the
# discharge counter also stalls under a 100-440 W evening load (2026-11-20
# 16:14-17:23, 0.02 kWh counted of ~0.35 kWh), which 300 W left unfilled.
MIN_POWER_W = 150
# A longer step between two polls (HA restart, poll outage) is not integrated:
# holding the last batP across it would invent energy. The sensor raises it to
# 3 output intervals for a user who polls slower than every 10 s.
MAX_GAP_S = 30
# A rise this small is noise: the 0.1 Wh flips of a resting counter.
NOISE_KWH = 0.0005
# A fall larger than this is the device thawing back to an older stand: anchor
# there and count on. Anything smaller is noise around the high.
ROLLBACK_KWH = 0.05
# A single rise larger than this is not energy that flowed in 5 s -- a firmware
# upgrade's minute of zeros, or the device restoring a baseline. Re-anchor
# without counting it.
JUMP_CAP_KWH = 0.5
# What the device can move through the battery, for the cap's allowance over
# time nobody watched (1200 W on-grid, 2400 W off-grid, rounded up).
P_MAX_W = 2500
# A batP beyond this is a corrupt reading (65535, 1e6), not power: integrated
# over 5 s on a frozen counter it would be filled for good.
P_IMPLAUSIBLE_W = 1.5 * P_MAX_W

# Chosen by replaying the recorded history of 2026-11-13/16/19/20/21
# (tests/test_counter_fill_replay.py: every day within 5 % of the power
# integral, all days within 3 %, normal days filled <= 1 %). Sweep, worst day:
#   MIN_POWER_W 300: no pair passes -- 2026-11-20 discharge -8 to -11 % for
#     every n_reports in {4,6,9,12} x stall_ratio in {0.25,0.4,0.5}
#   MIN_POWER_W 150: n=6 r=0.4 passes, worst -4.5 % (11-19 charge, a normal
#     day: the device's own scatter), normal days filled 0, sums -0.9/-0.3 %;
#     n=6 r=0.5 fills a normal day 2.5 %, n=9 misses 11-20 discharge by -5.0 %
#   MIN_POWER_W 100/50: most pairs fill normal days 2-2.8 %
DEFAULT_N_REPORTS = 6
DEFAULT_STALL_RATIO = 0.4


class CounterFill:
    """A lifetime counter that is filled from batP while the device stands.

    sign picks the direction of batP this counter belongs to (+1 charge, -1
    discharge; batP > 0 is charging). factor scales the power integral to the
    counter's own calibration: 1.001 charge, 1.079 discharge, measured against
    the counters on 2026-11-13.

    update() returns what to add to the counter: the device's own increase at
    once, the fill when a block ends. dev is the device's high-water mark,
    kept apart from the counter the sensor shows, which runs ahead of it by
    everything filled. step() is the sensor's whole poll on top of it.
    """

    def __init__(
        self,
        sign: int,
        factor: float,
        n_reports: int = DEFAULT_N_REPORTS,
        stall_ratio: float = DEFAULT_STALL_RATIO,
        max_gap_s: float = MAX_GAP_S,
    ) -> None:
        self.sign = sign
        self.factor = factor
        self.n_reports = n_reports
        self.stall_ratio = stall_ratio
        self.max_gap_s = max_gap_s
        self.dev: float | None = None
        self.filled_kwh = 0.0
        self.filling = False
        self.jumped = False
        self.rolled_back = False
        self.power_rejected = False
        self.blocks = 0  # blocks closed so far
        self._ts: float | None = None
        self._saved_ts: float | None = None
        self._power: float | None = None
        self._gap_s = 0.0
        self._report_ts = 0.0
        self._blk_ts = 0.0
        self._blk_reports = 0
        self._blk_counter = 0.0
        self._blk_power = 0.0

    def step(
        self, last: float | None, ts: float, raw, power
    ) -> float | None:
        """One sensor poll: the counter's new value from the old one.

        last is the counter the sensor shows (None on a fresh install), raw
        and power the device's batCTE/batDTE and batP as they came. The
        reading is judged against the device's own high, not against last,
        which runs ahead by everything filled; but it is passed on raw, since
        a thaw back to an older stand only shows in the raw value.
        """
        value = lifetime_counter(raw, self.dev)
        try:
            power_w = float(power)
        except (TypeError, ValueError):
            power_w = None
        self.power_rejected = power_w is not None and (
            not math.isfinite(power_w) or abs(power_w) > P_IMPLAUSIBLE_W)
        if self.power_rejected:
            power_w = None
        added = self.update(ts, None if value is None else float(raw), power_w)
        if last is None:
            # Fresh install: the device's first real reading is the start.
            return self.dev
        return last + added

    def update(self, ts: float, dev: float | None, power_w: float | None) -> float:
        """One poll: ts in seconds, dev the device's raw counter (None = drop it).

        dev must be the raw reading, not a held high: a thaw back to an older
        stand is only visible in the raw value.
        """
        self.jumped = False
        self.rolled_back = False
        if dev is not None and not math.isfinite(dev):
            dev = None
        if self._ts is None:
            self._report_ts = self._blk_ts = ts
            if self._saved_ts is not None:
                self._gap_s += max(0.0, ts - self._saved_ts)
        elif ts <= self._ts:
            # Wall clock stepped back (NTP): no time passed that we can count.
            pass
        elif self._power is not None and ts - self._ts <= self.max_gap_s:
            # batP holds until the next poll, as the sensor shows it.
            self._blk_power += max(0.0, self.sign * self._power) * (ts - self._ts) / 3.6e6
        else:
            self._gap_s += ts - self._ts
        self._ts, self._power = ts, power_w

        if self.dev is None:
            if dev:  # neither None nor the minute of zeros
                self.dev = dev
                self._gap_s = 0.0
                self._start_block(ts)
            return 0.0

        added = 0.0
        if dev is not None and dev > self.dev + NOISE_KWH:
            rise = dev - self.dev
            self.dev = dev
            cap = JUMP_CAP_KWH + P_MAX_W * self._gap_s / 3.6e6
            # Only a step of the counter ends the outage: a timeout report on
            # the old stand comes before the catch-up, not instead of it.
            self._gap_s = 0.0
            if rise > cap:
                self.jumped = True
            else:
                added = rise
        elif dev is not None and dev < self.dev - ROLLBACK_KWH:
            self.dev = dev
            self._gap_s = 0.0
            self.rolled_back = True
        elif ts - self._report_ts < REPORT_TIMEOUT_S:
            return 0.0

        self._report_ts = ts
        self._blk_counter += added
        self._blk_reports += 1
        if (self._blk_reports >= self.n_reports
                or ts - self._blk_ts >= self.n_reports * REPORT_PERIOD_S):
            added += self._close_block(ts)
        return added

    def _start_block(self, ts: float) -> None:
        self._blk_ts = self._report_ts = ts
        self._blk_reports = 0
        self._blk_counter = 0.0
        self._blk_power = 0.0

    def _close_block(self, ts: float) -> float:
        energy = self.factor * self._blk_power
        fill = 0.0
        if (self._blk_power >= MIN_POWER_W * (ts - self._blk_ts) / 3.6e6
                and self._blk_counter < self.stall_ratio * energy):
            fill = energy - self._blk_counter
        self.filling = fill > 0
        self.filled_kwh += fill
        self.blocks += 1
        self._start_block(ts)
        return fill

    def to_dict(self) -> dict:
        """What survives a restart. The open block does not: it starts over.

        ts is the last poll, so the first one after a restart knows how long
        nobody watched -- the time the cap has to allow for.
        """
        ts = self._ts if self._ts is not None else self._saved_ts
        return {"dev": self.dev, "filled": self.filled_kwh, "ts": ts}

    @classmethod
    def from_dict(
        cls,
        sign: int,
        factor: float,
        data: dict | None,
        last: float | None = None,
        **kw,
    ) -> "CounterFill":
        """Restore; last is the sensor's counter, the high for an install
        that predates the fill (1.4 kept no dev, and then nothing was filled,
        so the counter is the device's high)."""
        fill = cls(sign, factor, **kw)
        data = data or {}
        dev = data.get("dev")
        if dev is None:
            dev = last
        if dev is not None:
            fill.dev = float(dev)
        fill.filled_kwh = float(data.get("filled") or 0.0)
        if data.get("ts") is not None:
            fill._saved_ts = float(data["ts"])
        return fill


# Largest one-off correction adjust_lifetime_counter accepts, either way.
ADJUST_LIMIT_KWH = 100


def adjustment_error(delta_kwh: float) -> str | None:
    """Why adjust_lifetime_counter refuses delta_kwh, or None.

    NaN passes every comparison and would turn the counter into NaN for good;
    a slipped decimal point would book megawatt-hours.
    """
    if not math.isfinite(delta_kwh):
        return f"delta_kwh {delta_kwh} is not a number"
    if abs(delta_kwh) > ADJUST_LIMIT_KWH:
        return (f"delta_kwh {delta_kwh} is beyond +/-{ADJUST_LIMIT_KWH} kWh -- "
                "split a larger correction into deliberate steps")
    return None
