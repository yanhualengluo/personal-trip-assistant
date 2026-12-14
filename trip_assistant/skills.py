"""Load travel procedures only when their triggering intent or constraints are present."""

import re
from collections import Counter
from datetime import time

from .domain import Changes, Keep, Snapshot, Trip, TripError, TripForm, minutes
from .scheduling import hydrate, reschedule_changes, with_flexible_suggested_stays


def planning():
    return "先定位起终点和必去地点，再分天安排，提交后按工具反馈修正冲突。"


def adjustment():
    return "只提交用户要求的变更，优先保留未涉及的日期、活动顺序与时间。"


def budget():
    return "将明确的总预算填入 total_budget_cents，每日限额填入 constraints.budget_cents。未知费用不得当作免费。"


def booking():
    return "预约写入 fixed_start，保留地点和时间。区分预约要求与实际订票状态，不能声称已订票。"


def select(text, previous, discussion):
    selected = [] if discussion else [adjustment if previous else planning]
    if (
        re.search("预算|费用|元|花费", text)
        or previous
        and (
            previous.trip.total_budget_cents is not None
            or previous.trip.constraints
            and previous.trip.constraints.budget_cents is not None
        )
    ):
        selected.append(budget)
    if (
        re.search("预约|预订|订票", text)
        or previous
        and any(a.locked for a in previous.trip.activities)
    ):
        selected.append(booking)
    return {skill.__name__: skill() for skill in selected}


def apply_budget(messages, trip):
    # Only act on a precise total. Never infer a budget from retrieved information.
    cap = None
    for m in messages:
        if m["role"] != "user":
            continue
        text = m["content"]
        if "预算" in text or cap and re.search(r"改[成为].*元", text):
            full = re.fullmatch(
                r"(?:全程)?总预算(?:是|为|不超过|上限|改为|改成)?\s*(\d{1,7})\s*元",
                text.strip("。 "),
            )
            cap = int(full[1]) * 100 if full and int(full[1]) <= 1_000_000 else None
    return trip.model_copy(update={"total_budget_cents": cap}) if cap is not None else trip


def _reservation_times(form: TripForm) -> Counter:
    return Counter(
        (day.date, stop.place_id, stop.fixed_start, stop.latest_arrival, stop.duration_minutes)
        for day in (form, *form.additional_days)
        for stop in day.activities
        if stop.locked
    )


def _booking_context(trip: Trip, text: str):
    """Only link an explicit clock time to a single named stop in the same clause."""
    for clause in re.split(r"[，,。；;\n]", text):
        times = re.findall(r"(?<!\d)([01]?\d|2[0-3])(?:[:：](\d{2})|点(半|\d{1,2})?)", clause)
        if len(times) != 1:
            continue
        hour, minute, suffix = times[0]
        h, m = int(hour), int(minute or (30 if suffix == "半" else suffix or 0))
        if m > 59:
            continue
        if h < 12 and re.search("下午|晚上", clause):
            h += 12
        matches = [
            stop
            for stop in trip.activities
            if any(
                name and name in clause
                for name in (
                    stop.place.name,
                    stop.title,
                    stop.place.name[-2:],
                    stop.title.removeprefix("参观"),
                )
            )
        ]
        yield matches[0] if len(matches) == 1 else None, time(h, m), clause


def _check_departure(previous: Trip, revised: Trip, text: str) -> None:
    """Verify an explicit delay against the actual draft, including retries."""
    shifts = [
        int(match[1])
        for clause in re.split(r"[，,。；;\n]", text)
        if not re.search(r"不用|不要|不想|别|如果|假如|是否|能否|[吗?？]", clause)
        for match in re.finditer(r"(?:晚出发|晚出门|推迟出发|出发推迟)\s*(\d{1,3})\s*分钟", clause)
    ]
    if len(shifts) != 1 or re.search(r"(?:改为|改成|或者|还是|只晚)\s*\d+\s*分钟", text):
        return
    delay = shifts[0]
    if minutes(revised.departure) - minutes(previous.departure) != delay:
        raise TripError(
            "departure_changed", f"请按用户要求晚出发 {delay} 分钟，保留冲突供用户决定。"
        )


