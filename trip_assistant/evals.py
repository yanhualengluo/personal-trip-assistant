"""Offline JSONL regression runner. No live model, map credentials or user database."""

import argparse
import json
import os
import tempfile
from hashlib import sha256
from math import ceil
from pathlib import Path
from statistics import mean
from time import perf_counter, sleep
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from pydantic import HttpUrl, SecretStr

from .api import create_app
from .config import Settings
from .demo import (
    ADJUST_EXAMPLE,
    CREATE_EXAMPLE,
    MULTIDAY_EXAMPLE,
    MULTIDAY_REVISION_EXAMPLE,
    DemoChat,
    DemoMap,
    sample_trip,
)
from .maps import Amap

CASES = [
    {"id": "schedule", "group": "planning", "departure": "12:00", "expected": "pending"},
    {"id": "missed_booking", "group": "planning", "departure": "13:00", "expected": "blocked"},
    {"id": "day_scope", "group": "replanning"},
    {"id": "shared_cap", "group": "budget", "cents": 40000},
    {"id": "clarify", "group": "dialogue", "reply": "60分钟"},
    {"id": "timeout", "group": "tool"},
    {"id": "isolate", "group": "memory"},
    {"id": "tickets", "group": "retrieval", "query": "紫禁城如何订票", "expected": "故宫博物院"},
    {"id": "approve_once", "group": "checkpoint"},
]


def check(condition, reason):
    if not condition:
        raise AssertionError(reason)


def evaluate(client, case, stats, multi_agent):
    seen = set()

    def call(method, path, **kwargs):
        res = client.request(method, path, **kwargs)
        check(res.is_success, f"http_{res.status_code}")
        body = res.json()
        if isinstance(body, dict):
            run = (body.get("result", body).get("context") or {}).get("execution") or {}
            if run and run["trace_id"] not in seen:
                seen.add(run["trace_id"])
                stats["events"] += len(run.get("events", []))
                stats["estimated_tokens"] = (stats["estimated_tokens"] or 0) + run["tokens"]
        return body

    group = case["group"]
    if group == "planning":
        data = sample_trip().model_dump(mode="json")
        data["departure"] = case["departure"]
        draft = call("POST", "/trips", json=data)
        check(draft["status"] == case["expected"], "feasibility")
        if draft["status"] == "pending":
            show = draft["result"]["schedule"]["items"][-1]
            check(show["start"][:5] == "15:30" and show["arrival"][:5] <= "15:10", "booking")
    elif group == "scenario":
        payload = {"request": case["request"]}
        if case.get("long"):
            messages = []
            for i in range(24):
                text = "总预算300元" if i == 3 else f"第{i}轮，" + "当天想慢慢逛。" * 36
                messages.extend(
                    [{"role": "user", "content": text}, {"role": "assistant", "content": "收到。"}]
                )
            payload["clarification_id"] = (
                client.app.state.service.repository.save_creation_clarification("", messages, [])
            )
        res = call("POST", "/trips/plan", json=payload)
        metrics = res["context"]["execution"]
        stats["agent_strategy"] = metrics["strategy"]
        stats["examples"] = metrics["examples"]
        stats["prompt"] = metrics["prompt"]
        stats["research"] = metrics["research"]
        draft = res["draft"]
        expected = ["中心站", "博物馆", "咖啡馆", "剧场"]
        queries = [
            t["arguments"].get("query")
            for t in draft["trace"]
            if t["name"] == "search_places" and t["ok"]
        ]
        stats["tool_accuracy"] = sum(a == b for a, b in zip(queries, expected)) / max(
            len(queries), len(expected)
        )
        plan = draft["result"]
        stats["constraint_violation"] = int(
            not plan["schedule"]
            or plan["schedule"]["items"][-1]["start"][:5] != "15:30"
            or bool(case.get("long"))
            and plan["trip"]["total_budget_cents"] != 30000
        )
        check(not stats["constraint_violation"], "constraint")
        check(queries == expected, "wrong_lookup")
        if multi_agent:
            check(metrics["research"] in ("complete", "empty"), "research_failed")
    elif group == "budget":
        draft = call("POST", "/trips/plan", json={"request": MULTIDAY_EXAMPLE})["draft"]
        path = f"/trips/{draft['trip_id']}"
        call("POST", path + f"/drafts/{draft['id']}/confirm")
        changed = call(
            "POST",
            path + "/drafts",
            json={
                "day": 2,
                "operations": [{"type": "set_constraints", "total_budget_cents": case["cents"]}],
            },
        )
        stats["schedule_checks"] = sum(t["name"] == "validate_schedule" for t in changed["trace"])
        check(changed["result"]["trip"]["total_budget_cents"] == case["cents"], "budget_lost")
        check(changed["result"]["schedule"] == draft["result"]["schedule"], "unexpected_reschedule")
        stats["constraint_violation"] = int(changed["status"] != "pending")
        if not case.get("measure"):
            check(stats["schedule_checks"] == 1, "recomputed_days")
    elif group in ("dialogue", "replanning"):
        text = CREATE_EXAMPLE if group == "dialogue" else MULTIDAY_EXAMPLE
        draft = call("POST", "/trips/plan", json={"request": text})["draft"]
        path = f"/trips/{draft['trip_id']}"
        call("POST", path + f"/drafts/{draft['id']}/confirm")
        if group == "dialogue":
            question = call("POST", path + "/adjust", json={"request": ADJUST_EXAMPLE})
            check(question["status"] == "clarification", "clarification")
            reply = call(
                "POST",
                path + "/adjust",
                json={"request": case["reply"], "clarification_id": question["clarification_id"]},
            )
            check(reply["draft"]["status"] == "pending", "followup")
        else:
            reply = call("POST", path + "/adjust", json={"request": MULTIDAY_REVISION_EXAMPLE})
            before = draft["result"]["schedule"]
            result = reply["draft"]["result"]
            after = result["schedule"]
            check(result["trip"]["additional_days"][0]["departure"][:5] == "10:00", "target_day")
            check(
                before["items"] == after["items"]
                and before["additional_days"][1] == after["additional_days"][1],
                "unrelated_change",
            )
    elif group == "memory":
        item = {"value": "不吃辣"}
        first = call("PUT", "/v2/preferences/food", json=item)
        check(first == call("PUT", "/v2/preferences/food", json=item), "duplicate")
        check(call("GET", "/v2/preferences")[0]["value"] == item["value"], "recall")
        check(
            not call("GET", "/v2/preferences", headers={"Authorization": "Bearer " + uuid4().hex}),
            "owner",
        )
    elif group == "retrieval":
        result = call("GET", "/v2/search", params={"query": case["query"]})
        stats["recall_at_3"] = int(
            any(case["expected"] in h["text"] and h["source"] for h in result["hits"][:3])
        )
        stats["methods"] = result["methods"]
        check(not result["degraded"], "retrieval_degraded")
        check(
            result["hits"]
            and case["expected"] in result["hits"][0]["text"]
            and result["hits"][0]["source"],
            "top1",
        )
    elif group == "tool":

        def fail_once(request):
            stats["map_attempts"] += 1
            if stats["map_attempts"] == 1:
                raise httpx.ReadTimeout("fixture")
            return httpx.Response(200, json={"status": "1"})

        with httpx.Client(transport=httpx.MockTransport(fail_once)) as transport:
            check(
                Amap("fixture", transport)._get("/fixture")["status"] == "1"
                and stats["map_attempts"] == 2,
                "retry",
            )
    elif group == "checkpoint":
        task = "/v2/tasks/eval"
        data = call("POST", task, json={"create": {"request": CREATE_EXAMPLE}})
        check(data["status"] == "awaiting_confirmation", "human_gate")
        if multi_agent:
            stats["research"] = data["result"]["context"]["execution"]["research"]
            check(stats["research"] in ("complete", "empty"), "research_failed")
        choice = {"action": "confirm", "draft_id": data["result"]["draft"]["id"]}
        a = call("POST", task + "/resume", json=choice)
        b = call("POST", task + "/resume", json=choice)
        check(a == b and a["result"]["draft"]["confirmed_version"] == 1, "replay")
    else:
        raise ValueError("unknown group")


