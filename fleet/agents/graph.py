"""Incident pipeline as a LangGraph state graph.

The same steps the message-bus agents take for one incident, written as an explicit
graph: detect, (navigate), plan, safety, (fallback | hold), execute, deliberate,
(improve), learn. It runs on the same simulator, planner, safety checks and shared
memory as the rest of Fleet Copilot, so results are comparable one to one.

Why a graph: every step and every branch is visible, testable and can be paused.
With ``require_approval=True`` the graph stops before ``execute`` and waits for a
supervisor, using LangGraph's checkpointer and interrupts (human in the loop).

    from fleet.agents.graph import IncidentGraph
    g = IncidentGraph(sim, memory)
    result = g.run({"kind": "breakdown", "tractor": "T2"})
    print(result["path"], [s["node"] for s in result["trace"]])
"""
from __future__ import annotations

import operator
import time
import uuid
from typing import Annotated, Callable, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from .. import safety
from .core import DEFAULT, ROUTE_KINDS, ROUTINE, STRATEGY_OBJECTIVES, Incident, better, score, signature
from .memory import SharedMemory


class IncidentState(TypedDict, total=False):
    kind: str
    text: str
    data: dict
    signature: str
    path: str                     # reflex | learned | deliberate
    strategy: dict
    attempts: int
    projected: dict               # score of the candidate plan
    safety_status: str
    hard: list
    warnings: list
    nav: dict
    plan_version: int
    deliberation: dict
    outcome: str                  # executed | improved | held | rejected_by_supervisor
    trace: Annotated[list, operator.add]


Advisor = Callable[[dict], dict]
"""Optional policy for the deliberate step: gets {"candidates": [...], "current": {...}} and
returns {"objective": ..., "rationale": ...}. Plug an LLM here (e.g. Claude through tool use).
Default: pick the best candidate by the shared score, which is deterministic and testable."""


def _step(node: str, t0: float, note: str = "") -> dict:
    return {"trace": [{"node": node, "ms": round((time.perf_counter() - t0) * 1000, 2), "note": note}]}


