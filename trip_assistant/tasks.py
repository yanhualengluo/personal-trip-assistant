"""Durable V2 turn boundaries. Checkpoints contain data, never clients or credentials."""

import sqlite3
from contextlib import ExitStack, closing, contextmanager
from datetime import date
from hashlib import sha256
from typing import Annotated, Literal, TypedDict

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import Field, HttpUrl, model_validator

from .domain import Adjustment, Changes, Creation, Draft, Identifier, Schema, TripError
from .harness import constraints, draft_key, evidence, execution, research_store
from .planning import TripService
from .retrieval import Library
from .storage import Repository

router = APIRouter(prefix="/v2", tags=["TravelAgent V2"])
bearer = HTTPBearer(auto_error=False)


class Task(Schema):
    create: Creation | None = None
    adjust: Adjustment | None = None
    changes: Changes | None = None
    restore_version: int | None = Field(None, ge=1)
    trip_id: Identifier | None = None
    draft_id: Identifier | None = None
    compare_day: int | None = Field(None, ge=1)
    retrieve: bool = True
    travel_date: date | None = None

    @model_validator(mode="after")
    def operation(self):
        if (
            sum(
                x is not None
                for x in (self.create, self.adjust, self.changes, self.restore_version)
            )
            != 1
        ):
            raise ValueError("请选择创建、文字调整、结构化调整或恢复版本中的一种")
        if self.create and (self.trip_id or self.draft_id) or not self.create and not self.trip_id:
            raise ValueError("仅调整已有行程时指定行程编号")
        if self.restore_version and self.draft_id:
            raise ValueError("恢复历史版本时请只指定正式行程编号")
        return self


class Decision(Schema):
    action: Literal["confirm", "discard", "retry"]
    draft_id: Identifier | None = None


class State(TypedDict, total=False):
    request: dict
    ledger: list
    context: dict
    result: dict
    options: dict
    decision: str
    status: str
    base: int
    plan: list[str]


def digest(text):
    return sha256(text.encode()).hexdigest()


@contextmanager
def resources(settings, owner):
    root = settings.state_dir / owner
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        # Single local deployment, one writer per tenant even with multiple server workers.
        lock = stack.enter_context(
            closing(sqlite3.connect(root / "lock.sqlite", timeout=2, check_same_thread=False))
        )
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            raise TripError("task_busy", "该用户的任务正在处理，请稍后重试。", 409) from error
        if settings.postgres_dsn:
            import psycopg
            from langgraph.checkpoint.postgres import PostgresSaver

            dsn = settings.postgres_dsn.get_secret_value()
            db = stack.enter_context(psycopg.connect(dsn, autocommit=True, connect_timeout=5))
            saver = stack.enter_context(PostgresSaver.from_conn_string(dsn))
            saver.setup()
        else:
            db = stack.enter_context(
                closing(
                    sqlite3.connect(
                        root / "memory.sqlite", isolation_level=None, check_same_thread=False
                    )
                )
            )
            saver = stack.enter_context(
                SqliteSaver.from_conn_string(str(root / "checkpoints.sqlite"))
            )
        client = stack.enter_context(httpx.Client(timeout=8, trust_env=False))
        library = Library(db, owner, settings, client)
        repo = Repository(f"sqlite:///{root / 'trips.sqlite'}")
        stack.callback(repo.close)
        repo.initialize()
        yield library, saver, repo


