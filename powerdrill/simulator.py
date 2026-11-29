"""Stand-alone PDU / host simulator service.

This is the "配电端 + 主机" side of the drill.  It runs as its own HTTP service
(separate container under docker compose) and knows nothing about the drill
controller's plan.  Its only jobs:

* keep the authoritative breaker state and enforce the rack power cap -- a
  close that would exceed the cap is refused with HTTP 409;
* answer liveness probes (探活), but a host only reports alive once its startup
  window has actually elapsed at the caller-reported drill second;
* keep counting a switched-on, not-yet-settled host at its startup wattage
  (探活通过前仍按启动瓦数计);
* accept real HTTP test requests only from probe-passed hosts;
* run the delayed-trip protection ("延时跳闸演练"): the operator arms it with an
  overload threshold and a trip delay once every host is ready.  Load-bearing
  test requests ("带载试请求") add extra watts for a number of seconds.  The PDU
  owns the overload streak counter and the breaker: total load above the
  threshold for ``delay`` consecutive seconds opens the whole rack, and every
  in-flight load request (including ones ending on the trip second) is marked
  interrupted;
* report its own observed power timeline / peak, independent of the controller.

The service takes the drill second ``t`` as an explicit parameter, because the
drill clock is advanced by the operator, not by wall time.  Passing ``t`` also
lets the breaker do a forward projection: it refuses a close whose whole
startup interval would later push the rack over the cap, not just one whose
instantaneous load does.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from flask import Flask, jsonify, request

app = Flask(__name__)
LOCK = threading.RLock()

# Load-bearing request lifecycle.
LOAD_ACTIVE = "active"          # 带载中
LOAD_COMPLETED = "completed"    # 未跳闸，正常到期完成
LOAD_INTERRUPTED = "interrupted"  # 跳闸时未到期或同秒到期，记中断


@dataclass
class Host:
    name: str
    start_w: float
    start_s: int
    steady_w: float
    on: bool = False
    on_at: Optional[int] = None
    settled: bool = False          # probe passed -> steady draw
    probe_ok: bool = False
    serving: bool = False
    accepted: int = 0
    note: str = ""

    def draw(self, t: float) -> float:
        if not self.on or STATE.tripped:
            # An open rack breaker drops every host to zero draw.
            return 0.0
        if not self.settled:
            # No probe yet: still counted at startup wattage, indefinitely.
            return self.start_w
        if self.on_at is not None and t < self.on_at + self.start_s:
            return self.start_w
        return self.steady_w

    def to_dict(self, t: float) -> dict:
        return {
            "name": self.name,
            "start_w": self.start_w,
            "start_s": self.start_s,
            "steady_w": self.steady_w,
            "on": self.on,
            "on_at": self.on_at,
            "settled": self.settled,
            "probe_ok": self.probe_ok,
            "serving": self.serving,
            "accepted": self.accepted,
            "draw_w": self.draw(t),
            "note": self.note,
        }


@dataclass
class LoadJob:
    """One load-bearing test request ("带载试请求") accepted by a host.

    The host draws ``extra_w`` on top of its normal draw over the half-open
    second interval ``[start_t, end_t)``; the job is due at ``end_t``.  A host
    handles at most one active job at a time.
    """

    id: int
    host: str
    extra_w: float
    duration_s: int
    start_t: int
    end_t: int
    status: str = LOAD_ACTIVE
    finish_t: Optional[int] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "host": self.host,
            "extra_w": self.extra_w,
            "duration_s": self.duration_s,
            "start_t": self.start_t,
            "end_t": self.end_t,
            "status": self.status,
            "finish_t": self.finish_t,
        }


@dataclass
class State:
    cap_w: Optional[float] = None
    hosts: Dict[str, Host] = field(default_factory=dict)
    now: int = 0
    samples: List[dict] = field(default_factory=list)
    log: List[dict] = field(default_factory=list)
    refused: int = 0
    # --- delayed-trip protection ("延时跳闸演练") -----------------------
    protection_armed: bool = False
    overload_w: Optional[float] = None   # 过载功率阈值
    trip_delay_s: Optional[int] = None   # 连续过载多少秒后断开整柜
    overload_streak: int = 0             # 当前连续过载秒数
    last_eval_t: Optional[int] = None    # 过载计时已核算到的秒
    tripped: bool = False
    tripped_at: Optional[int] = None
    arm_t: Optional[int] = None
    arm_peak_w: float = 0.0              # 保护开启以来的配电实测峰值
    arm_peak_at: Optional[int] = None
    jobs: Dict[int, LoadJob] = field(default_factory=dict)
    next_job_id: int = 1
    load_refused: int = 0                # 带载请求被配电端拒收的次数
    pdu_calls: int = 0                   # 配电端收到的请求计数（含被拒）

    def log_event(self, kind: str, text: str) -> None:
        self.log.append({"t": self.now, "kind": kind, "text": text})
        del self.log[:-500]


STATE = State()


def _load_at(st: State, t: float) -> float:
    return sum(h.draw(t) for h in st.hosts.values())


def _peak(st: State, upto: int) -> tuple:
    """Exact peak of the simulator's own load timeline in [0, upto]."""
    points = {0, upto}
    for h in st.hosts.values():
        if h.on and h.on_at is not None:
            points.add(h.on_at)
            points.add(h.on_at + h.start_s)
    peak, at = 0.0, 0
    for p in sorted(x for x in points if 0 <= x <= upto):
        v = _load_at(st, p)
        if v > peak:
            peak, at = v, p
    return peak, at


