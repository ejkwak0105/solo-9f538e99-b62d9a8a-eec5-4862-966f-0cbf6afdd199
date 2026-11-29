"""Delayed-trip protection drill tests.

Real HTTP against the stand-alone PDU simulator, driven through the Drill
controller exactly like production.  The protection state machine (overload
streak, trip, job lifecycle) lives in the simulator; these tests prove the
controller's compressed fast-forward is identical to stepping second by
second and that idle seconds add neither load bookkeeping nor PDU calls.
"""

from __future__ import annotations

import pytest

from powerdrill.engine import HostSpec
from powerdrill.tests.test_drill import configure, drill, sim_server  # noqa: F401

READY_HOSTS = [
    {"name": "web-1", "start_w": 900, "start_s": 6, "steady_w": 250},
    {"name": "web-2", "start_w": 800, "start_s": 5, "steady_w": 220},
    {"name": "db-1", "start_w": 700, "start_s": 8, "steady_w": 300},
]
# Steady base load once every host is ready: 250 + 220 + 300 = 770 W.
BASE_W = 770.0


def _ready(d, cap=2400, deadline=40, hosts=READY_HOSTS):
    configure(d, cap=cap, deadline=deadline, hosts=hosts)
    assert d.start()["ok"]
    for _ in range(deadline):
        snap = d.tick(1)
        if all(h["ready_actual"] is not None for h in snap["hosts"]):
            return snap
    raise AssertionError("hosts never became ready")


def _arm(d, overload_w=1000, delay_s=3):
    return d.arm_protection(overload_w, delay_s)


# --------------------------------------------------------------------- arming

def test_cannot_arm_before_all_hosts_ready(drill):
    configure(drill, cap=2400, deadline=40)
    drill.start()
    drill.tick(1)  # nobody ready yet
    with pytest.raises(ValueError, match="全部就绪"):
        drill.arm_protection(1000, 3)
    assert drill.snapshot()["protection"]["armed"] is False


def test_arm_requires_positive_threshold_and_delay(drill):
    _ready(drill)
    with pytest.raises(ValueError):
        drill.arm_protection(0, 3)
    with pytest.raises(ValueError):
        drill.arm_protection(1000, 0)


def test_arm_threshold_cannot_exceed_rack_cap(drill):
    _ready(drill)
    with pytest.raises(ValueError, match="机柜原上限"):
        drill.arm_protection(5000, 3)
    # PDU independently rejects it too.
    res = drill.sim.arm_protection(5000, 3, drill.now)
    assert not res["ok"] and res["status"] == 409


def test_arm_then_cannot_arm_again(drill):
    _ready(drill)
    _arm(drill)
    with pytest.raises(ValueError, match="已开启"):
        drill.arm_protection(900, 2)


def test_arm_records_arm_second_and_peak_view(drill):
    _ready(drill)
    snap = _arm(drill, overload_w=1000, delay_s=3)
    p = snap["protection"]
    assert p["armed"] is True
    assert p["overload_w"] == 1000
    assert p["trip_delay_s"] == 3
    assert p["arm_t"] == snap["now"]
    assert p["arm_peak_w"] == BASE_W  # base load measured at arm time


# ------------------------------------------------------------- load requests

def test_load_over_rack_cap_is_refused_by_pdu(drill):
    _ready(drill)
    _arm(drill)
    # 770 + 2000 = 2770 > 2400 original cap -> refused, nothing accepted.
    out = drill.load_request("web-1", extra_w=2000, duration_s=5)
    assert out["accepted"] is False
    assert "上限" in out["reason"]
    assert out["protection"]["load_refused"] == 1
    assert out["protection"]["jobs"] == []
    # PDU really saw and rejected the call.
    sim = drill.sim.state()["protection"]
    assert sim["load_refused"] == 1
    assert sim["jobs"] == []


def test_each_host_handles_only_one_active_load(drill):
    _ready(drill)
    _arm(drill)
    assert drill.load_request("web-1", 200, 4)["accepted"] is True
    with pytest.raises(ValueError, match="在途"):
        drill.load_request("web-1", 100, 2)
    # A different host is still fine.
    assert drill.load_request("web-2", 100, 2)["accepted"] is True


def test_cannot_load_before_arming(drill):
    _ready(drill)
    with pytest.raises(ValueError, match="保护"):
        drill.load_request("web-1", 100, 2)


def test_load_adds_extra_watts_to_total(drill):
    _ready(drill)
    _arm(drill, overload_w=2000, delay_s=5)
    snap = drill.load_request("web-1", 200, 4)
    assert snap["accepted"] is True
    assert snap["load_w"] == BASE_W + 200
    assert snap["base_w"] == BASE_W


