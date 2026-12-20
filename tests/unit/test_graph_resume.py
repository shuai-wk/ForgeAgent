"""D7 compatibility probe only. No business effect is performed by this graph."""

from typing import TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context


class Approval(TypedDict, total=False):
    plan: str
    approved: bool


def test_attempt_change_does_not_change_approval_thread():
    visits = []

    def approve(state, config: RunnableConfig):
        visits.append(config["configurable"]["attempt"])
        return {"approved": interrupt("approve?")}

    graph = StateGraph(Approval)
    graph.add_node("approve", approve)
    graph.add_edge(START, "approve")
    graph.add_edge("approve", END)
    compiled = graph.compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "approval-1", "attempt": 1}}
    with tracing_context(enabled=False):
        compiled.invoke({"plan": "fixed"}, config)
        accepted = compiled.get_state(config)
        assert accepted.interrupts and accepted.config["configurable"]["checkpoint_id"]
        assert not compiled.get_state({"configurable": {"thread_id": "attempt-2"}}).values
        resume = {"configurable": {**accepted.config["configurable"], "attempt": 2}}
        result = compiled.invoke(Command(resume=True), resume)
        assert result == {"plan": "fixed", "approved": True}
        assert visits == [1, 2]
        assert compiled.get_state(accepted.config).values == {"plan": "fixed"}
        rollback = {"configurable": {"thread_id": "rollback-1", "attempt": 3}}
        compiled.invoke(dict(accepted.values), rollback)
        assert compiled.get_state(rollback).interrupts
        assert compiled.get_state(config).values["approved"]