def _protect_explicit_requests(previous: Snapshot, changes: Changes, text: str) -> Changes:
    """Check proposed edits against the user's message, never a model's self-authorization."""
    trip = previous.trip
    for op in changes.operations:
        if op.type not in {"set_fixed_start", "set_arrival_deadline"}:
            continue
        stop = next((s for s in trip.activities if s.id == op.activity_id), None)
        if not stop:
            continue
        field = "fixed_start" if op.type == "set_fixed_start" else "latest_arrival"
        old, new = getattr(stop, field), getattr(op, field)
        if old == new or (old is None and field == "latest_arrival"):
            continue
        mentioned = any(
            item is not None
            and item.id == stop.id
            and at == new
            and not re.search("出发|离开", clause)
            and bool(re.search("最晚|到达|到场|截止", clause)) == (field == "latest_arrival")
            and re.search("改|调|换|提前|推迟|延后|重新约", clause)
            for item, at, clause in _booking_context(trip, text)
        )
        if not mentioned or re.search(
            r"不改|不要|暂不|别|取消|如果|假[设如]|是否|能否|怎样|[吗?？]", text
        ):
            raise TripError(
                "locked_activity",
                f"先保留{stop.place.name}原时间。请核实用户是否要求改到{new:%H:%M}，不明确时用 ask_user 确认。",
            )

    # Respect whole-itinerary retention even if the proposal only mentions departure.
    if not any(
        re.search(
            r"(?:所有|全部|每一?个)活动(?:都)?(?:必须参加|必须保留|保留|不能删|不能取消|(?:保持)?不变)"
            r"|保留(?:所有|全部)活动",
            part,
        )
        and not re.search(r"不要|不用|不必|无需|不需要|不保留|如果|假设|[吗?？]", part)
        for part in re.split(r"[，,。；;\n]", text)
    ):
        return changes
    if any(op.type in {"remove", "replace", "allow_skip"} for op in changes.operations):
        raise TripError("keep_required", "请保留用户要求的全部活动。")
    if re.search(r"停留(?:时间)?(?:和路线)?不变|时长不变|不(?:要)?缩短", text) and any(
        op.type == "allow_shorten" or (op.type == "optimize_timing" and op.shorten_stays)
        for op in changes.operations
    ):
        raise TripError("keep_duration", "请保持原停留时长。")
    kept = {op.activity_id for op in changes.operations if op.type == "keep"}
    extra = [
        Keep(type="keep", activity_id=s.id)
        for s in trip.activities
        if s.optional and s.id not in kept
    ]
    return changes.model_copy(update={"operations": [*changes.operations, *extra]})


def prepare(data, maps, state):
    if not state["batch"]:
        data = apply_budget(state["history"], data)
    trip = hydrate(data, maps)
    if state["flexible_suggested_stays"]:
        trip = with_flexible_suggested_stays(trip)
    return trip


def replan(previous, args, text, maps, scheduler):
    changes = _protect_explicit_requests(previous, args, text)
    result = reschedule_changes(previous, changes, maps, scheduler)
    _check_departure(previous.trip, result.trip, text)
    return result


def verify_booking(trip, form, prior, state):
    if form and _reservation_times(form) - _reservation_times(trip):
        raise TripError("timing_anchor_changed", "请保留已有预约，修改预约请单独指定活动和时间。")
    if not prior and not form and not state.get("batch") and not trip.additional_days:
        request = next(m["content"] for m in reversed(state["messages"]) if m["role"] == "user")
        for stop, at, clause in _booking_context(trip, request):
            if re.search(r"预约|预订", clause) and not re.search(
                r"没|不|取消|如果|最晚|之前|到达|[吗?？]", clause
            ):
                if stop is None:
                    raise TripError(
                        "timing_anchor_changed",
                        f"请核对用户提到的 {at:%H:%M} 预约地点和时间。",
                    )
                if stop.fixed_start != at:
                    raise TripError(
                        "timing_anchor_changed",
                        f"请保留{stop.place.name}的 {at:%H:%M} 预约。",
                    )
