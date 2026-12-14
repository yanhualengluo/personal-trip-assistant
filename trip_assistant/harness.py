"""Per-turn execution budget, bounded observations and optional metadata-only tracing."""

import asyncio
import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from time import perf_counter
from uuid import uuid4

from .domain import TripError

# These values are scoped to an invocation, never attached to the shared TripAgent.
evidence = ContextVar("evidence", default=None)
research_store = ContextVar("research_store", default=None)
draft_key = ContextVar("draft_key", default=None)
active = ContextVar("execution", default=None)


def compact(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def estimate(data):
    # A conservative estimate for mixed Chinese and JSON, not provider billing data.
    text = compact(data)
    return (len(text.encode()) + len(text) + 3) // 4 + 8


def observation(data, limit=900):
    if estimate(data) <= limit:
        return compact(data)
    if isinstance(data, list):
        kept = []
        for item in data:
            if estimate([*kept, item]) > limit:
                break
            kept.append(item)
        if kept:
            return compact({"truncated": True, "items": kept, "total": len(data)})
    if isinstance(data, dict):
        data = {k: v for k, v in data.items() if k not in ("paths", "geometry", "polyline")}
        if estimate(data) <= limit:
            return compact(data)
    return compact({"truncated": True, "excerpt": compact(data)[: limit // 2]})


def constraints(history):
    """Extractive, user-only ledger. Later explicit corrections supersede scalar facts."""
    facts = {}
    for message in history:
        if message["role"] != "user":
            continue
        for clause in re.split(r"[。\n；，,]", message["content"]):
            if not (text := clause.strip()):
                continue
            day = re.search(r"第[\d一二三四五六七八九十]+天", text)
            scope = day[0] if day else ""
            for kind, pattern in (
                ("预算", r"预算|经费|元以内"),
                ("返程", r"最晚|返程|前结束"),
                ("交通", r"出行方式选择|只坐|只走|不要坐|全程"),
                ("偏好", r"过敏|忌口|不吃|不走|避免"),
                ("行程", r"必去|一定|必须|预约|预订|取消|不能|改成|改为|不要|出发|用餐"),
            ):
                if re.search(pattern, text):
                    key = scope + kind if kind in ("预算", "返程", "交通") else text
                    facts.pop(key, None)
                    facts[key] = text
                    break
    return list(dict.fromkeys(facts.values()))


def context_notes(history, window):
    facts = constraints([m for m in history if m not in window])
    omitted = [m["content"][:90] for m in history if m["role"] == "user" and m not in window]
    notes = {}
    if omitted:
        notes["历史摘录"] = omitted[-6:]
        critical = [f for f in facts if re.search("预约|预算|过敏|必去|最晚", f)]
        chosen = set(critical[-8:] + facts[-(12 - min(len(critical), 8)) :])
        notes["用户约束（按时间顺序，以最后更正为准）"] = [f[:120] for f in facts if f in chosen]
    return notes


def tracer(settings):
    if settings.langfuse_url and settings.langfuse_public_key and settings.langfuse_secret_key:
        from langfuse import Langfuse

        return Langfuse(
            base_url=str(settings.langfuse_url).rstrip("/"),
            public_key=settings.langfuse_public_key.get_secret_value(),
            secret_key=settings.langfuse_secret_key.get_secret_value(),
        )


@dataclass
class Execution:
    limit: int
    client: object = None
    trace_id: str = field(default_factory=lambda: uuid4().hex)
    events: list = field(default_factory=list)
    skills: list = field(default_factory=list)
    examples: list = field(default_factory=list)
    cache: dict = field(default_factory=dict)
    strategy: str = "single"
    research: str | None = None
    sources: list = field(default_factory=list)
    max_calls: int = 5
    calls: int = 0
    version: str = "v2"
    used: int = 0
    output_limit: int = 3000
    usage: dict | None = None

    def report(self):
        return {
            "strategy": self.strategy,
            "research": self.research,
            "sources": self.sources,
            "trace_id": self.trace_id,
            "tokens": self.used,
            "budget": self.limit,
            "events": list(self.events),
            "skills": self.skills,
            "calls": self.calls,
            "prompt": self.version,
            "examples": self.examples,
        }

    @contextmanager
    def span(self, name, model=None, kind="tool"):
        begin = perf_counter()
        parent = parent_span.get()
        span = None
        kind = "generation" if model else kind
        event = {
            "name": name,
            "kind": kind,
            "id": uuid4().hex[:16],
            "parent": parent[0] if parent else None,
            "prompt": self.version,
        }
        if self.client:
            with suppress(Exception):
                ancestor = parent[1] if parent else None
                span = (ancestor or self.client).start_observation(
                    name=name,
                    as_type=kind,
                    **({} if ancestor else {"trace_context": {"trace_id": self.trace_id}}),
                    **({"model": model} if model else {}),
                )
        token = parent_span.set((event["id"], span))
        try:
            yield event
        except Exception as exc:
            event["error"] = getattr(exc, "code", type(exc).__name__)
            raise
        finally:
            parent_span.reset(token)
            event["ms"] = round((perf_counter() - begin) * 1000, 2)
            self.events.append(event)
            if span:
                with suppress(Exception):
                    span.update(
                        metadata=event,
                        level="ERROR" if "error" in event else "DEFAULT",
                        **({"usage_details": self.usage} if model and self.usage else {}),
                    )
                    span.end()

    def complete(self, model, messages, tools):
        if self.calls >= self.max_calls:
            raise TripError("model_call_budget", "已达到本次模型调用上限，未继续请求。", 422)
        prompt = estimate([messages, tools])
        self.output_limit = min(3000, self.limit - self.used - prompt)
        if self.output_limit < 64:
            raise TripError("token_budget", "本轮模型预算已用完，请分步调整或提高预算。", 422)
        self.usage = None
        with self.span("interpret", getattr(model, "model", type(model).__name__)) as event:
            self.calls += 1
            answer = model.complete(messages, tools=tools)
            event.update(
                self.usage or {"input": prompt, "output": estimate(answer)},
                estimated=self.usage is None,
            )
            self.used += event["input"] + event["output"]
            if self.used > self.limit:
                raise TripError("token_budget", "本轮模型预算已用完，尚未提交草稿。", 422)
            return answer


parent_span = ContextVar("parent_span", default=None)


@contextmanager
def execution(agent, trace_id=None):
    run = Execution(
        agent.token_budget or 120_000,
        agent.tracer,
        trace_id=trace_id or uuid4().hex,
        max_calls=agent.settings.model_calls,
        version=agent.settings.prompt_version,
    )
    token = active.set(run)
    try:
        with run.span("trip_task", kind="span"):
            yield run
    finally:
        active.reset(token)


def metered(fn):
    @wraps(fn)
    def invoke(self, *args, **kwargs):
        strategy = kwargs.pop("strategy", None) or self.settings.agent_strategy

        def plan(run):
            def solve():
                with run.span("planning_agent", kind="agent"):
                    return fn(self, *args, **kwargs)

            if strategy == "single":
                return solve()
            from .team import supervise

            run.strategy = strategy
            messages = args[2] if len(args) > 2 else kwargs["conversation"]
            maps = args[1] if len(args) > 1 else kwargs["maps"]
            with run.span("supervisor_agent", kind="agent"):
                return supervise(self, run, messages, maps.city, solve)

        run = active.get()
        if run:
            if parent_span.get() and kwargs.get("batch"):
                return fn(self, *args, **kwargs)
            state = plan(run)
        else:
            with execution(self) as run:
                state = plan(run)
        state["execution"] = run.report()
        return state

    return invoke


def concurrent_reads(keys, read, settings):
    """Cache successful reads within this task only. Preserve original tool result order."""
    run = active.get()
    out = {}
    missing = []
    for idx, key in keys.items():
        expires, value = run.cache.get(key, (0, None))
        if expires > perf_counter():
            out[idx] = value
        else:
            missing.append((idx, key))

    def fetch(idx, key):
        try:
            with run.span("map_search"):
                value = read(*key)
            return idx, value
        except TripError as error:
            return idx, error

    async def parallel():
        # The shared provider owns the thread-safe HTTPX pool, rate limiting and retries.
        return await asyncio.gather(*(asyncio.to_thread(fetch, i, k) for i, k in missing))

    if len(missing) > 1 and settings.parallel_tools:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            results = asyncio.run(parallel())
        else:
            from contextvars import copy_context

            with ThreadPoolExecutor(max_workers=1) as pool:
                results = pool.submit(copy_context().run, asyncio.run, parallel()).result()
    else:
        results = [fetch(i, k) for i, k in missing]
    for idx, value in results:
        if not isinstance(value, Exception):
            run.cache[keys[idx]] = (perf_counter() + settings.cache_ttl, value)
        out[idx] = value
    return out