def workflow(svc, library, saver, key):
    def prepare(state):
        task = Task.model_validate(state["request"])
        item = task.create or task.adjust
        base = svc.repository.current(task.trip_id)[0] if task.trip_id else 0
        messages = []
        if item:
            if item.clarification_id:
                scope = (
                    svc.creation_scope(item)
                    if task.create
                    else f"draft:{task.draft_id}"
                    if task.draft_id
                    else None
                )
                messages, _ = svc.chat_history(
                    item, task.trip_id, base, scope, (task.create.city or "") if task.create else ""
                )
            messages = [*messages, {"role": "user", "content": item.request}]
        stages = []
        if item and task.retrieve:
            stages.append("recall")
        stages.append("execute")
        if task.compare_day:
            stages.append("compare")
        return {
            "plan": stages,
            "ledger": constraints(messages),
            "base": base,
        }

    def recall(state):
        task = Task.model_validate(state["request"])
        item = task.create or task.adjust
        query = f"{task.create.city or ''} {item.request}" if task.create else item.request
        city = task.create.city if task.create else None
        guides = library.search(query, day=task.travel_date, limit=3, city=city, grounded=True)
        experiences = library.search(query, history=True, limit=2)
        return {
            "context": {
                "preferences": library.preferences()[:12],
                "history": experiences["hits"],
                "references": guides["hits"],
                "degraded": sorted(library.degraded),
            }
        }

    def execute(state):
        task = Task.model_validate(state["request"])
        if task.trip_id and svc.repository.current(task.trip_id)[0] != state["base"]:
            raise TripError("stale_version", "行程已更新，请重新提交调整。", 409)
        if saved := svc.repository.draft_for_task(key):
            return {"result": {"draft": saved.model_dump(mode="json")}, "status": saved.status}
        store = research_store.set((library, task.travel_date) if task.retrieve else False)
        ctx = evidence.set(state.get("context"))
        token = draft_key.set(key)
        try:
            if task.create:
                result = svc.create_in_chat(task.create)
            elif task.adjust:
                result = (
                    svc.revise_in_chat(task.trip_id, task.draft_id, task.adjust)
                    if task.draft_id
                    else svc.adjust(task.trip_id, task.adjust)
                )
            else:
                draft = (
                    svc.restore(task.trip_id, task.restore_version)
                    if task.restore_version
                    else (
                        svc.change_draft(task.trip_id, task.draft_id, task.changes)
                        if task.draft_id
                        else svc.change(task.trip_id, task.changes)
                    )
                )
                return {"result": {"draft": draft.model_dump(mode="json")}, "status": draft.status}
            return {
                "result": {
                    k: v for k, v in result.model_dump(mode="json").items() if v is not None
                },
                "status": result.draft.status if result.draft else result.status,
            }
        finally:
            research_store.reset(store)
            evidence.reset(ctx)
            draft_key.reset(token)

    def compare(state):
        draft = state["result"]["draft"]
        day = state["request"].get("compare_day")
        if not day:
            return {}
        if day > Draft.model_validate(draft).result.trip.day_count:
            return {"options": {"options": [], "reason": "行程中没有指定日期"}}
        from fastapi.encoders import jsonable_encoder

        return {"options": jsonable_encoder(svc.candidates(draft["trip_id"], day, draft["id"]))}

    def review(state):
        draft = state["result"]["draft"]
        action = interrupt({"draft_id": draft["id"], "status": state["status"]})
        return {"decision": action}

    def commit(state):
        draft = state["result"]["draft"]
        ids = (draft["trip_id"], draft["id"])
        if state["decision"] == "confirm":
            saved = svc.repository.confirm(*ids)
        else:
            svc.repository.discard(*ids)
            saved = svc.repository.draft(*ids)
        return {
            "status": saved.status,
            "result": {**state["result"], "draft": saved.model_dump(mode="json")},
        }

    def remember(state):
        if state["status"] == "confirmed":
            draft = Draft.model_validate(state["result"]["draft"])
            trip = draft.result.trip
            places = "、".join(
                a.place.name for day in (trip, *trip.additional_days) for a in day.activities
            )
            library.put(
                "experience",
                draft.id,
                f"{trip.date} {trip.city} 已确认计划 {trip.title} {places[:600]}",
            )
        return {}

    graph = StateGraph(State)
    for node in (prepare, recall, execute, compare, review, commit, remember):
        graph.add_node(node)
    graph.add_edge(START, "prepare")
    graph.add_conditional_edges("prepare", lambda s: s["plan"][0])
    graph.add_edge("recall", "execute")
    graph.add_conditional_edges(
        "execute",
        lambda s: (
            END if "draft" not in s["result"] else "compare" if "compare" in s["plan"] else "review"
        ),
    )
    graph.add_edge("compare", "review")
    graph.add_edge("review", "commit")
    graph.add_edge("commit", "remember")
    graph.add_edge("remember", END)
    return graph.compile(checkpointer=saver)