def test_completed_job_drops_extra_watts(drill):
    _ready(drill)
    _arm(drill, overload_w=2000, delay_s=5)
    drill.load_request("web-1", 200, 2)
    assert drill.snapshot()["load_w"] == BASE_W + 200
    drill.tick(2)  # job interval [t, t+2) ends -> completion
    snap = drill.snapshot()
    assert snap["load_w"] == BASE_W
    job = snap["protection"]["jobs"][0]
    assert job["status"] == "completed"
    assert job["finish_t"] == job["end_t"]


# ------------------------------------------------------------- overload/trip

def test_overload_streak_then_trip_opens_whole_rack(drill):
    _ready(drill)
    _arm(drill, overload_w=1000, delay_s=3)
    # 770 + 200 = 970 <= 1000: no overload yet.
    drill.load_request("web-1", 200, 10)
    assert drill.snapshot()["protection"]["overload_streak"] == 0
    # Push to 1070 > 1000: landing second counts as streak 1.
    drill.load_request("web-2", 100, 10)
    assert drill.snapshot()["protection"]["overload_streak"] == 1
    drill.tick(1)
    assert drill.snapshot()["protection"]["overload_streak"] == 2
    snap = drill.tick(1)
    assert snap["tripped"] is True
    assert snap["tripped_at"] == snap["now"]
    # Open rack: every draw drops to zero.
    assert snap["load_w"] == 0
    assert snap["sim"]["load_w"] == 0


def test_load_at_or_below_threshold_resets_streak(drill):
    _ready(drill)
    _arm(drill, overload_w=1000, delay_s=3)
    drill.load_request("web-2", 100, 10)   # 870 <= 1000, no streak
    drill.load_request("web-1", 200, 10)   # 1070 > 1000 -> streak 1
    assert drill.snapshot()["protection"]["overload_streak"] == 1
    # A short job that ends drops the load back below threshold and clears it.
    drill.load_request("db-1", 300, 1)     # 1370, still over (same second)
    assert drill.snapshot()["protection"]["overload_streak"] == 1
    drill.tick(1)                          # db-1 job ends -> 1070 still over
    assert drill.snapshot()["protection"]["overload_streak"] == 2
    # End both remaining over-threshold jobs by waiting them out is awkward;
    # instead arm a fresh scenario where load falls under the threshold.
    drill.reset()
    _ready(drill)
    _arm(drill, overload_w=1000, delay_s=3)
    drill.load_request("web-1", 200, 1)    # 970, under threshold
    drill.load_request("web-2", 300, 1)    # 1270 over -> streak 1
    drill.tick(1)                          # both 1s jobs end -> back to 770
    snap = drill.snapshot()
    assert snap["protection"]["overload_streak"] == 0
    assert snap["tripped"] is False


def test_trip_interrupts_active_and_same_second_due_jobs(drill):
    _ready(drill)
    _arm(drill, overload_w=1000, delay_s=3)
    arm_t = drill.now  # all hosts ready at this second
    # Both jobs land on the arm second.  Overload starts on that landing
    # second (streak 1), so with delay 3 the rack trips at arm_t + 2; job #2 is
    # given duration 2 and is due exactly on that trip second.
    drill.load_request("web-1", 400, 8)          # 1170 > 1000, streak 1
    drill.load_request("web-2", 100, 2)          # 1270, end_t == arm_t + 2
    drill.tick(1)                                # streak 2
    snap = drill.tick(1)                         # streak 3 -> trip at arm_t+2
    assert snap["tripped"] is True
    trip_at = snap["tripped_at"]
    assert trip_at == arm_t + 2
    # web-2 ends exactly at trip second -> still interrupted, not completed.
    by_host = {j["host"]: j for j in snap["protection"]["jobs"]}
    assert all(j["status"] == "interrupted" for j in snap["protection"]["jobs"])
    assert all(j["finish_t"] == trip_at for j in snap["protection"]["jobs"])
    assert by_host["web-2"]["end_t"] == trip_at  # same-second due, still interrupted


def test_trip_freezes_clock_and_stops_forwarding(drill):
    _ready(drill)
    _arm(drill, overload_w=1000, delay_s=2)
    drill.load_request("web-1", 400, 8)
    drill.tick(2)
    snap = drill.snapshot()
    assert snap["tripped"] is True
    trip_second = snap["now"]
    # Further ticks cannot move the clock past the trip second.
    drill.tick(10)
    assert drill.snapshot()["now"] == trip_second
    # The duty desk stops forwarding ordinary test requests.
    out = drill.test_request("web-1")
    assert out["results"][0]["sent"] is False
    assert "跳闸" in out["results"][0]["detail"]
    # And refuses new load-bearing requests.
    with pytest.raises(ValueError, match="跳闸"):
        drill.load_request("web-2", 100, 2)


