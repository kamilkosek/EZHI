"""The battery counters must keep counting while the device's counter stands.

On freeze days (2026-11-14/16/18/20/22) the inverter reported batCTE flat for a
whole day while batP showed kilowatts going in. CounterFill counts the device
delta as it comes and, block by block, books the energy batP says went through
whenever the counter fell far behind it.

The fake device here refreshes its counter every 300 s and is polled every
5 s -- the cadence seen in the history (08:01:42, 08:06:42, 08:11:44 ...).
Everything runs with the shipped defaults (n_reports 6, stall_ratio 0.4).
"""
from __future__ import annotations

import pytest
from ezhi_component.counter_fill import CounterFill, adjustment_error

POLL_S = 5
REPORT_S = 300


def kwh(watts: float, seconds: float) -> float:
    return watts * seconds / 3.6e6


def run(fill, seconds, power, device, start=0.0, step=POLL_S):
    """Poll every 5 s; power(t) in W, device(t) the counter the device shows."""
    total = 0.0
    t = start
    while t <= start + seconds:
        total += fill.update(t, device(t), power(t))
        t += step
    return total


def reporting(rate_kwh_per_s, base=100.0):
    """A device that refreshes its counter every 300 s with what flowed."""
    return lambda t: base + rate_kwh_per_s * (t // REPORT_S) * REPORT_S


def creeping(base=100.0):
    """A frozen device: 0.1 Wh a report, below the noise line."""
    return lambda t: base + 0.0001 * (t // REPORT_S)


def test_normal_counting_adds_device_delta():
    fill = CounterFill(1, 1.001)
    device = reporting(kwh(1000, 1))
    total = run(fill, 7200, lambda t: 1000, device)
    assert total == pytest.approx(device(7200) - device(0))
    assert fill.filled_kwh == 0
    assert not fill.filling


def test_report_lag_not_filled():
    # Power starts between two reports; the counter catches up one report late.
    start = 150
    def device(t):
        return 100.0 + kwh(1000, max(0.0, (t // REPORT_S) * REPORT_S - REPORT_S - start))
    fill = CounterFill(1, 1.001)
    run(fill, 3600, lambda t: 1000 if t >= start else 0, device)
    assert fill.filled_kwh == 0


def test_frozen_block_fills_from_power():
    fill = CounterFill(1, 1.001)
    total = run(fill, 6 * REPORT_S, lambda t: 1000, creeping())
    assert total == pytest.approx(kwh(1000, 6 * REPORT_S) * 1.001, rel=0.01)
    assert fill.filling
    assert fill.blocks == 1


def test_no_report_timeout_counts():
    fill = CounterFill(1, 1.001)
    run(fill, 40 * 60, lambda t: 1000, lambda t: 100.0)
    assert fill.filled_kwh > 0


def test_discharge_sign_and_factor():
    fill = CounterFill(-1, 1.079)
    total = run(fill, 6 * REPORT_S, lambda t: -1000, creeping(50.0))
    assert total == pytest.approx(kwh(1000, 6 * REPORT_S) * 1.079, rel=0.01)


def test_charge_counter_ignores_discharge_power():
    fill = CounterFill(1, 1.001)
    assert run(fill, 3600, lambda t: -1000, lambda t: 100.0) == 0


def test_below_min_power_no_fill():
    fill = CounterFill(1, 1.001)
    assert run(fill, 3600, lambda t: 100, lambda t: 100.0) == 0  # MIN_POWER_W is 150


def test_sporadic_jump_in_frozen_block():
    # 0.03 kWh is far below 0.4 of the block's energy: still frozen, filled up.
    # Reports: timeout 600, the jump at 900, timeouts 1500 and 2100 (block end).
    def device(t):
        return creeping()(t) + (0.03 if t >= 900 else 0.0)
    fill = CounterFill(1, 1.001)
    total = run(fill, 2100, lambda t: 1000, device)
    assert fill.blocks == 1
    assert total == pytest.approx(kwh(1000, 2100) * 1.001, rel=0.01)


def test_noise_flip_adds_nothing():
    fill = CounterFill(1, 1.001)
    total = sum(
        fill.update(i * POLL_S, 1434.2018 if i % 2 == 0 else 1434.2017, 0)
        for i in range(1000)
    )
    assert total < 1e-4


def test_noise_flips_while_counting_are_not_reports():
    # Flips between reports used to count as reports: six of them closed a
    # 30 s block with power in it and no counter step -- a fill on top of a
    # counter that counted fine.
    device = reporting(kwh(1000, 1))
    def flipping(t):
        return device(t) - (0.0001 if (t // POLL_S) % 2 else 0.0)
    fill = CounterFill(1, 1.001)
    total = run(fill, 7200, lambda t: 1000, flipping)
    assert fill.filled_kwh == 0
    assert total == pytest.approx(device(7200) - device(0), abs=0.001)


def test_rollback_rebaselines():
    fill = CounterFill(1, 1.001)
    fill.update(0, 100.0, 0)
    assert fill.update(5, 95.0, 0) == 0  # thawed: back to an old stand
    assert fill.update(10, 95.5, 0) == pytest.approx(0.5)
    assert fill.dev == 95.5


def test_jump_without_gap_not_counted():
    fill = CounterFill(1, 1.001)
    fill.update(0, 100.0, 0)
    assert fill.update(5, 101.0, 0) == 0
    assert fill.jumped
    assert fill.dev == 101.0
    assert fill.update(10, 101.1, 0) == pytest.approx(0.1)
    assert not fill.jumped


def test_outage_catch_up_counted():
    # Device or WLAN gone 30 min at 2 kW; the counter catches up 1 kWh at once.
    fill = CounterFill(1, 1.001)
    fill.update(0, 100.0, 2000)
    fill.update(5, 100.0, 2000)
    assert fill.update(1805, 101.0, 2000) == pytest.approx(1.0)
    assert not fill.jumped


def test_restart_gap_catch_up_counted():
    # HA down 12 min; the restored high is 0.6 kWh behind the device.
    fill = CounterFill.from_dict(1, 1.001, {"dev": 100.0, "filled": 0.0, "ts": 1000.0})
    assert fill.update(1720.0, 100.6, 2000) == pytest.approx(0.6)
    assert not fill.jumped


def test_none_reading_is_dropped():
    fill = CounterFill(1, 1.001)
    fill.update(0, 100.0, 0)
    assert fill.update(5, None, 0) == 0
    assert fill.dev == 100.0
    assert fill.update(10, 100.2, 0) == pytest.approx(0.2)


def test_power_gap_not_integrated():
    # One step of 600 s (HA restart, poll outage) must not count as 600 s of power.
    fill = CounterFill(1, 1.001)
    total = fill.update(0, 100.0, 1000)
    total += run(fill, 6 * REPORT_S - 600, lambda t: 1000, creeping(), start=600)
    assert total == pytest.approx(kwh(1000, 6 * REPORT_S - 600) * 1.001, rel=0.01)


def test_max_gap_follows_poll_interval():
    # A user-set 20 s output interval: 20 s steps are polls, not gaps.
    fill = CounterFill(1, 1.001, max_gap_s=60)
    total = run(fill, 6 * REPORT_S, lambda t: 1000, creeping(), step=20)
    assert total == pytest.approx(kwh(1000, 6 * REPORT_S) * 1.001, rel=0.02)


def test_power_before_anchor_dropped():
    # 15 min at 1 kW without a counter reading, then a frozen block at 400 W:
    # only the block's own power is filled, not what came before the anchor.
    fill = CounterFill(1, 1.001)
    total = run(fill, 900, lambda t: 1000, lambda t: None)
    assert total == 0
    total += run(fill, 6 * REPORT_S, lambda t: 400, lambda t: 100.0, start=905)
    assert total == pytest.approx(kwh(400, 6 * REPORT_S) * 1.001, rel=0.01)


def test_restore_roundtrip():
    fill = CounterFill(-1, 1.079)
    fill.update(7.0, 50.0, 0)
    fill.filled_kwh = 2.5
    data = fill.to_dict()
    assert data == {"dev": 50.0, "filled": 2.5, "ts": 7.0}
    back = CounterFill.from_dict(-1, 1.079, data)
    assert back.dev == 50.0
    assert back.filled_kwh == 2.5
    assert back.to_dict() == data


# step(): the sensor's poll, Home-Assistant-free -------------------------------

def test_step_fresh_install_zero_minute_discarded():
    # A fresh install that starts in the device's minute of zeros must not
    # take 0 as the counter's start (the next real reading would be a jump).
    fill = CounterFill.from_dict(1, 1.001, None)
    for t in range(0, 60, POLL_S):
        assert fill.step(None, t, "0.0", "0") is None
    assert fill.step(None, 60, "1618.1", "0") == 1618.1
    assert fill.step(1618.1, 65, "1618.2", "0") == pytest.approx(1618.2)


def test_step_upgrade_counts_rise_during_restart():
    # 1.4 kept only "last"; the device moved on while HA restarted.
    fill = CounterFill.from_dict(1, 1.001, {"last": 100.0}, last=100.0)
    assert fill.step(100.0, 0, "100.2", "500") == pytest.approx(100.2)


def test_step_upgrade_zero_minute_held():
    fill = CounterFill.from_dict(1, 1.001, {"last": 1618.1}, last=1618.1)
    assert fill.step(1618.1, 0, "0.0", "0") == 1618.1
    assert fill.step(1618.1, 5, "1618.1", "0") == 1618.1
    assert not fill.jumped


def test_step_bad_power_is_no_power():
    fill = CounterFill(1, 1.001)
    fill.step(None, 0, "100.0", "nan")
    total = 100.0
    for t in range(5, 2 * 6 * REPORT_S, POLL_S):
        total = fill.step(total, t, "100.0", None if t % 10 else "garbage")
    assert total == 100.0


def test_step_ignores_nan_counter():
    fill = CounterFill(1, 1.001)
    assert fill.step(None, 0, "nan", "0") is None
    assert fill.dev is None


# adjust_lifetime_counter's check ----------------------------------------------

@pytest.mark.parametrize(
    "delta", [float("nan"), float("inf"), -float("inf"), 100.001, -150])
def test_adjustment_rejected(delta):
    assert adjustment_error(delta) is not None


@pytest.mark.parametrize("delta", [27.3, -3.0, 100, -100, 0.0])
def test_adjustment_accepted(delta):
    assert adjustment_error(delta) is None


def test_clock_step_back_adds_no_negative_energy():
    fill = CounterFill(1, 1.001)
    fill.update(0.0, 100.0, 1000.0)
    fill.update(5.0, 100.0, 1000.0)
    before = fill._blk_power
    fill.update(-55.0, 100.0, 1000.0)   # wall clock 60 s back
    assert fill._blk_power == before
    assert fill.update(-50.0, 100.0, 1000.0) >= 0.0


def test_zero_minute_after_outage_keeps_gap():
    """Outage > timeout, then a minute of zeros (None), then the catch-up value."""
    fill = CounterFill(1, 1.001)
    fill.update(0.0, 100.0, 2000.0)
    fill.update(5.0, 100.0, 2000.0)
    t = 5.0 + 1800.0                    # 30 min without a poll
    for _ in range(12):                 # the device's minute of zeros
        fill.update(t, None, 2000.0)
        t += 5.0
    added = fill.update(t, 101.0, 2000.0)
    assert not fill.jumped
    assert added == pytest.approx(1.0, abs=1e-9)


def test_rollback_is_flagged():
    # The one path that can count the same device energy twice: leave a trace.
    fill = CounterFill(1, 1.001)
    fill.update(0, 100.0, 0)
    fill.update(5, 95.0, 0)
    assert fill.rolled_back
    fill.update(10, 95.0, 0)
    assert not fill.rolled_back


def test_catch_up_after_timeout_report_counted():
    # Device off the WLAN 30 min at 2 kW; the first poll back still shows the
    # old stand (a timeout report), the catch-up comes one poll later.
    fill = CounterFill(1, 1.001)
    fill.update(0, 100.0, 2000)
    fill.update(5, 100.0, 2000)
    assert fill.update(1805, 100.0, 2000) == 0
    assert fill.update(1810, 101.0, 2000) == pytest.approx(1.0)
    assert not fill.jumped


def test_step_implausible_power_is_no_power():
    # A garbage batP (65535 W) on a frozen counter must not be filled.
    fill = CounterFill(1, 1.001)
    total = fill.step(None, 0, "100.0", "65535")
    for t in range(5, 2 * 6 * REPORT_S, POLL_S):
        total = fill.step(total, t, "100.0", "65535")
    assert total == 100.0
    assert fill.power_rejected
    fill.step(total, 2 * 6 * REPORT_S, "100.0", "2000")
    assert not fill.power_rejected
