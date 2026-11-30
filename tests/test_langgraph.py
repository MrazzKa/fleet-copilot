"""LangGraph incident pipeline: same simulator, planner and safety as the bus agents."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

pytest.importorskip("langgraph")

from fleet.agents.graph import IncidentGraph  # noqa: E402
from fleet.agents.memory import SharedMemory  # noqa: E402
from fleet.sim import Simulation  # noqa: E402
from fleet.world import hhmm_to_min, load_scenario  # noqa: E402


def _sim(until="08:30"):
    # autoplan=False: the graph, not the simulator, decides when to re-plan
    sim = Simulation(load_scenario(ROOT / "scenarios" / "demo.json"), "copilot", autoplan=False)
    plan, rep = sim.propose()
    sim.commit(plan, rep, "initial plan")
    while sim.now < hhmm_to_min(until):
        sim.step()
    return sim


def nodes(r):
    return [s["node"] for s in r["trace"]]


def test_breakdown_runs_the_full_graph_and_learns():
    sim, mem = _sim(), SharedMemory(None)
    g = IncidentGraph(sim, mem)
    r = g.run({"kind": "breakdown", "tractor": "T2"})
    assert nodes(r)[:4] == ["detect", "plan", "safety", "execute"]
    assert nodes(r)[-1] == "learn" and "deliberate" in nodes(r)
    assert r["safety_status"] in ("pass", "warn") and not r["hard"]
    assert r["outcome"] in ("executed", "improved")
    assert mem.lookup_reflex(r["signature"]) is not None
    for _ in range(600):
        sim.step()
    assert not sim.check_invariants()


def test_repeat_fault_uses_learned_reflex_without_deliberation():
    sim, mem = _sim(), SharedMemory(None)
    g = IncidentGraph(sim, mem)
    g.run({"kind": "breakdown", "tractor": "T2"})
    sim.apply_event({"kind": "repair", "tractor": "T2"}, "test")
    for _ in range(30):
        sim.step()
    r = g.run({"kind": "breakdown", "tractor": "T2"})
    assert r["path"] == "learned"
    assert "deliberate" not in nodes(r)


def test_route_closure_goes_through_navigation():
    sim = _sim("07:30")
    r = IncidentGraph(sim).run({"kind": "block", "target": "north_bridge"})
    assert nodes(r)[:3] == ["detect", "navigate", "plan"]
    assert "north_bridge" in r["nav"]["closed"]


def test_supervisor_approval_pauses_before_execute():
    sim = _sim()
    g = IncidentGraph(sim, require_approval=True, deliberate=False)
    version = sim.plan_version
    r = g.run({"kind": "breakdown", "tractor": "T3"})
    assert r["awaiting_approval"] and sim.plan_version == version     # nothing moved yet
    done = g.approve(r["thread_id"])
    assert not done["awaiting_approval"] and done["outcome"] == "executed"
    assert sim.plan_version == version + 1


def test_supervisor_can_reject():
    sim = _sim()
    g = IncidentGraph(sim, require_approval=True, deliberate=False)
    version = sim.plan_version
    r = g.run({"kind": "breakdown", "tractor": "T3"})
    out = g.reject(r["thread_id"])
    assert out["outcome"] == "rejected_by_supervisor" and sim.plan_version == version


def test_advisor_hook_is_used():
    seen = {}

    def advisor(ctx):
        seen.update(ctx)
        return {"objective": "protect_high", "rationale": "test advisor"}

    r = IncidentGraph(_sim(), advisor=advisor).run({"kind": "breakdown", "tractor": "T2"})
    assert seen["candidates"] and r["deliberation"]["source"] == "advisor"


def test_mermaid_diagram_lists_all_nodes():
    m = IncidentGraph(_sim("06:10")).mermaid()
    for n in ("detect", "navigate", "plan", "safety", "fallback", "hold", "execute", "deliberate", "improve", "learn"):
        assert n in m
