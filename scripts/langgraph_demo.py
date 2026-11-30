"""Run the LangGraph incident pipeline on the demo farm and print what each node did.

    python scripts/langgraph_demo.py                # rules advisor
    python scripts/langgraph_demo.py --llm          # Claude chooses the strategy (needs ANTHROPIC_API_KEY)
    python scripts/langgraph_demo.py --approval     # supervisor must approve before execute
    python scripts/langgraph_demo.py --mermaid      # print the graph as a Mermaid diagram
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fleet.agents.graph import IncidentGraph, llm_advisor  # noqa: E402
from fleet.agents.memory import SharedMemory  # noqa: E402
from fleet.sim import Simulation  # noqa: E402
from fleet.world import hhmm_to_min, load_scenario, min_to_hhmm  # noqa: E402


def show(title, r):
    print(f"\n== {title}  [{r.get('signature')}]  path={r.get('path')}  outcome={r.get('outcome')}  total {r['total_ms']} ms")
    for s in r["trace"]:
        print(f"   {s['node']:<11} {s['ms']:>8.2f} ms   {s['note']}")
    if r.get("awaiting_approval"):
        print("   ... paused before execute, waiting for the supervisor")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", default="demo")
    ap.add_argument("--llm", action="store_true")
    ap.add_argument("--approval", action="store_true")
    ap.add_argument("--mermaid", action="store_true")
    a = ap.parse_args()

    sim = Simulation(load_scenario(ROOT / "scenarios" / f"{a.scenario}.json"), "copilot", autoplan=False)
    plan, rep = sim.propose()
    sim.commit(plan, rep, "initial plan")
    mem = SharedMemory(None)
    g = IncidentGraph(sim, mem, require_approval=a.approval, advisor=llm_advisor(sim, mem) if a.llm else None)
    if a.mermaid:
        print(g.mermaid())
        return
    while sim.now < hhmm_to_min("08:30"):
        sim.step()
    print(f"Farm: {sim.world.name}, clock {min_to_hhmm(sim.now)}")

    r = g.run({"kind": "breakdown", "tractor": "T2"})
    show("T2 breaks down (first time)", r)
    if r["awaiting_approval"]:
        r = g.approve(r["thread_id"])
        show("Supervisor approved", r)

    sim.apply_event({"kind": "repair", "tractor": "T2"}, "demo")
    for _ in range(30):
        sim.step()
    r = g.run({"kind": "breakdown", "tractor": "T2"})
    if r["awaiting_approval"]:
        r = g.approve(r["thread_id"])
    show("T2 breaks down again (learned reflex, no deliberation)", r)

    r = g.run({"kind": "block", "target": "north_bridge"})
    if r["awaiting_approval"]:
        r = g.approve(r["thread_id"])
    show("North bridge closed", r)

    for _ in range(900):
        sim.step()
    print(f"\nEnd of run at {min_to_hhmm(sim.now)}: invariant violations = {len(sim.check_invariants() or [])}")


if __name__ == "__main__":
    main()