def run(case, multi_agent=False, **options):
    stats = {"events": 0, "estimated_tokens": None, "map_attempts": 0, "model_calls": 0}

    class Script(DemoChat):
        def complete(self, messages, tools=None, json_output=False):
            stats["model_calls"] += 1
            return super().complete(messages, tools, json_output)

    class TimedMap(DemoMap):
        def search(self, *args):
            if case.get("delay_ms"):
                sleep(case["delay_ms"] / 1000)
            return super().search(*args)

    failure = None
    with tempfile.TemporaryDirectory() as root:
        cfg = Settings(
            _env_file=None,
            map_provider="demo",
            database_url="sqlite://",
            log_file=Path(root) / "api.log",
        )
        # Also run unchanged V1 trees without the optional V2 settings.
        if hasattr(cfg, "state_dir"):
            cfg = cfg.model_copy(
                update=dict(
                    state_dir=Path(root),
                    postgres_dsn=None,
                    embedding_url=None,
                    reranker_url=None,
                    langfuse_url=None,
                    token_budget=None,
                )
            )
            cfg = cfg.model_copy(
                update={"agent_strategy": "supervisor" if multi_agent else "single", **options}
            )
        with TestClient(
            create_app(cfg, provider=TimedMap(), model=Script()),
            headers={"Authorization": "Bearer " + uuid4().hex},
        ) as client:
            start = perf_counter()
            try:
                evaluate(client, case, stats, multi_agent)
            except Exception as exc:
                failure = (
                    str(exc)
                    if isinstance(exc, AssertionError)
                    else getattr(exc, "code", type(exc).__name__)
                )
            elapsed = round((perf_counter() - start) * 1000, 2)
    return {
        "id": case["id"],
        "group": case["group"],
        "case_hash": sha256(json.dumps(case, sort_keys=True).encode()).hexdigest(),
        "passed": failure is None,
        "failure": failure,
        "ms": elapsed,
        "external_api_cost": 0 if case["group"] != "retrieval" or not options else None,
        **stats,
    }