def _sample(st: State) -> None:
    st.samples.append({"t": st.now, "w": round(_load_at(st, st.now), 1)})
    del st.samples[:-2000]


def _touch(st: State, t: int) -> None:
    st.now = max(st.now, int(t))
    _sample(st)


# ---------------------------------------------------------------------------
# Delayed-trip protection
# ---------------------------------------------------------------------------

def _active_jobs(st: State, t: Optional[int] = None) -> List[LoadJob]:
    """Jobs drawing their extra watts at second ``t`` (half-open interval)."""
    if t is None:
        t = st.now
    return [
        j for j in st.jobs.values()
        if j.status == LOAD_ACTIVE and j.start_t <= t < j.end_t
    ]


def _load_jobs_at(st: State, t: int) -> float:
    return sum(j.extra_w for j in _active_jobs(st, t))


def _load_total_at(st: State, t: int) -> float:
    """Host draw plus the extra watts of every active load job."""
    return _load_at(st, t) + _load_jobs_at(st, t)


def _note_arm_peak(st: State, t: int) -> None:
    w = _load_total_at(st, t)
    if w > st.arm_peak_w + 1e-9:
        st.arm_peak_w, st.arm_peak_at = w, t


def _evaluate_at(st: State, t: int) -> bool:
    """Run the overload check for one drill second ``t``.

    Returns True when the rack trips during this evaluation.  Load at or below
    the threshold clears the streak; load strictly above it extends the streak,
    and ``trip_delay_s`` consecutive over-threshold seconds open the breaker.
    Calling twice for the same second is idempotent -- a new load request
    landing on an already-evaluated second re-evaluates that second in place.
    """
    if not st.protection_armed or st.tripped:
        return False
    w = _load_total_at(st, t)
    _note_arm_peak(st, t)
    if st.last_eval_t == t:
        # Same-second re-evaluation (a new job landed on this second): the
        # streak's tail second is recomputed against the new load.
        if w > st.overload_w + 1e-9:
            if st.overload_streak == 0:
                st.overload_streak = 1
        else:
            st.overload_streak = 0
    elif w > st.overload_w + 1e-9:
        st.overload_streak += 1
    else:
        st.overload_streak = 0
    st.last_eval_t = t
    if st.overload_streak >= int(st.trip_delay_s):
        _trip(st, t, w)
        return True
    return False


def _trip(st: State, t: int, w: float) -> None:
    st.tripped = True
    st.tripped_at = t
    # Not-yet-due requests, and requests due on this very second, are all
    # interrupted -- completion never wins against the trip second.
    for j in st.jobs.values():
        if j.status == LOAD_ACTIVE:
            j.status = LOAD_INTERRUPTED
            j.finish_t = t
    h = next(iter(st.hosts.values()), None)
    if h is not None:
        h.note = f"整柜已于 {t}s 断开（连续过载 {st.trip_delay_s}s，{w:.0f}W）"
    st.now = max(st.now, t)
    st.log_event(
        "跳闸",
        f"总功率连续 {st.trip_delay_s}s 超过过载阈值 {st.overload_w:.0f}W，"
        f"{t}s 断开整柜（当时 {w:.0f}W）",
    )
    _sample(st)


