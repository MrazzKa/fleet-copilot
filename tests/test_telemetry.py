"""Machine telemetry (C++ detector + Python fallback), the /api/telemetry endpoint and supervisor approval."""
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fleet import telemetry as T  # noqa: E402
from fleet.sim import Simulation  # noqa: E402
from fleet.world import load_scenario  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SC = load_scenario(ROOT / "scenarios" / "demo.json")


# ------------------------------------------------------------------ detector rules
def _trace(det, steps):
    """steps: list of (t, speed or None, want_work, broken). Returns events with times."""
    out = []
    for t, sp, want, broken in steps:
        if sp is not None:
            det.sample(0, t, sp)
        ev, secs = det.step(0, t, want, broken)
        if ev:
            out.append((round(t, 2), T.EVENT_NAMES[ev], round(secs, 2)))
    return out


def _ticks(t0, t1, sp, want=True, broken=False, dt=0.1):
    n = int(round((t1 - t0) / dt))
    return [(t0 + i * dt, sp, want, broken) for i in range(n)]


@pytest.fixture(params=["python", "c++"])
def detector(request, tmp_path_factory):
    if request.param == "python":
        return T.PyDetector(**T.DEFAULTS)
    lib = T.build(tmp_path_factory.mktemp("native"))
    if lib is None:
        pytest.skip("no C++ compiler")
    return T.NativeDetector(T.load_native(lib), **T.DEFAULTS)


def test_stall_needs_movement_first_then_4s(detector):
    steps = _ticks(0, 6, 0.0)  # parked from the start: not a stall
    steps += _ticks(6, 8, 7.0)  # drives
    steps += _ticks(8, 14, 0.1)  # stops
    ev = _trace(detector, steps)
    assert [e[1] for e in ev] == ["stall"]
    assert 11.9 <= ev[0][0] <= 12.1 and ev[0][2] >= 4.0


def test_standby_is_not_a_stall(detector):
    steps = _ticks(0, 2, 7.0) + _ticks(2, 10, 0.0, want=False) + _ticks(10, 13, 0.0)
    assert _trace(detector, steps) == []  # after standby it has to move again before a stop counts


def test_link_loss_and_recovery(detector):
    steps = _ticks(0, 2, 7.0)
    steps += [(2 + i * 0.1, None, True, False) for i in range(60)]  # silence
    ev = _trace(detector, steps)
    assert [e[1] for e in ev] == ["link_lost"] and ev[0][2] > 5.0
    steps = [(8 + i * 0.1, None, True, True) for i in range(5)]  # plan now treats it as broken
    steps += _ticks(8.5, 12.5, 6.0, broken=True)  # data back, moving
    ev = _trace(detector, steps)
    assert [e[1] for e in ev] == ["recovered"]


def test_repair_by_someone_else_resets(detector):
    steps = _ticks(0, 2, 7.0) + _ticks(2, 7, 0.0)
    assert [e[1] for e in _trace(detector, steps)] == ["stall"]
    steps = _ticks(7, 8, 0.0, broken=True) + _ticks(8, 9, 0.0, want=False)  # operator repaired it, standby
    steps += _ticks(9, 10, 7.0) + _ticks(10, 15, 0.0)  # drives again, stops again
    assert [e[1] for e in _trace(detector, steps)] == ["stall"]


def test_cpp_and_python_agree_on_random_traces(tmp_path):
    lib = T.build(tmp_path)
    if lib is None:
        pytest.skip("no C++ compiler")
    cdll = T.load_native(lib)
    rng = random.Random(7)
    for trial in range(60):
        py, cc = T.PyDetector(**T.DEFAULTS), T.NativeDetector(cdll, **T.DEFAULTS)
        t, want, broken, steps = 0.0, True, False, []
        for _ in range(rng.randint(50, 600)):
            t += rng.choice([0.05, 0.1, 0.1, 0.25, 1.0])
            if rng.random() < 0.02:
                want = not want
            if rng.random() < 0.01:
                broken = not broken
            sp = None if rng.random() < 0.15 else rng.choice([0.0, 0.1, 0.2, 0.5, 1.5, 6.0, 9.0])
            steps.append((t, sp, want, broken))
        a, b = _trace(py, steps), _trace(cc, steps)
        assert a == b, (trial, a, b)


