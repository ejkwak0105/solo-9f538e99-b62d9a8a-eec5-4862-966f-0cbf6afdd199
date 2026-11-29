"""Web API tests: the Flask controller against the real HTTP simulator."""

from __future__ import annotations

import threading
import time

import pytest
import requests
from werkzeug.serving import make_server

from powerdrill import app as app_module
from powerdrill import simulator
from powerdrill.drill import Drill, SimulatorClient
from powerdrill.tests.test_drill import HOSTS, configure, free_port


@pytest.fixture()
def services():
    sim_port, web_port = free_port(), free_port()
    sim_srv = make_server("127.0.0.1", sim_port, simulator.app, threaded=True)
    sim_thread = threading.Thread(target=sim_srv.serve_forever, daemon=True)
    sim_thread.start()

    # Point the app at this test's simulator and give it a fresh controller.
    app_module.DRILL = Drill(SimulatorClient(f"http://127.0.0.1:{sim_port}"))
    web_srv = make_server("127.0.0.1", web_port, app_module.app, threaded=True)
    web_thread = threading.Thread(target=web_srv.serve_forever, daemon=True)
    web_thread.start()

    base = f"http://127.0.0.1:{web_port}"
    for _ in range(200):
        try:
            requests.get(base + "/healthz", timeout=0.5)
            break
        except requests.RequestException:
            time.sleep(0.02)
    yield base, app_module.DRILL
    web_srv.shutdown()
    sim_srv.shutdown()
    web_thread.join(timeout=5)
    sim_thread.join(timeout=5)


def test_index_renders(services):
    base, _ = services
    r = requests.get(base + "/")
    assert r.status_code == 200
    assert "机柜复电值班演练" in r.text
    assert "/api/config" in r.text


def test_config_validation(services):
    base, _ = services
    bad = requests.post(base + "/api/config", json={
        "hosts": [{"name": "only-one", "start_w": 100, "start_s": 3, "steady_w": 50}],
        "cap_w": 1000, "deadline": 30,
    })
    assert bad.status_code == 400
    assert "2～6" in bad.json()["error"]

    too_many = requests.post(base + "/api/config", json={
        "hosts": [{"name": f"h{i}", "start_w": 100, "start_s": 3, "steady_w": 50}
                  for i in range(7)],
        "cap_w": 1000, "deadline": 30,
    })
    assert too_many.status_code == 400


def test_infeasible_start_returns_not_closed(services):
    base, _ = services
    requests.post(base + "/api/config", json={
        "hosts": [
            {"name": "a", "start_w": 5000, "start_s": 5, "steady_w": 100},
            {"name": "b", "start_w": 500, "start_s": 5, "steady_w": 100},
        ],
        "cap_w": 3000, "deadline": 30,
    })
    res = requests.post(base + "/api/start", json={})
    body = res.json()
    assert body["ok"] is False
    assert body["closed"] is False
    assert "上限" in body["message"]


def test_tick_requires_close(services):
    base, _ = services
    requests.post(base + "/api/config", json={
        "hosts": [
            {"name": "a", "start_w": 500, "start_s": 5, "steady_w": 100},
            {"name": "b", "start_w": 500, "start_s": 5, "steady_w": 100},
        ],
        "cap_w": 3000, "deadline": 30,
    })
    res = requests.post(base + "/api/tick", json={"seconds": 1})
    assert res.status_code == 400
    assert "尚未合闸" in res.json()["error"]


def test_end_to_end_over_http(services):
    base, _ = services
    cfg = requests.post(base + "/api/config", json={
        "hosts": HOSTS, "cap_w": 2400, "deadline": 40,
    }).json()
    assert cfg["ok"]

    started = requests.post(base + "/api/start", json={}).json()
    assert started["ok"] and started["closed"]

    # Requests right after closing: nobody is probe-passed yet.
    early = requests.post(base + "/api/request", json={}).json()
    assert all(not r["ok"] for r in early["results"])
    assert all(not r["sent"] for r in early["results"])

    for _ in range(40):
        snap = requests.post(base + "/api/tick", json={"seconds": 1}).json()
        if all(h["ready_actual"] is not None for h in snap["hosts"]):
            break
    assert all(h["ready_actual"] is not None for h in snap["hosts"])
    assert snap["now"] <= 40
    assert snap["peak_w"] <= 2400
    assert snap["sim"]["peak_w"] <= 2400

    out = requests.post(base + "/api/request", json={}).json()
    assert all(r["ok"] and r["sent"] for r in out["results"])
    names = {r["host"] for r in out["results"]}
    assert names == {h["name"] for h in HOSTS}
    sim = requests.get(base + "/api/state").json()["sim"]
    assert all(h["accepted"] >= 1 for h in sim["hosts"])


def test_delay_then_verify_late_ready_and_serving(services):
    base, _ = services
    requests.post(base + "/api/config", json={
        "hosts": [
            {"name": "a", "start_w": 900, "start_s": 6, "steady_w": 250},
            {"name": "b", "start_w": 800, "start_s": 5, "steady_w": 220},
        ],
        "cap_w": 2400, "deadline": 45,
    })
    started = requests.post(base + "/api/start", json={}).json()
    assert started["ok"]
    first = started["plan"]["placements"][0]["name"]

    # Let the first host start, then make it take 4 extra seconds.
    snap = requests.post(base + "/api/tick", json={"seconds": 1}).json()
    target = next(h for h in snap["hosts"] if h["phase"] == "starting")["name"]
    before = next(h for h in snap["hosts"] if h["name"] == target)
    delayed = requests.post(base + "/api/delay",
                            json={"host": target, "seconds": 4}).json()
    after = next(h for h in delayed["hosts"] if h["name"] == target)
    assert after["effective_start_s"] == before["effective_start_s"] + 4
    assert after["ready_at"] == before["ready_at"] + 4
    assert delayed["stopped"] is False  # 45s deadline still has room

    for _ in range(45):
        snap = requests.post(base + "/api/tick", json={"seconds": 1}).json()
        if all(h["ready_actual"] is not None for h in snap["hosts"]):
            break
    final_target = next(h for h in snap["hosts"] if h["name"] == target)
    assert final_target["ready_actual"] == after["ready_at"]
    assert final_target["ready_actual"] <= 45

    # Real request after the late start is accepted and booked.
    out = requests.post(base + "/api/request", json={"host": target}).json()
    assert out["results"][0]["ok"]
    sim = requests.get(base + "/api/state").json()["sim"]
    sim_host = next(h for h in sim["hosts"] if h["name"] == target)
    assert sim_host["accepted"] == 1
    assert sim_host["serving"] is True