def _finish_due_jobs(st: State, t: int) -> List[LoadJob]:
    """Jobs whose half-open interval ends at ``t`` complete normally."""
    finished = []
    for j in st.jobs.values():
        if j.status == LOAD_ACTIVE and j.end_t == t:
            j.status = LOAD_COMPLETED
            j.finish_t = t
            finished.append(j)
    return finished


def _advance_protection(st: State, target: int) -> None:
    """Compressed clock advance while protection is armed.

    The load is piecewise constant: it only changes when a job's half-open
    interval ends.  Each constant-load segment is therefore handled in O(1),
    while the segment endpoints -- the only seconds whose overload verdict can
    change -- go through the same per-second ``_evaluate_at`` rule.  A
    second-by-second replay and a fast-forward consequently produce exactly the
    same overload streak, trip second and peak.  No samples are written for
    empty seconds, so idle time cannot inflate load bookkeeping or the number
    of PDU requests the controller has to make.
    """
    if not st.protection_armed or st.tripped or target <= st.now:
        st.now = max(st.now, target)
        return
    start = st.now + 1
    boundaries = sorted({
        j.end_t for j in st.jobs.values()
        if j.status == LOAD_ACTIVE and start <= j.end_t <= target
    })
    segments: List[tuple] = []
    cursor = start
    for b in boundaries:
        if b > cursor:
            segments.append((cursor, b - 1))
        segments.append((b, b))  # endpoint second: load changes here
        cursor = b + 1
    if cursor <= target:
        segments.append((cursor, target))

    for lo, hi in segments:
        w = _load_total_at(st, lo)
        _note_arm_peak(st, lo)
        if w <= st.overload_w + 1e-9:
            # Load at/below threshold anywhere in the segment clears the streak;
            # every second of the segment is then known non-overloaded.
            st.overload_streak = 0
            st.last_eval_t = hi
            if lo == hi:
                due = _finish_due_jobs(st, lo)
                for j in due:
                    st.log_event("带载完成", f"#{j.id} {j.host} 带载 {j.extra_w:.0f}W × "
                                             f"{j.duration_s}s 到期完成（{lo}s）")
            continue
        # Whole segment is over the threshold (load is constant inside it).
        span = hi - lo + 1
        room = int(st.trip_delay_s) - st.overload_streak
        if room <= span:
            # The streak reaches the delay at second ``lo + room - 1``; the
            # per-second evaluator owns the trip (and same-second interrupts).
            st.overload_streak += room - 1
            if _evaluate_at(st, lo + room - 1):
                break
            continue
        st.overload_streak += span
        st.last_eval_t = hi
        if lo == hi:
            # Endpoint second survived: the jobs ending here complete normally.
            for j in _finish_due_jobs(st, lo):
                st.log_event("带载完成", f"#{j.id} {j.host} 带载 {j.extra_w:.0f}W × "
                                         f"{j.duration_s}s 到期完成（{lo}s）")
    st.now = st.tripped_at if st.tripped else target


def _candidate_draw(candidate: Host, t: int, p: int) -> float:
    """Draw of the candidate if it were closed at t."""
    if p < t:
        return 0.0
    if p < t + candidate.start_s:
        return candidate.start_w
    return candidate.steady_w


def _proj_draw(h: Host, p: int) -> float:
    """Forecast draw for an already-on host.

    For the past and present we use the real draw (an unsettled host keeps
    charging its startup wattage).  For the future we assume the host will
    pass its probe once its startup window ends, so it drops to steady.
    """
    if not h.on:
        return 0.0
    if p <= STATE.now:
        return h.draw(p)
    if not h.settled and h.on_at is not None and p < h.on_at + h.start_s:
        return h.start_w
    return h.steady_w