def test_feed_validates_samples():
    clock = [100.0]
    f = T.TelemetryFeed(T.PyDetector(), clock=lambda: clock[0])
    r = f.ingest([{"tractor": "T1", "speed": 5, "lat": 33.1, "lon": -111.9},
                  {"tractor": "T9", "speed": 5}, {"tractor": "T2", "speed": "fast"}, {"tractor": "T3", "speed": -1}, 7],
                 known={"T1", "T2", "T3"})
    assert r["accepted"] == 1 and len(r["errors"]) == 4
    snap = f.snapshot()
    assert snap["tractors"]["T1"]["lat"] == 33.1 and snap["received"] == 1 and snap["rejected"] == 4


# ------------------------------------------------------------------ end to end through the agents
def _orch(**kw):
    from fleet.agents.core import Orchestrator
    sim = Simulation(SC, "copilot", autoplan=False)
    o = Orchestrator(sim, None, async_llm=False, use_llm=False, **kw)
    sim.step_start_only()
    o.tick()
    return sim, o


def test_telemetry_stall_becomes_incident_and_recovers():
    clock = [1000.0]
    feed = T.TelemetryFeed(T.make_detector(), clock=lambda: clock[0])
    sim, o = _orch(feed=feed)
    tid = "T2"
    while sim.tractors[tid].status() not in ("travel", "work"):
        sim.step(); o.tick()

    def feed_for(sec, speed):
        for _ in range(int(sec * 10)):
            clock[0] += 0.1
            feed.ingest([{"tractor": tid, "speed": speed, "lat": 33.0, "lon": -111.9}], set(sim.tractors))
            o.tick()

    feed_for(2, 7.5)
    assert not sim.tractors[tid].broken and "telemetry" in o.agents
    feed_for(5, 0.0)
    assert sim.tractors[tid].broken, "stall from /api/telemetry not turned into a breakdown"
    inc = next(i for i in o.incidents.values() if i.kind == "breakdown")
    assert inc.status in ("resolved", "reflex plan live, deliberating", "improved")
    story = next(s for s in o.stories() if s["kind"] == "breakdown")
    assert story["steps"][0]["key"] == "gps"
    assert "telemetry." + tid in o.memory.facts
    feed_for(4, 6.0)
    assert not sim.tractors[tid].broken, "no recovery after the machine moved again"
    assert sim.check_invariants() in (None, [])


# ------------------------------------------------------------------ supervisor approval
def _break_t2(o, sim):
    for _ in range(45):
        sim.step(); o.tick()
    sim.apply_event({"kind": "breakdown", "tractor": "T2"}, "operator")
    o.tick()
    return next(i for i in o.incidents.values() if i.kind == "breakdown")


def test_approval_holds_plan_until_supervisor_approves():
    sim, o = _orch(require_approval=True)
    inc = _break_t2(o, sim)
    v = sim.plan_version
    assert inc.id in o.pending_approvals and inc.status == "awaiting approval"
    p = o.approvals_json()[0]
    assert p["incident"] == inc.id and p["on_time"] <= p["total"]
    for _ in range(30):
        sim.step(); o.tick()
    assert sim.plan_version == v, "held plan reached the tractors without approval"
    assert list(o.pending_approvals) == [inc.id], "only the breakdown waits, self-tuning replans are deferred"
    r = o.decide(inc.id, "approve")
    assert r["ok"] and sim.plan_version == v + 1 and not o.pending_approvals
    keys = [s["key"] for s in next(s for s in o.stories() if s["kind"] == "breakdown")["steps"]]
    assert keys.index("verified") < keys.index("awaiting") < keys.index("decision") < keys.index("executed")
    assert o.memory.episodes[-1].get("approved_by") == "supervisor"
    assert not [i for i in o.incidents.values() if i.status.startswith("deferred")], "deferred replans left open"
    assert sim.check_invariants() in (None, [])


def test_two_held_faults_each_approve_commits():
    sim, o = _orch(require_approval=True)
    a = _break_t2(o, sim)
    sim.apply_event({"kind": "breakdown", "tractor": "T1"}, "operator")
    o.tick()
    assert len(o.pending_approvals) == 2
    v = sim.plan_version
    assert o.decide(a.id, "approve")["ok"] and sim.plan_version == v + 1, "approval blocked by the other pending fault"
    b = next(iter(o.pending_approvals))
    assert o.decide(b, "approve")["ok"] and sim.plan_version == v + 2 and not o.pending_approvals