class IncidentGraph:
    def __init__(self, sim, memory: SharedMemory | None = None, deliberate: bool = True,
                 require_approval: bool = False, advisor: Advisor | None = None):
        self.sim = sim
        self.memory = memory or SharedMemory(None)
        self.deliberate_enabled = deliberate
        self.require_approval = require_approval
        self.advisor = advisor
        self._ctx: dict[str, dict] = {}       # per-thread live objects (plans) kept out of the checkpoint
        self.checkpointer = MemorySaver()
        self.graph = self._build()

    # ------------------------------------------------------------------ graph
    def _build(self):
        g = StateGraph(IncidentState)
        g.add_node("detect", self.detect)
        g.add_node("navigate", self.navigate)
        g.add_node("plan", self.plan)
        g.add_node("safety", self.safety_check)
        g.add_node("fallback", self.fallback)
        g.add_node("hold", self.hold)
        g.add_node("execute", self.execute)
        g.add_node("deliberate", self.deliberate)
        g.add_node("improve", self.improve)
        g.add_node("learn", self.learn)

        g.add_edge(START, "detect")
        g.add_conditional_edges("detect", lambda s: "navigate" if s["kind"] in ROUTE_KINDS else "plan",
                                {"navigate": "navigate", "plan": "plan"})
        g.add_edge("navigate", "plan")
        g.add_edge("plan", "safety")
        g.add_conditional_edges("safety", self._after_safety, {"execute": "execute", "fallback": "fallback", "hold": "hold"})
        g.add_edge("fallback", "plan")
        g.add_edge("hold", END)
        g.add_conditional_edges("execute", self._after_execute, {"deliberate": "deliberate", "end": END})
        g.add_conditional_edges("deliberate", lambda s: "improve" if s.get("deliberation", {}).get("gain", 0) > 0 else "learn",
                                {"improve": "improve", "learn": "learn"})
        g.add_edge("improve", "learn")
        g.add_edge("learn", END)
        return g.compile(checkpointer=self.checkpointer,
                         interrupt_before=["execute"] if self.require_approval else None)

    def mermaid(self) -> str:
        return self.graph.get_graph().draw_mermaid()

    # ------------------------------------------------------------------ public API
    def run(self, event: dict, thread_id: str | None = None) -> dict:
        """Apply an event to the sim and handle it. Returns the final (or paused) state plus a thread id."""
        thread_id = thread_id or uuid.uuid4().hex[:8]
        res = self.sim.apply_event(event, "langgraph") if event.get("kind") != "replan" else {"ok": True, "msg": "replan"}
        text = res.get("msg", event.get("kind", "event"))
        data = {k: v for k, v in event.items() if k != "kind"}
        self._ctx[thread_id] = {"t0": time.perf_counter()}
        state = self.graph.invoke({"kind": event["kind"], "text": text, "data": data, "attempts": 0, "trace": []},
                                  self._cfg(thread_id))
        return self._result(state, thread_id)

    def approve(self, thread_id: str) -> dict:
        """Supervisor approves the paused plan: continue from the checkpoint into execute."""
        return self._result(self.graph.invoke(None, self._cfg(thread_id)), thread_id)

    def reject(self, thread_id: str, reason: str = "supervisor rejected the plan") -> dict:
        """Supervisor rejects the paused plan: nothing is executed, current tasks stay as they are."""
        cfg = self._cfg(thread_id)
        self.graph.update_state(cfg, {"outcome": "rejected_by_supervisor",
                                      "trace": [{"node": "supervisor", "ms": 0.0, "note": reason}]}, as_node="hold")
        return self._result(self.graph.get_state(cfg).values, thread_id)

    def _cfg(self, thread_id: str) -> dict:
        return {"configurable": {"thread_id": thread_id}}

    def _result(self, state: dict, thread_id: str) -> dict:
        snap = self.graph.get_state(self._cfg(thread_id))
        out = dict(state)
        out["thread_id"] = thread_id
        out["awaiting_approval"] = bool(snap.next) and snap.next[0] == "execute"
        out["total_ms"] = round((time.perf_counter() - self._ctx.get(thread_id, {}).get("t0", time.perf_counter())) * 1000, 2)
        return out

    def _plan_ctx(self, config) -> dict:
        return self._ctx.setdefault(config["configurable"]["thread_id"], {"t0": time.perf_counter()})

    # ------------------------------------------------------------------ nodes
    def detect(self, s: IncidentState) -> dict:
        t0 = time.perf_counter()
        inc = Incident(0, s["kind"], self.sim.now, s["text"], s.get("data") or {}, None)
        sig = signature(inc, self.sim)
        r = None if s["kind"] in ROUTINE else self.memory.lookup_reflex(sig)
        path, strat = ("learned", dict(r["strategy"])) if r else ("reflex", dict(DEFAULT))
        return {"signature": sig, "path": path, "strategy": strat,
                **_step("detect", t0, f"{sig}: {'learned reflex ' + strat.get('objective', '') if r else 'new, fast reflex'}")}

    def navigate(self, s: IncidentState) -> dict:
        t0 = time.perf_counter()
        sim, w = self.sim, self.sim.world
        unreachable = [f.id for f in w.fields.values() if w.dist(w.depot, f.entry) is None]
        stuck = [tr.id for tr in sim.tractors.values()
                 if not tr.broken and tr.cur is not None and w.dist(tr.pos, tr.cur.target) is None]
        nav = {"closed": list(w.blocked_names), "unreachable": unreachable, "stuck": stuck}
        for name in nav["closed"]:
            self.memory.set_fact(f"route.{name}", "CLOSED, A* avoids it", "navigation", sim.now)
        return {"nav": nav, **_step("navigate", t0, f"closed={nav['closed'] or 'none'}, unreachable={unreachable or 'none'}")}

    def plan(self, s: IncidentState, config) -> dict:
        t0 = time.perf_counter()
        plan, _ = self.sim.propose(s["strategy"])
        self._plan_ctx(config)["plan"] = plan
        sc = score(self.sim, plan)
        return {"projected": {k: sc[k] for k in ("on_time", "total", "weighted", "high_ok", "high_total", "travel")},
                **_step("plan", t0, f"[{s['strategy'].get('objective')}] {sc['on_time']}/{sc['total']} on time, "
                                    f"high {sc['high_ok']}/{sc['high_total']}")}

    def safety_check(self, s: IncidentState, config) -> dict:
        t0 = time.perf_counter()
        ctx = self._plan_ctx(config)
        rep = safety.check_plan(self.sim, ctx["plan"])
        ctx["report"] = rep
        return {"safety_status": rep["status"], "hard": list(rep["hard"]), "warnings": list(rep["warnings"]),
                **_step("safety", t0, f"{rep['status'].upper()}: {len(rep['hard'])} hard, {len(rep['warnings'])} warnings")}

    def _after_safety(self, s: IncidentState) -> str:
        if not s.get("hard"):
            return "execute"
        if s.get("strategy") != DEFAULT and s.get("attempts", 0) < 2:
            return "fallback"
        return "hold"

    def fallback(self, s: IncidentState) -> dict:
        t0 = time.perf_counter()
        return {"strategy": dict(DEFAULT), "path": "reflex", "attempts": s.get("attempts", 0) + 1,
                **_step("fallback", t0, "safety vetoed the strategy, retrying with the default objective")}

    def hold(self, s: IncidentState) -> dict:
        t0 = time.perf_counter()
        return {"outcome": "held", **_step("hold", t0, "no safe plan, current tasks kept, supervisor notified")}

    def execute(self, s: IncidentState, config) -> dict:
        t0 = time.perf_counter()
        ctx = self._plan_ctx(config)
        exp = self.sim.commit(ctx["plan"], ctx["report"], s["text"], None,
                              {"path": s["path"], "engine": "langgraph", "agent_strategy": s["strategy"]})
        return {"plan_version": exp["version"], "outcome": "executed",
                **_step("execute", t0, f"plan v{exp['version']} sent to tractors")}

    def _after_execute(self, s: IncidentState) -> str:
        wants = self.deliberate_enabled and s["path"] == "reflex" and s["kind"] not in ROUTINE
        return "deliberate" if wants else "end"

    def deliberate(self, s: IncidentState, config) -> dict:
        t0 = time.perf_counter()
        sim = self.sim
        cur_plan, _ = sim.propose(s["strategy"])
        cur = score(sim, cur_plan)
        cands = []
        for obj in STRATEGY_OBJECTIVES:
            plan, rep = sim.propose({"objective": obj})
            cands.append({"objective": obj, "score": score(sim, plan), "hard": len(rep["hard"]), "_plan": plan, "_rep": rep})
        safe = [c for c in cands if not c["hard"]]
        pick = self.advisor({"current": cur, "candidates": [{k: v for k, v in c.items() if not k.startswith("_")} for c in safe]}) \
            if self.advisor and safe else {}
        if pick.get("objective"):
            chosen = next((c for c in safe if c["objective"] == pick["objective"]), safe[0])
            rationale, source = pick.get("rationale", ""), pick.get("source", "advisor")
        else:
            chosen = max(safe, key=lambda c: (c["score"]["weighted"], c["score"]["high_ok"], -c["score"]["travel"])) if safe else None
            rationale, source = "best shared score among safe strategies", "rules"
        gain = better(chosen["score"], cur) if chosen else 0.0
        ctx = self._plan_ctx(config)
        if chosen and gain > 0:
            ctx["plan"], ctx["report"] = chosen["_plan"], chosen["_rep"]
        winner = {"objective": chosen["objective"]} if chosen and gain >= 0 else dict(s["strategy"])
        return {"deliberation": {"winner": winner, "gain": round(gain, 3), "source": source, "rationale": rationale,
                                 "candidates": {c["objective"]: c["score"]["weighted"] for c in cands}},
                **_step("deliberate", t0, f"{source} tried {len(cands)} strategies, winner {winner.get('objective')} (gain {gain:+.2f})")}

    def improve(self, s: IncidentState, config) -> dict:
        t0 = time.perf_counter()
        ctx = self._plan_ctx(config)
        rep = safety.check_plan(self.sim, ctx["plan"])          # re-checked before anything moves
        if rep["hard"]:
            return {**_step("improve", t0, "better plan failed the re-check, reflex plan stays")}
        exp = self.sim.commit(ctx["plan"], rep, s["text"], None, {"path": "deliberate", "engine": "langgraph"})
        return {"plan_version": exp["version"], "outcome": "improved", "path": "deliberate",
                **_step("improve", t0, f"improved plan v{exp['version']} passed safety and was sent")}

    def learn(self, s: IncidentState) -> dict:
        t0 = time.perf_counter()
        d = s.get("deliberation") or {}
        winner = d.get("winner") or s["strategy"]
        self.memory.learn_reflex(s["signature"], winner, d.get("source", "rules"), d.get("gain", 0.0),
                                 sum(x["ms"] for x in s.get("trace", [])), d.get("rationale", ""), self.sim.now)
        return _step("learn", t0, f"saved reflex {s['signature']} -> {winner.get('objective')}")


