"""Optional LangGraph supervisor. Research has a single read-only capability."""

import sqlite3
from contextlib import closing
from typing import Literal, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph
from pydantic import Field

from .domain import Schema, TripError
from .harness import compact, evidence, research_store
from .prompts import POLICY, external
from .retrieval import Library


class Research(Schema):
    query: str = Field(min_length=1, max_length=140)
    focus: Literal["admission", "attractions", "transport", "food"]


class Shared(TypedDict, total=False):
    request: str
    findings: dict
    answer: dict
    route: str


def supervise(agent, run, messages, city, solve):
    def dispatch(state):
        allowed = agent.settings.allowed_tools
        if run.max_calls - run.calls <= 1 or run.limit - run.used < 4096:
            run.research = "budget"
            return {"route": "planning"}
        if research_store.get() is False or allowed is not None and "research_trip" not in allowed:
            run.research = "disabled"
            return {"route": "planning"}
        return {"route": "research"}

    def research(state):
        try:
            with run.span("research_agent", kind="agent"):
                instruction = (
                    POLICY
                    + "你负责调研。仅用 research_trip 提交一个旅游资料查询，优先核查预约、地点或出行方式，不做行程变更。"
                )
                tool = {
                    "type": "function",
                    "function": {
                        "name": "research_trip",
                        "description": "查询旅行知识库",
                        "parameters": Research.model_json_schema(),
                    },
                }
                answer = run.complete(
                    agent.model,
                    [
                        {"role": "system", "content": instruction},
                        {
                            "role": "user",
                            "content": compact(
                                {"request": state["request"], "city": external(city)}
                            ),
                        },
                    ],
                    [tool],
                )
                action = answer["tool_calls"][0]["function"]
                if action["name"] != "research_trip":
                    raise ValueError("unexpected research tool")
                spec = Research.model_validate_json(action["arguments"])
                with run.span("research_trip"):
                    if scoped := research_store.get():
                        library, day = scoped
                        sources = library.search(
                            spec.query, city=city, day=day, grounded=True, limit=3
                        )["hits"]
                    else:
                        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
                            settings = agent.settings.model_copy(
                                update={
                                    "postgres_dsn": None,
                                    "embedding_url": None,
                                    "reranker_url": None,
                                    "retrieval_strategy": "hybrid",
                                }
                            )
                            sources = Library(db, "local", settings, None).search(
                                spec.query, city=city, grounded=True, limit=3
                            )["hits"]
                    findings = state["findings"]
                    merged = {r["id"]: r for r in [*findings.get("references", []), *sources]}
                    run.research = "complete" if merged else "empty"
                    return {
                        "findings": {
                            **findings,
                            "focus": spec.focus,
                            "references": list(merged.values())[:5],
                        }
                    }
        except (TripError, KeyError, ValueError, IndexError, TypeError, httpx.HTTPError):
            run.research = "fallback"
            return {"findings": state["findings"]}

    def planning(state):
        token = evidence.set(state["findings"])
        try:
            return {"answer": solve()}
        finally:
            evidence.reset(token)

    def aggregate(state):
        result = state["answer"]
        run.sources = [
            {"id": r["id"], "source": r["source"]} for r in state["findings"].get("references", [])
        ]
        run.events.append(
            {
                "name": "aggregate",
                "kind": "decision",
                "outcome": "draft"
                if result.get("result")
                else "form"
                if result.get("trip_form")
                else "clarification",
                "sources": [r["id"] for r in state["findings"].get("references", [])],
            }
        )
        return {"answer": result}

    graph = StateGraph(Shared)
    for node in (dispatch, research, planning, aggregate):
        graph.add_node(node)
    graph.add_edge(START, "dispatch")
    graph.add_conditional_edges("dispatch", lambda state: state["route"])
    graph.add_edge("research", "planning")
    graph.add_edge("planning", "aggregate")
    graph.add_edge("aggregate", END)
    inputs = {"request": messages[-1]["content"], "findings": evidence.get() or {}}
    return graph.compile(checkpointer=False).invoke(inputs)["answer"]