def identity(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if not credentials or len(credentials.credentials) < 32:
        raise TripError("access_required", "请提供个人访问令牌。", 401)
    return digest(credentials.credentials)


def run(request, owner, task_id, *, task=None, decision=None):
    app = request.app.state
    key = digest(owner + "/" + task_id)
    config = {"configurable": {"thread_id": key}}
    with resources(app.settings, owner) as (library, saver, repo):
        shared = app.service
        svc = TripService(repo, shared.travel_data, shared.agent, scheduler=shared.scheduler)
        graph = workflow(svc, library, saver, key)

        def advance(payload):
            if svc.agent is None:
                return graph.invoke(payload, config)
            with execution(svc.agent, key[:32]):
                return graph.invoke(payload, config)

        point = graph.get_state(config)
        values = point.values
        if task:
            data = task.model_dump(mode="json", exclude_unset=True)
            if not values:
                if repo.draft_for_task(key):
                    raise TripError(
                        "checkpoint_missing",
                        "该任务已有草稿，但检查点不可用。请恢复原存储或换用新编号。",
                        409,
                    )
                advance({"request": data})
            elif values["request"] != data:
                raise TripError("task_conflict", "此任务编号已用于其他请求。", 409)
        elif not values:
            raise TripError("task_missing", "找不到该任务。", 404)
        elif decision:
            draft = values.get("result", {}).get("draft", {})
            if decision.action == "retry":
                if point.next and not point.interrupts:
                    advance(None)
            elif not draft or draft["id"] != decision.draft_id:
                raise TripError("wrong_draft", "请核对待确认的草稿。", 409)
            elif point.interrupts:
                if decision.action == "confirm" and values["status"] != "pending":
                    raise TripError("draft_not_confirmable", "请先处理行程冲突。", 409)
                if (
                    decision.action == "confirm"
                    and repo.current(draft["trip_id"])[0] != draft["base_version"]
                ):
                    raise TripError("stale_draft", "已有更新版本，请放弃旧草稿后重新调整。", 409)
                advance(Command(resume=decision.action))
            elif values.get("decision") != decision.action:
                raise TripError("decision_conflict", "当前任务无法执行该操作。", 409)
        point = graph.get_state(config)
        values = dict(point.values)
        values.pop("request", None)
        if point.next:
            values["status"] = "awaiting_confirmation" if point.interrupts else "interrupted"
        return {"task_id": task_id, "next": point.next, **values}


@router.post("/tasks/{task_id}")
def start(task_id: Identifier, task: Task, request: Request, owner=Depends(identity)):
    return run(request, owner, task_id, task=task)


@router.get("/tasks/{task_id}")
def inspect_task(task_id: Identifier, request: Request, owner=Depends(identity)):
    return run(request, owner, task_id)


@router.get("/tasks/{task_id}/replay")
def replay(task_id: Identifier, request: Request, owner=Depends(identity)):
    """Inspect persisted transitions without re-running a model or confirming anything."""
    key = digest(owner + "/" + task_id)
    with resources(request.app.state.settings, owner) as (library, saver, repo):
        graph = workflow(request.app.state.service, library, saver, key)
        points = list(graph.get_state_history({"configurable": {"thread_id": key}}))
        if not points:
            raise TripError("task_missing", "找不到该任务。", 404)
        states = [
            {
                "step": p.metadata.get("step"),
                "next": p.next,
                "status": p.values.get("status"),
                "error": any(t.error for t in p.tasks),
            }
            for p in reversed(points)
        ]
        latest = points[0].values
        return {
            "task_id": task_id,
            "timeline": states,
            "request": latest.get("request"),
            "execution": latest.get("result", {}).get("context", {}).get("execution"),
        }


@router.post("/tasks/{task_id}/resume")
def resume(task_id: Identifier, decision: Decision, request: Request, owner=Depends(identity)):
    return run(request, owner, task_id, decision=decision)


@router.get("/trips")
def trips(request: Request, owner=Depends(identity)):
    with resources(request.app.state.settings, owner) as (_, _, repo):
        return repo.list_trips()


@router.get("/trips/{trip_id}/versions")
def versions(trip_id: Identifier, request: Request, owner=Depends(identity)):
    with resources(request.app.state.settings, owner) as (_, _, repo):
        return repo.versions(trip_id)


@router.get("/trips/{trip_id}/versions/{number}")
def snapshot(trip_id: Identifier, number: int, request: Request, owner=Depends(identity)):
    with resources(request.app.state.settings, owner) as (_, _, repo):
        return repo.version(trip_id, number)


class Record(Schema):
    value: str = Field(min_length=1, max_length=1200)
    version: int = Field(0, ge=0)


class Document(Record):
    source: HttpUrl
    expires: date


def memory(request: Request, owner=Depends(identity)):
    with resources(request.app.state.settings, owner) as (library, _, _):
        yield library


Store = Annotated[Library, Depends(memory)]


@router.put("/preferences/{key}")
def preference(key: Identifier, item: Record, store: Store):
    return {"version": store.put("preference", key, item.value, item.version)}


@router.get("/preferences")
def preferences(store: Store):
    return store.preferences()


@router.delete("/preferences/{key}", status_code=204)
def forget(key: Identifier, version: int, store: Store):
    store.forget(key, version)


@router.put("/knowledge/{key}")
def index(key: Identifier, item: Document, store: Store):
    return {
        "version": store.put(
            "document", key, item.value, item.version, str(item.source), item.expires
        )
    }


@router.get("/search")
def search(query: str, store: Store, day: date | None = None, history: bool = False):
    return store.search(query, day=day, history=history)