def test_protection_peak_survives_trip_and_is_queryable(drill):
    _ready(drill)
    _arm(drill, overload_w=1000, delay_s=2)
    drill.load_request("web-1", 400, 8)   # 1170
    drill.tick(2)
    snap = drill.snapshot()
    assert snap["tripped"] is True
    # Peak since arming remains visible after the trip.
    assert snap["protection"]["arm_peak_w"] == BASE_W + 400
    # Every job result is still listed.
    assert snap["protection"]["jobs"]
    assert all(j["status"] == "interrupted" for j in snap["protection"]["jobs"])


def test_no_trip_when_overload_shorter_than_delay(drill):
    _ready(drill)
    _arm(drill, overload_w=1000, delay_s=4)
    drill.load_request("web-1", 400, 2)   # 1170 for 2 seconds only
    drill.tick(2)                          # streak 2, job ends -> reset
    snap = drill.tick(5)                   # idle, load back to 770
    assert snap["tripped"] is False
    assert snap["protection"]["overload_streak"] == 0
    assert snap["protection"]["jobs"][0]["status"] == "completed"


# ------------------------------------------------------- step vs fast-forward

def _scripted_run(d, fast):
    """Same absolute-second action script; only the clock moves differ."""
    # t = arm time already; schedule actions at fixed absolute seconds.
    def goto(target):
        gap = target - d.snapshot()["now"]
        if gap > 0:
            d.tick(gap if fast else 1) if fast else [d.tick(1) for _ in range(gap)]
    base = d.snapshot()["now"]
    goto(base + 1)
    d.load_request("web-1", 200, 3)        # 970, under threshold
    goto(base + 2)
    d.load_request("web-2", 100, 2)        # 1070 over -> streak starts
    goto(base + 6)                         # web-2 ends at +4, idle after
    d.load_request("db-1", 300, 2)         # 1370 over again, then ends
    goto(base + 12)
    return d.snapshot()


def test_fast_forward_matches_step_by_step(drill):
    # Stepwise run.
    _ready(drill)
    _arm(drill, overload_w=1000, delay_s=3)
    step = _scripted_run(drill, fast=False)
    step_calls = step["protection"]["pdu_calls_after_arm"]
    step_jobs = [(j["id"], j["status"], j["finish_t"], j["end_t"])
                 for j in step["protection"]["jobs"]]

    # Fresh stack, same script, fast-forwarded.
    drill.reset()
    _ready(drill)
    _arm(drill, overload_w=1000, delay_s=3)
    fast = _scripted_run(drill, fast=True)
    fast_jobs = [(j["id"], j["status"], j["finish_t"], j["end_t"])
                 for j in fast["protection"]["jobs"]]

    assert fast["now"] == step["now"]
    assert fast["tripped"] == step["tripped"] is False
    assert fast["protection"]["overload_streak"] == step["protection"]["overload_streak"]
    assert fast["protection"]["arm_peak_w"] == step["protection"]["arm_peak_w"]
    assert fast["protection"]["arm_peak_at"] == step["protection"]["arm_peak_at"]
    assert fast_jobs == step_jobs
    assert all(j[1] == "completed" for j in fast_jobs)
    # Idle seconds must not add PDU requests: fast-forward makes fewer calls.
    assert fast["protection"]["pdu_calls_after_arm"] < step_calls


def test_fast_forward_stops_at_actual_trip_second(drill):
    _ready(drill)
    _arm(drill, overload_w=1000, delay_s=2)
    drill.load_request("web-1", 400, 10)   # 1170, streak 1 on landing
    target = drill.now + 20                # ask to jump well past the trip
    snap = drill.tick(20)
    assert snap["tripped"] is True
    # Stopped at the real trip second, not the requested target.
    assert snap["now"] == snap["tripped_at"]
    assert snap["now"] < target


def test_idle_seconds_add_no_pdu_calls(drill):
    _ready(drill)
    _arm(drill, overload_w=2000, delay_s=3)  # never trips at base 770
    before = drill.snapshot()["protection"]["pdu_calls_after_arm"]
    drill.tick(30)                            # pure idle fast-forward
    after = drill.snapshot()["protection"]["pdu_calls_after_arm"]
    # The single compressed advance call, regardless of the 30-second gap.
    assert after - before == 1
    assert drill.snapshot()["tripped"] is False


def test_reset_clears_protection_state(drill):
    _ready(drill)
    _arm(drill)
    drill.load_request("web-1", 200, 2)
    drill.reset()
    snap = drill.snapshot()
    assert snap["protection"]["armed"] is False
    assert snap["protection"]["jobs"] == []
    assert snap["tripped"] is False
    sim = drill.sim.state()["protection"]
    assert sim["armed"] is False and sim["jobs"] == []