def test_replan_during_pending_decision_is_deferred_then_closed():
    from fleet.agents.core import DEFAULT
    sim, o = _orch(require_approval=True)
    inc = _break_t2(o, sim)
    risk = o.new_incident("risk", "High-priority J5 projected to miss its deadline", {"job": "J5"}, "deadline")
    v = sim.plan_version
    o.planner.propose(risk, dict(DEFAULT), "deliberate")
    o.drain()
    assert sim.plan_version == v and risk.status.startswith("deferred"), "a replan slipped past a pending decision"
    o.decide(inc.id, "approve")
    assert risk.status == "resolved" and sim.plan_version == v + 1
    keys = [s["key"] for s in next(s for s in o.stories() if s["id"] == risk.id)["steps"]]
    assert "executed" in keys


def test_approval_reject_keeps_current_tasks():
    sim, o = _orch(require_approval=True)
    inc = _break_t2(o, sim)
    v = sim.plan_version
    r = o.decide(inc.id, "reject", reason="wait for the mechanic")
    assert r["ok"] and sim.plan_version == v and inc.status.startswith("rejected")
    assert not o.decide(inc.id, "approve")["ok"]  # nothing left to approve
    assert o.human_interventions >= 1


def test_routine_events_skip_approval():
    sim, o = _orch(require_approval=True)
    inc = _break_t2(o, sim)
    o.decide(inc.id, "approve")
    v = sim.plan_version
    sim.apply_event({"kind": "repair", "tractor": "T2"}, "operator")
    o.tick()
    assert not o.pending_approvals and sim.plan_version == v + 1


def test_approval_off_by_default():
    sim, o = _orch()
    _break_t2(o, sim)
    assert not o.pending_approvals and not o.require_approval


# ------------------------------------------------------------------ HTTP
def test_telemetry_and_approval_api(monkeypatch):
    from fastapi.testclient import TestClient
    from fleet import server
    c = TestClient(server.app)
    pub = {"cf-ray": "test"}
    tid = next(iter(server.ENGINE.copilot.tractors))
    ok = c.post("/api/telemetry", json={"samples": [{"tractor": tid, "speed": 3.2, "lat": 33.0, "lon": -111.9}]})
    assert ok.status_code == 200 and ok.json()["accepted"] == 1
    assert c.post("/api/telemetry", json={"tractor": "NOPE", "speed": 1}).json()["accepted"] == 0
    assert c.get("/api/telemetry").json()["tractors"][tid]["speed"] == 3.2
    # through the tunnel: refused without a token ...
    assert c.post("/api/telemetry", json={"tractor": tid, "speed": 1}, headers=pub).status_code == 403
    assert c.get("/api/telemetry", headers=pub).status_code == 403
    # ... accepted with the right one, refused with a wrong one (even locally)
    monkeypatch.setenv("FLEET_TELEMETRY_TOKEN", "s3cret")
    assert c.post("/api/telemetry", json={"tractor": tid, "speed": 1}, headers={**pub, "X-Fleet-Token": "s3cret"}).status_code == 200
    assert c.post("/api/telemetry", json={"tractor": tid, "speed": 1}, headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert c.post("/api/telemetry", json={"tractor": tid, "speed": 1}, headers={"X-Fleet-Token": "nope"}).status_code == 401
    monkeypatch.delenv("FLEET_TELEMETRY_TOKEN")
    # approval is local only and validates input
    assert c.post("/api/approval", json={"incident": 1, "action": "approve"}, headers=pub).status_code == 403
    assert c.post("/api/approval", json={"incident": 1, "action": "maybe"}).status_code == 400
    assert c.post("/api/approval", json={"incident": 99999, "action": "approve"}).json()["ok"] is False
    assert c.post("/api/control", json={"action": "approval", "value": True}).status_code == 200
    assert server.ENGINE.orch.require_approval is True
    c.post("/api/control", json={"action": "approval", "value": False})
    assert server.ENGINE.orch.require_approval is False
    server.ENGINE.feed.clear()