def llm_advisor(sim, memory: SharedMemory | None = None) -> Advisor:
    """Advisor for the deliberate node that asks an LLM (Claude first, then the usual failover chain).

    The LLM only *chooses* among strategies that were already simulated and passed safety.
    If no provider is configured or the call fails, it returns {} and the graph falls back to rules."""
    from .llm_tools import config as llm_config, run_tools

    def advise(ctx: dict) -> dict:
        if not llm_config():
            return {}
        picked: dict = {}
        objectives = [c["objective"] for c in ctx["candidates"]]

        def submit(objective="on_time", rationale=""):
            picked.update({"objective": objective, "rationale": rationale})
            return {"submitted": True}

        tools = [
            {"name": "recall", "description": "Search shared memory: past incidents, learned reflexes, operator policy",
             "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
             "fn": lambda query="": (memory.search(query) if memory else [])},
            {"name": "submit_strategy", "description": "Choose one of the simulated, safety-checked strategies (final answer)",
             "parameters": {"type": "object", "properties": {"objective": {"type": "string", "enum": objectives},
                                                             "rationale": {"type": "string"}}, "required": ["objective", "rationale"]},
             "fn": submit},
        ]
        user = (f"Current plan outcome: {ctx['current']}\nSafe candidate strategies with projected outcomes: "
                f"{[{'objective': c['objective'], **{k: c['score'][k] for k in ('on_time', 'weighted', 'high_ok', 'travel')}} for c in ctx['candidates']]}\n"
                "Pick the strategy that protects high-priority work first, then total on-time work, then travel.")
        run_tools("You are the Planner agent of an autonomous tractor fleet. You never drive machines; you only choose a strategy.",
                  user, tools, max_steps=4, stop_tool="submit_strategy")
        return picked if picked.get("objective") in objectives else {}

    return advise