def read(path):
    rows = [
        json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line.strip()
    ]
    if not rows or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("JSONL 不能为空且编号必须唯一")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("cases", "baseline", "output", "export"):
        parser.add_argument("--" + key, type=Path)
    parser.add_argument("--multi-agent", action="store_true", help="启用主管、调研和规划协作")
    parser.add_argument("--matrix", action="store_true")
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    cases = read(args.cases) if args.cases else CASES

    def dump(rows):
        return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)

    if args.matrix:
        if args.repeat < 1:
            parser.error("repeat 必须为正整数")
        rows = matrix(args.repeat)
        if args.output:
            args.output.write_text(dump(rows), encoding="utf8")
        else:
            print(dump(rows), end="")
        if any(row.get("success_rate", 1) != 1 for row in rows):
            raise SystemExit(1)
        return
    if args.export:
        args.export.write_text(dump(cases), encoding="utf8")
        return
    baseline = {row["id"]: row for row in read(args.baseline)} if args.baseline else {}
    results = []
    for case in cases:
        result = run(case, args.multi_agent)
        if args.baseline:
            old = baseline.get(case["id"])
            if not old or result["case_hash"] != old["case_hash"]:
                parser.error("基线缺少相同样例")
            result.update(
                regression=old["passed"] and not result["passed"],
                previous=old["passed"],
                delta_ms=round(result["ms"] - old["ms"], 2),
                delta_calls=result["model_calls"] - old["model_calls"],
            )
        results.append(result)
    if args.output:
        args.output.write_text(dump(results), encoding="utf8")
    else:
        print(dump(results), end="")
    if not all(row["passed"] for row in results):
        raise SystemExit(1)


def summarize(rows):
    def average(key):
        values = [r[key] for r in rows if r.get(key) is not None]
        return round(mean(values), 4) if values else None

    durations = sorted(r["ms"] for r in rows)
    return {
        "runs": len(rows),
        "success_rate": average("passed"),
        "constraint_violation_rate": average("constraint_violation"),
        "tool_accuracy": average("tool_accuracy"),
        "recall_at_3": average("recall_at_3"),
        "mean_estimated_tokens": average("estimated_tokens"),
        "mean_model_calls": average("model_calls"),
        "mean_schedule_checks": average("schedule_checks"),
        "p50_ms": durations[ceil(0.5 * len(rows)) - 1],
        "p95_ms": durations[ceil(0.95 * len(rows)) - 1],
        "external_api_cost": sum(r["external_api_cost"] for r in rows)
        if all(r["external_api_cost"] is not None for r in rows)
        else None,
        "failures": [r["failure"] for r in rows if not r["passed"]],
    }


def matrix(repeat):
    scenario = {
        "id": "show",
        "group": "scenario",
        "request": CREATE_EXAMPLE,
    }
    admission = [
        {"group": "retrieval", "id": key, "query": query, "expected": name}
        for key, query, name in (
            ("palace", "紫禁城如何订票", "故宫博物院"),
            ("temple", "杭州灵隐飞来峰景区要预约吗", "灵隐飞来峰景区"),
        )
    ]
    experiments = [
        (
            "replan_strategy",
            ["full", "local"],
            [{"group": "budget", "id": "cap", "cents": 40000, "measure": True}],
        ),
        ("context_strategy", ["full", "dynamic"], [{**scenario, "long": True}]),
        ("multi_agent", [False, True], [scenario]),
        ("prompt_version", ["v1", "v2"], [scenario]),
        ("parallel_tools", [False, True], [{**scenario, "delay_ms": 20}]),
        ("retrieval_strategy", ["vector", "hybrid"], admission),
    ]
    results = []
    for key, choices, cases in experiments:
        options = {}
        if key == "retrieval_strategy":
            dsn = os.getenv("TRIP_EVAL_PG")
            embed = os.getenv("TRIP_EVAL_EMBED")
            rank = os.getenv("TRIP_EVAL_RANK")
            if not all((dsn, embed, rank)):
                results.append(
                    {"experiment": key, "skipped": "需要独立的评测数据库及向量、重排服务"}
                )
                continue
            options = {
                "postgres_dsn": SecretStr(dsn),
                "embedding_url": HttpUrl(embed),
                "reranker_url": HttpUrl(rank),
            }
            # Do not count one-time corpus indexing against the first strategy.
            run(cases[0], **options)
        groups = {choice: [] for choice in choices}
        for i in range(repeat):
            for choice in choices if i % 2 == 0 else reversed(choices):
                for case in cases:
                    groups[choice].append(run(case, **{key: choice}, **options))
        for choice, rows in groups.items():
            results.append(
                {"experiment": key, "setting": choice, **summarize(rows), "samples": rows}
            )
    return results


if __name__ == "__main__":
    main()