def _projected_peak(st: State, candidate: Host, t: int) -> tuple:
    """Peak from t forward if the candidate were closed at t.

    Used as a pre-flight check so the PDU refuses a close that is safe this
    instant but would break the cap a second later while the candidate surges.
    """
    horizon = t + max([h.start_s for h in st.hosts.values()] + [candidate.start_s]) + 1
    points = {t, horizon, t + candidate.start_s}
    for h in st.hosts.values():
        if h.on and h.on_at is not None:
            points.add(h.on_at)
            points.add(h.on_at + h.start_s)
    best, at = 0.0, t
    for p in sorted(x for x in points if t <= x <= horizon):
        v = sum(_proj_draw(h, p) for h in st.hosts.values()) + _candidate_draw(candidate, t, p)
        if v > best:
            best, at = v, p
    return best, at


def _err(status: int, reason: str, **extra):
    return jsonify({"ok": False, "reason": reason, **extra}), status


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "role": "pdu-simulator"})


@app.before_request
def _count_call():
    # Every business call reaches the PDU exactly once, including refused
    # ones; the drill asserts this count does not grow during idle seconds.
    if request.path.startswith("/api/"):
        STATE.pdu_calls += 1


@app.post("/api/reset")
def reset():
    with LOCK:
        body = request.get_json(silent=True) or {}
        STATE.cap_w = body.get("cap_w")
        STATE.hosts = {}
        for spec in body.get("hosts") or []:
            try:
                h = Host(
                    name=str(spec["name"]),
                    start_w=float(spec["start_w"]),
                    start_s=int(spec["start_s"]),
                    steady_w=float(spec["steady_w"]),
                )
            except (KeyError, TypeError, ValueError):
                return _err(400, "hosts 配置不合法")
            STATE.hosts[h.name] = h
        STATE.now = 0
        STATE.samples = [{"t": 0, "w": 0.0}]
        STATE.log = []
        STATE.refused = 0
        STATE.protection_armed = False
        STATE.overload_w = None
        STATE.trip_delay_s = None
        STATE.overload_streak = 0
        STATE.last_eval_t = None
        STATE.tripped = False
        STATE.tripped_at = None
        STATE.arm_t = None
        STATE.arm_peak_w = 0.0
        STATE.arm_peak_at = None
        STATE.jobs = {}
        STATE.next_job_id = 1
        STATE.load_refused = 0
        STATE.pdu_calls = 0
        STATE.log_event("复位", f"上限 {STATE.cap_w}，主机 {len(STATE.hosts)} 台")
        return jsonify({"ok": True, "state": _state()})


@app.post("/api/breaker/close")
def close_breaker():
    with LOCK:
        body = request.get_json(silent=True) or {}
        name = body.get("host")
        t = int(body.get("t", STATE.now))
        st = STATE
        if STATE.cap_w is None:
            return _err(409, "配电端尚未设置功率上限，拒绝合闸")
        h = STATE.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        if h.on:
            return _err(409, f"主机 {name} 已合闸")
        # Allow the caller to override the watts it will actually apply; the
        # PDU uses the values the request declares, not a cached plan.
        try:
            h.start_w = float(body.get("start_w", h.start_w))
            h.steady_w = float(body.get("steady_w", h.steady_w))
            if body.get("start_s") is not None:
                h.start_s = int(body["start_s"])
        except (TypeError, ValueError):
            return _err(400, "瓦数/启动秒数不合法")
        if h.start_s <= 0:
            return _err(400, "启动秒数必须为正整数")

        _touch(st, t)
        instant = _load_at(st, t) + h.start_w
        projected, at = _projected_peak(st, h, t)
        if instant > STATE.cap_w + 1e-9:
            STATE.refused += 1
            h.note = f"合闸被拒：瞬时 {instant:.0f}W > 上限 {STATE.cap_w:.0f}W"
            STATE.log_event("拒绝", f"{name} 合闸被拒：瞬时 {instant:.0f}W 超过上限")
            return _err(
                409,
                f"瞬时负载 {instant:.0f}W 超过机柜上限 {STATE.cap_w:.0f}W",
                instantaneous_w=instant, projected_w=projected, cap_w=STATE.cap_w,
            )
        if projected > STATE.cap_w + 1e-9:
            STATE.refused += 1
            later_peak, later_at = projected, at
            h.note = f"合闸被拒：后续投影峰值 {later_peak:.0f}W@{later_at}s > 上限"
            STATE.log_event("拒绝", f"{name} 合闸被拒：该时刻合闸会在 {later_at}s 触及 {later_peak:.0f}W")
            return _err(
                409,
                f"此刻合闸会使 {later_at}s 的负载达到 {later_peak:.0f}W，超过机柜上限 {STATE.cap_w:.0f}W",
                instantaneous_w=instant, projected_w=later_peak, cap_w=STATE.cap_w,
            )
        h.on = True
        h.on_at = t
        h.settled = False
        h.probe_ok = False
        h.serving = False
        h.note = "已合闸，启动中"
        STATE.log_event("合闸", f"{name} 合闸，启动 {h.start_w:.0f}W × {h.start_s}s")
        _sample(st)
        return jsonify({
            "ok": True, "host": name, "on_at": t,
            "instantaneous_w": instant,
            "projected_w": projected,
            "projected_at": at,
            "cap_w": STATE.cap_w,
        })