def test_reset_clears_controller_and_simulator(services):
    base, _ = services
    requests.post(base + "/api/config", json={"hosts": HOSTS, "cap_w": 2400, "deadline": 40})
    requests.post(base + "/api/start", json={})
    requests.post(base + "/api/reset", json={})
    state = requests.get(base + "/api/state").json()
    assert state["configured"] is False
    assert state["hosts"] == []
    assert state["now"] == 0


# --------------------------------------------------- delayed-trip drill API

def _ready_stack(base):
    requests.post(base + "/api/config", json={"hosts": HOSTS, "cap_w": 2400, "deadline": 40})
    requests.post(base + "/api/start", json={})
    for _ in range(40):
        snap = requests.post(base + "/api/tick", json={"seconds": 1}).json()
        if all(h["ready_actual"] is not None for h in snap["hosts"]):
            return snap
    raise AssertionError("hosts did not become ready")


def test_arm_validation_over_http(services):
    base, _ = services
    _ready_stack(base)
    bad = requests.post(base + "/api/protection/arm",
                        json={"overload_w": 99999, "trip_delay_s": 3})
    assert bad.status_code == 400
    assert "机柜原上限" in bad.json()["error"]
    bad2 = requests.post(base + "/api/protection/arm",
                         json={"overload_w": 1000, "trip_delay_s": 0})
    assert bad2.status_code == 400


def test_protection_load_refused_when_over_cap(services):
    base, _ = services
    _ready_stack(base)
    arm = requests.post(base + "/api/protection/arm",
                        json={"overload_w": 2000, "trip_delay_s": 3}).json()
    assert arm["ok"] and arm["protection"]["armed"]
    # 770 base + 2000 extra = 2770 > 2400 cap -> PDU refuses, accepted=false.
    out = requests.post(base + "/api/protection/load",
                        json={"host": "web-1", "extra_w": 2000, "duration_s": 4}).json()
    assert out["accepted"] is False
    assert "上限" in out["reason"]
    assert out["protection"]["load_refused"] == 1


def test_trip_then_fast_forward_stops_at_trip_second(services):
    base, _ = services
    snap = _ready_stack(base)
    requests.post(base + "/api/protection/arm",
                  json={"overload_w": 1000, "trip_delay_s": 2})
    # 770 + 400 = 1170 > 1000 on the landing second.
    req = requests.post(base + "/api/protection/load",
                        json={"host": "web-1", "extra_w": 400, "duration_s": 20}).json()
    assert req["accepted"] is True
    # Ask to jump far beyond the expected trip.
    out = requests.post(base + "/api/tick", json={"seconds": 25}).json()
    assert out["tripped"] is True
    assert out["now"] == out["tripped_at"]
    assert out["now"] < snap["now"] + 25
    assert out["load_w"] == 0
    # All load jobs are recorded as interrupted and remain queryable.
    assert out["protection"]["jobs"]
    assert all(j["status"] == "interrupted" for j in out["protection"]["jobs"])
    # After the trip, ordinary test requests are not forwarded.
    r = requests.post(base + "/api/request", json={"host": "web-1"}).json()
    assert r["results"][0]["sent"] is False


def test_fast_forward_and_stepwise_agree(services):
    base, drill = services

    def run(fast):
        requests.post(base + "/api/reset", json={})
        _ready_stack(base)
        requests.post(base + "/api/protection/arm",
                      json={"overload_w": 1000, "trip_delay_s": 3})
        now = lambda: requests.get(base + "/api/state").json()["now"]

        def goto(target):
            gap = target - now()
            if gap > 0:
                if fast:
                    requests.post(base + "/api/tick", json={"seconds": gap})
                else:
                    for _ in range(gap):
                        requests.post(base + "/api/tick", json={"seconds": 1})

        t0 = now()
        goto(t0 + 1)
        requests.post(base + "/api/protection/load",
                      json={"host": "web-1", "extra_w": 200, "duration_s": 3})
        goto(t0 + 2)
        requests.post(base + "/api/protection/load",
                      json={"host": "web-2", "extra_w": 100, "duration_s": 2})
        goto(t0 + 6)
        requests.post(base + "/api/protection/load",
                      json={"host": "db-1", "extra_w": 300, "duration_s": 2})
        goto(t0 + 12)
        s = requests.get(base + "/api/state").json()
        return s

    step = run(fast=False)
    fast = run(fast=True)
    for k in ("now", "tripped", "tripped_at"):
        assert step[k] == fast[k]
    assert step["protection"]["jobs"] == fast["protection"]["jobs"]
    assert step["protection"]["arm_peak_w"] == fast["protection"]["arm_peak_w"]
    assert (fast["protection"]["pdu_calls_after_arm"]
            < step["protection"]["pdu_calls_after_arm"])
