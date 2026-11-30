# Incident pipeline as a LangGraph graph

Generated with `python scripts/langgraph_demo.py --mermaid`.

```mermaid
graph TD;
	__start__([<p>__start__</p>]):::first
	detect(detect)
	navigate(navigate)
	plan(plan)
	safety(safety)
	fallback(fallback)
	hold(hold)
	execute(execute)
	deliberate(deliberate)
	improve(improve)
	learn(learn)
	__end__([<p>__end__</p>]):::last
	__start__ --> detect;
	deliberate -.-> improve;
	deliberate -.-> learn;
	detect -.-> navigate;
	detect -.-> plan;
	execute -. &nbsp;end&nbsp; .-> __end__;
	execute -.-> deliberate;
	fallback --> plan;
	improve --> learn;
	navigate --> plan;
	plan --> safety;
	safety -.-> execute;
	safety -.-> fallback;
	safety -.-> hold;
	hold --> __end__;
	learn --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc

```