@app.get("/api/hosts/<name>/probe")
def probe(name):
    with LOCK:
        t = int(request.args.get("t", STATE.now))
        h = STATE.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        _touch(STATE, t)
        if not h.on:
            return jsonify({"alive": False, "host": name, "reason": "未合闸"})
        if h.on_at is not None and t < h.on_at + h.start_s:
            return jsonify({
                "alive": False, "host": name,
                "reason": f"启动窗口未结束（{t} < {h.on_at + h.start_s}）",
            })
        if not h.probe_ok:
            h.probe_ok = True
            STATE.log_event("探活", f"{name} 探活通过（t={t}）")
        return jsonify({"alive": True, "host": name, "at": t})


@app.post("/api/hosts/<name>/delay")
def delay(name):
    """A host needs a few more seconds before it can serve traffic.

    The PDU extends the host's startup window.  A host that has not settled
    yet keeps being charged at its startup wattage for the longer window -- the
    rule "未通过探活仍按启动瓦数计" applies to the delay as well.
    """
    with LOCK:
        body = request.get_json(silent=True) or {}
        t = int(body.get("t", STATE.now))
        h = STATE.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        try:
            extra = int(body.get("extra_s"))
        except (TypeError, ValueError):
            return _err(400, "extra_s 必须为正整数")
        if extra < 1:
            return _err(400, "extra_s 必须为正整数")
        if h.settled:
            return _err(409, f"{name} 已就绪，不能延长启动窗口")
        _touch(STATE, t)
        h.start_s += extra
        h.note = f"启动窗口延长 {extra}s，现为 {h.start_s}s（仍按启动瓦数计）"
        STATE.log_event("延迟", f"{name} 启动窗口 +{extra}s -> {h.start_s}s（t={t}）")
        _sample(STATE)
        return jsonify({
            "ok": True, "host": name, "start_s": h.start_s,
            "ready_earliest": (h.on_at + h.start_s) if h.on_at is not None else None,
            "draw_w": h.draw(t),
        })


@app.post("/api/hosts/<name>/settle")
def settle(name):
    with LOCK:
        body = request.get_json(silent=True) or {}
        t = int(body.get("t", STATE.now))
        h = STATE.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        _touch(STATE, t)
        if not h.on or h.on_at is None or t < h.on_at + h.start_s:
            return _err(409, f"{name} 启动窗口未结束，不能转入稳态")
        h.settled = True
        h.note = f"已转入稳态 {h.steady_w:.0f}W"
        STATE.log_event("稳态", f"{name} 转入稳态 {h.steady_w:.0f}W（t={t}）")
        _sample(STATE)
        return jsonify({"ok": True, "host": name, "draw_w": h.draw(t)})


@app.post("/api/hosts/<name>/request")
def test_request(name):
    """Real HTTP test request target.  Only probe-passed hosts answer."""
    with LOCK:
        body = request.get_json(silent=True) or {}
        t = int(body.get("t", STATE.now))
        op = str(body.get("op", "health"))
        h = STATE.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        _touch(STATE, t)
        if not h.on:
            return _err(409, f"{name} 未合闸，拒绝请求")
        if not h.probe_ok or not h.settled:
            return _err(409, f"{name} 未通过探活/未转稳态，拒绝请求")
        h.serving = True
        h.accepted += 1
        h.note = f"已接单 {h.accepted} 次"
        STATE.log_event("接单", f"{name} 处理 {op}，第 {h.accepted} 单，负载 {h.draw(t):.0f}W")
        return jsonify({
            "ok": True, "host": name, "op": op, "at": t,
            "draw_w": h.draw(t), "accepted": h.accepted,
            "detail": f"200 OK · op={op} · host={name} · draw={h.draw(t):.0f}W",
        })


@app.post("/api/protection/arm")
def arm_protection():
    """Enable the delayed-trip protection with an overload threshold + delay."""
    with LOCK:
        body = request.get_json(silent=True) or {}
        t = int(body.get("t", STATE.now))
        try:
            overload_w = float(body["overload_w"])
            delay_s = int(body["trip_delay_s"])
        except (KeyError, TypeError, ValueError):
            return _err(400, "过载阈值/跳闸延时不合法")
        if overload_w <= 0:
            return _err(400, "过载功率阈值必须为正数")
        if delay_s < 1:
            return _err(400, "跳闸延时必须为正整数秒")
        if STATE.cap_w is None:
            return _err(409, "配电端尚未设置功率上限")
        if overload_w > STATE.cap_w + 1e-9:
            return _err(409, f"过载阈值 {overload_w:.0f}W 不能高于机柜原上限 "
                             f"{STATE.cap_w:.0f}W")
        if STATE.tripped:
            return _err(409, "整柜已跳闸，请先复位再开启保护")
        if STATE.protection_armed:
            return _err(409, "延时跳闸保护已开启")
        if not STATE.hosts or not all(h.on and h.settled for h in STATE.hosts.values()):
            return _err(409, "主机尚未全部就绪，不能开启延时跳闸演练")
        _touch(STATE, t)
        st = STATE
        st.protection_armed = True
        st.overload_w = overload_w
        st.trip_delay_s = delay_s
        st.overload_streak = 0
        st.arm_t = st.now
        st.last_eval_t = None
        st.arm_peak_w = 0.0
        st.arm_peak_at = None
        st.log_event(
            "保护",
            f"延时跳闸保护开启：过载阈值 {overload_w:.0f}W，连续 {delay_s}s 过载即断开整柜",
        )
        # The arm second itself is the first evaluated second.
        _evaluate_at(st, st.now)
        _note_arm_peak(st, st.now)
        return jsonify({"ok": True, "protection": _protection_view(),
                        "sim_state": _state(),
                        "tripped": st.tripped, "tripped_at": st.tripped_at})


@app.post("/api/hosts/<name>/load")
def load_request(name):
    """Accept a load-bearing test request: extra watts for a number of seconds.

    The PDU enforces, independently of the controller:
    * the rack must not already be tripped and protection must be armed;
    * the host must be probe-passed and may have at most one active load job;
    * the combined load (current draw + the new extra watts) must not exceed
      the original rack cap, otherwise the request is refused with 409 and no
      state changes.
    The current drill second is overload-evaluated as soon as the job lands, so
    a request that makes the rack over-threshold immediately starts the streak.
    """
    with LOCK:
        body = request.get_json(silent=True) or {}
        t = int(body.get("t", STATE.now))
        h = STATE.hosts.get(name)
        if h is None:
            return _err(404, f"未知主机 {name!r}")
        try:
            extra_w = float(body["extra_w"])
            duration_s = int(body["duration_s"])
        except (KeyError, TypeError, ValueError):
            return _err(400, "额外瓦数/持续秒数不合法")
        if extra_w <= 0:
            return _err(400, "额外瓦数必须为正数")
        if duration_s < 1:
            return _err(400, "持续秒数必须为正整数")
        st = STATE
        _touch(st, t)
        if st.tripped:
            st.load_refused += 1
            return _err(409, f"整柜已于 {st.tripped_at}s 跳闸，拒收带载请求")
        if not st.protection_armed:
            st.load_refused += 1
            return _err(409, "延时跳闸保护尚未开启，不能发带载试请求")
        if not h.on or not h.probe_ok or not h.settled:
            st.load_refused += 1
            return _err(409, f"{name} 未就绪，不能带载")
        if any(j.host == name and j.status == LOAD_ACTIVE for j in st.jobs.values()):
            st.load_refused += 1
            return _err(409, f"{name} 已有一笔在途带载请求，每台主机同时只处理一笔")
        base = _load_at(st, st.now)
        combined = base + _load_jobs_at(st, st.now) + extra_w
        if combined > st.cap_w + 1e-9:
            st.load_refused += 1
            st.log_event(
                "带载拒收",
                f"{name} 申请 +{extra_w:.0f}W：叠加后 {combined:.0f}W 超过机柜原上限 "
                f"{st.cap_w:.0f}W，配电端拒收",
            )
            return _err(
                409,
                f"叠加后功率 {combined:.0f}W 超过机柜原上限 {st.cap_w:.0f}W，配电端拒收",
                combined_w=combined, cap_w=st.cap_w, base_w=base,
            )
        job = LoadJob(
            id=st.next_job_id, host=name, extra_w=extra_w, duration_s=duration_s,
            start_t=st.now, end_t=st.now + duration_s,
        )
        st.next_job_id += 1
        st.jobs[job.id] = job
        h.note = f"带载中 +{extra_w:.0f}W × {duration_s}s（#{job.id}）"
        st.log_event(
            "带载接单",
            f"#{job.id} {name} 带载 +{extra_w:.0f}W × {duration_s}s，"
            f"区间 [{job.start_t}, {job.end_t})，叠加后 {combined:.0f}W",
        )
        # Evaluate the landing second against the new load.
        tripped_now = _evaluate_at(st, st.now)
        if tripped_now:
            # The trip second interrupts every active job, this one included.
            job = st.jobs[job.id]
        _note_arm_peak(st, st.now)
        return jsonify({
            "ok": not tripped_now,
            "host": name,
            "job": job.to_dict(),
            "combined_w": round(combined, 1),
            "cap_w": st.cap_w,
            "tripped": st.tripped,
            "tripped_at": st.tripped_at,
            "protection": _protection_view(),
            "sim_state": _state(),
        })


@app.post("/api/protection/advance")
def protection_advance():
    """Move the protection clock to ``target_t`` (compressed, event-driven).

    Idle seconds are not sampled and do not cause extra bookkeeping; the result
    is identical to advancing one second at a time.  When the rack trips the
    clock stops at the actual trip second even if ``target_t`` lies beyond it.
    """
    with LOCK:
        body = request.get_json(silent=True) or {}
        target = int(body.get("target_t", STATE.now))
        st = STATE
        if target < st.now:
            return _err(400, f"不能回拨时钟（当前 {st.now}s，目标 {target}s）")
        if not st.protection_armed:
            # Pre-arm callers keep using the per-second probe/close flow; this
            # endpoint only exists for the armed protection phase.
            st.now = max(st.now, target)
            return jsonify({"ok": True, "state": _protection_view()})
        _advance_protection(st, target)
        return jsonify({
            "ok": True,
            "stopped_at": st.now,
            "tripped": st.tripped,
            "tripped_at": st.tripped_at,
            "protection": _protection_view(),
            "sim_state": _state(),
        })


def _protection_view() -> dict:
    st = STATE
    return {
        "armed": st.protection_armed,
        "overload_w": st.overload_w,
        "trip_delay_s": st.trip_delay_s,
        "overload_streak": st.overload_streak,
        "tripped": st.tripped,
        "tripped_at": st.tripped_at,
        "arm_t": st.arm_t,
        "arm_peak_w": round(st.arm_peak_w, 1),
        "arm_peak_at": st.arm_peak_at,
        "now": st.now,
        "load_w": round(_load_total_at(st, st.now), 1),
        "base_w": round(_load_at(st, st.now), 1),
        "load_refused": st.load_refused,
        "pdu_calls": st.pdu_calls,
        "jobs": [j.to_dict() for j in st.jobs.values()],
    }


@app.get("/api/state")
def api_state():
    with LOCK:
        return jsonify(_state())


def _state() -> dict:
    st = STATE
    peak, at = _peak(st, st.now)
    return {
        "cap_w": st.cap_w,
        "now": st.now,
        "load_w": round(_load_at(st, st.now), 1),
        "total_w": round(_load_total_at(st, st.now), 1),
        "peak_w": peak,
        "peak_at": at,
        "refused": st.refused,
        "protection": _protection_view(),
        "hosts": [h.to_dict(st.now) for h in st.hosts.values()],
        "samples": st.samples[-200:],
        "log": st.log[-60:],
        "pdu_calls": st.pdu_calls,
    }


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8001"))
    app.run(host="0.0.0.0", port=port, threaded=True)
