"""An independent, deterministic itinerary solver using verified route facts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from itertools import combinations
from math import ceil
from typing import Protocol

from pydantic import ValidationError

from .constraints import (
    breaks_between,
    budget_items,
    check_dining,
    check_walk,
    constraint_labels,
    dining_candidates,
    dining_warning,
    money_text,
    next_rest_fit,
    remaining_walk,
    rest_conflict,
    review_day_budget,
    review_trip_budget,
)
from .domain import (
    MODE_LABELS,
    Activity,
    ActivityInput,
    Changes,
    DayInput,
    DaySchedule,
    Difference,
    Issue,
    Leg,
    Meal,
    OptimizeTiming,
    Place,
    PlanningResult,
    ReserveMeal,
    Route,
    Schedule,
    ScheduledActivity,
    Snapshot,
    ToolCall,
    Trip,
    TripDay,
    TripError,
    TripInput,
    clock,
    clock_text,
    minutes,
)
from .maps import DiningProvider, MapSession, leg_mode, same_city

# Schedule calculation and constraints


class Scheduler(Protocol):
    def __call__(
        self,
        trip: Trip,
        maps: MapSession,
        previous: Snapshot | None = None,
        *,
        allow_optional_skips: bool = True,
    ) -> PlanningResult: ...


def hydrate(request: TripInput, maps: MapSession) -> Trip:
    primary = hydrate_day(request, maps, request.city)
    trip = Trip(
        title=request.title,
        total_budget_cents=request.total_budget_cents,
        **primary.model_dump(),
        additional_days=[hydrate_day(day, maps, request.city) for day in request.additional_days],
    )
    if issues := transfer_conflicts(trip):
        raise TripError(issues[0].code, f"{issues[0].message}。{issues[0].suggestion}")
    return trip


def hydrate_day(day: DayInput, maps: MapSession, default_city: str) -> TripDay:
    city = day.city or default_city
    return TripDay(
        **day.model_dump(include=set(DayInput.model_fields) - {"activities", "city"}),
        city=city,
        origin=maps.place(day.origin_id, city=day.origin_city or city),
        activities=[
            Activity(
                **activity.model_dump(),
                place=maps.place(activity.place_id, city=activity.city or city),
            )
            for activity in day.activities
        ],
    )


def transfer_conflicts(trip: Trip) -> list[Issue]:
    issues = []
    days = (trip, *trip.additional_days)
    for number, (previous, current) in enumerate(zip(days, days[1:]), start=2):
        previous_end = previous.activities[-1].place
        if not current.from_current_position and not same_city(
            previous_end.city, current.origin.city
        ):
            issues.append(
                Issue(
                    code="intercity_transfer_required",
                    day=number,
                    message=f"第 {number - 1} 天在 {previous_end.city} 结束，第 {number} 天从 {current.origin.city} 出发，中间缺少跨城交通",
                    suggestion="请把跨城交通安排到前一天最后一段，或当天第一段。",
                )
            )
    return issues


def destination_activities(
    activities: list[ActivityInput], destination: Place, *, hydrated: bool = False
) -> list[ActivityInput]:
    if activities and (last := activities[-1]).place_id == destination.id:
        return [*activities[:-1], last.model_copy(update={"terminal": True, "optional": False})]
    remaining = [
        a.model_copy(update={"terminal": False}) if a.terminal else a
        for a in activities
        if not (a.terminal and a.id == "trip-destination")
    ]
    if len(remaining) >= 8 or any(a.id == "trip-destination" for a in remaining):
        raise TripError("destination_capacity", "请给选定的终点留出最后一站，再提交完整日程")
    stop = ActivityInput(
        id="trip-destination",
        title="抵达终点",
        place_id=destination.id,
        city=destination.city,
        duration_minutes=1,
        terminal=True,
    )
    if hydrated:
        stop = Activity(**stop.model_dump(), place=destination)
    return [*remaining, stop]


def with_flexible_suggested_stays(trip: Trip) -> Trip:
    for day in range(1, trip.day_count + 1):
        daily = trip.for_day(day)
        activities = [
            activity.model_copy(
                update={
                    "minimum_minutes": min(
                        activity.duration_minutes, max(15, ceil(activity.duration_minutes * 0.6))
                    )
                }
            )
            if not (activity.locked or activity.terminal or activity.minimum_minutes is not None)
            else activity
            for activity in daily.activities
        ]
        trip = trip.with_day(day, daily.model_copy(update={"activities": activities}))
    return trip


def apply_changes(previous: Snapshot, changes: Changes, maps: MapSession) -> Trip:
    trip = previous.trip.model_dump()
    activities = {activity["id"]: activity for activity in trip["activities"]}
    completed_ids = {activity.id for activity in previous.trip.completed_activities}
    starts = {item.activity_id: item.start for item in previous.schedule.items}
    for operation in changes.operations:
        kind = operation.type
        if kind == "set_mode":
            automatic = operation.mode == "auto"
            trip["mode"] = "walking" if automatic else operation.mode
            trip["auto_transport"] = automatic
            if automatic:
                for activity in activities.values():
                    if activity["travel_mode"] == "walking":
                        activity["travel_mode"] = None
            continue
        if kind == "set_origin":
            origin = maps.place(operation.place_id, city=operation.city or trip["city"])
            trip.update(
                origin_id=origin.id,
                origin=origin.model_dump(),
                origin_city=None if same_city(origin.city, trip["city"]) else origin.city,
            )
            continue
        if kind == "set_destination":
            destination = maps.place(operation.place_id, city=operation.city or trip["city"])
            stops = [Activity.model_validate(activity) for activity in activities.values()]
            activities = {
                activity.id: activity.model_dump()
                for activity in destination_activities(stops, destination, hydrated=True)
            }
            continue
        if kind == "set_departure":
            trip["departure"] = operation.departure
            continue
        if kind == "set_end_by":
            trip["end_by"] = operation.end_by
            continue
        if kind == "set_constraints":
            if "total_budget_cents" in operation.model_fields_set:
                trip["total_budget_cents"] = operation.total_budget_cents
            changes_to_day = operation.model_dump(
                exclude_unset=True, exclude={"type", "total_budget_cents"}
            )
            if changes_to_day:
                current = trip["constraints"] or {}
                if dining := changes_to_day.get("dining"):
                    changes_to_day["dining"] = {**(current.get("dining") or {}), **dining}
                trip["constraints"] = {**current, **changes_to_day}
            continue
        if kind == "optimize_timing":
            for activity in activities.values():
                if activity["fixed_start"] is None and activity["latest_arrival"] is None:
                    activity["preferred_start"] = None
            continue
        if kind == "depart_later":
            value = minutes(trip["departure"]) + operation.minutes
            if value >= 1440:
                raise TripError("outside_day", "修改后的出发时间超过当天")
            trip["departure"] = clock(value)
            continue
        if kind == "reorder":
            ordered = operation.activity_ids
            if len(ordered) != len(activities) or set(ordered) != set(activities):
                raise TripError("invalid_order", "请为当天的全部活动提供顺序")
            if any(activities[identifier]["terminal"] for identifier in ordered[:-1]):
                raise TripError("terminal_order", "选定的终点必须排在最后一站")
            for position, (identifier, activity) in enumerate(activities.items()):
                if ordered[position] != identifier and (
                    activity["fixed_start"] or activity["latest_arrival"]
                ):
                    raise TripError(
                        "locked_activity", f"{activity['title']} 是固定预约，必须保留原位置"
                    )
            activities = {identifier: activities[identifier] for identifier in ordered}
            continue
        if kind in {"add", "reserve_meal"}:
            if kind == "reserve_meal":
                activity, before = reserve_meal(operation, trip, activities, previous.schedule)
                if activity["id"] in activities:
                    activities[activity["id"]] = activity
                    continue
            else:
                activity_id = operation.activity.id
                if activity_id in activities or activity_id in completed_ids:
                    raise TripError("duplicate_activity", f"活动 ID {activity_id} 已存在")
                activity = Activity(
                    **operation.activity.model_dump(),
                    place=maps.place(
                        operation.activity.place_id, city=operation.activity.city or trip["city"]
                    ),
                ).model_dump()
                before = operation.before_activity_id
            activity_id = activity["id"]
            if activity_id in completed_ids:
                raise TripError("duplicate_activity", f"活动 ID {activity_id} 已存在")
            before = before or next(
                (item["id"] for item in activities.values() if item["terminal"]), None
            )
            if before is None:
                activities[activity_id] = activity
            else:
                if before not in activities:
                    raise TripError("activity_not_found", f"找不到插入位置对应的活动 {before}")
                new_order = list(activities.items())
                new_order.insert(list(activities).index(before), (activity_id, activity))
                activities = dict(new_order)
            continue
        activity = activities.get(operation.activity_id)
        if activity is None:
            raise TripError("activity_not_found", f"找不到活动 {operation.activity_id}")
        if kind == "set_travel_mode":
            activity["travel_mode"] = operation.mode
            continue
        if kind == "set_activity_cost":
            activity["estimated_cost_cents"] = operation.estimated_cost_cents
            continue
        if kind in {"set_arrival_deadline", "set_fixed_start"}:
            field = "fixed_start" if kind == "set_fixed_start" else "latest_arrival"
            activity.update(
                {field: getattr(operation, field)}, optional=False, minimum_minutes=None
            )
            continue
        if kind != "keep" and (
            activity["fixed_start"] is not None or activity["latest_arrival"] is not None
        ):
            raise TripError("locked_activity", f"{activity['title']} 是固定预约，必须保留其约束")
        if kind == "remove":
            del activities[operation.activity_id]
        elif kind == "replace":
            city = operation.city or activity["place"]["city"]
            activity.update(
                title=operation.title,
                place_id=operation.place_id,
                city=city,
                place=maps.place(operation.place_id, city=city),
                opening_hours=None,
                hours_source=None,
                estimated_cost_cents=None,
            )
        elif kind == "delay":
            base = activity["earliest_start"]
            if operation.activity_id in starts:
                base = max(base or starts[operation.activity_id], starts[operation.activity_id])
            if base is None:
                raise TripError("missing_start", "请先为新活动提供时间")
            value = minutes(base) + operation.minutes
            if value >= 1440:
                raise TripError("outside_day", f"{activity['title']} 延后后超过当天")
            activity["earliest_start"] = clock(value)
        elif kind == "keep":
            activity["optional"] = False
        elif kind == "allow_skip":
            activity["optional"] = True
        elif kind == "allow_shorten":
            activity["minimum_minutes"] = operation.minimum_minutes
    trip["activities"] = list(activities.values())
    try:
        revised = Trip.model_validate(trip)
    except ValidationError as error:
        raise TripError(
            "invalid_changes", f"修改后的行程无效。{error.errors()[0]['msg']}"
        ) from error
    if any(op.type == "optimize_timing" and op.shorten_stays for op in changes.operations):
        return with_flexible_suggested_stays(revised)
    return revised


def reschedule_changes(
    previous: Snapshot, changes: Changes, maps: MapSession, scheduler: Scheduler
) -> PlanningResult:
    requested = apply_changes(previous, changes, maps)
    optimize = any(op.type == "optimize_timing" for op in changes.operations)
    result = scheduler(requested, maps, None if optimize else previous)
    if requested.total_budget_cents != previous.trip.total_budget_cents:
        result.budget_request = requested
    if optimize and result.schedule is not None:
        result.differences = describe_changes(requested, result.trip, result.schedule, previous)
    return result


def recalculate_day(previous: Snapshot, maps: MapSession, scheduler: Scheduler) -> PlanningResult:
    changes = Changes(operations=[OptimizeTiming(type="optimize_timing")])
    result = reschedule_changes(previous, changes, maps, scheduler)
    if (
        not result.trip.auto_transport
        or result.trip.route_preference == "shortest"
        or not result.conflicts
        or any(
            issue.code not in {"past_day_end", "late_arrival", "activity_window"}
            for issue in result.conflicts
        )
    ):
        return result

    trip = result.trip
    origin = trip.origin
    alternatives = []
    for index, activity in enumerate(trip.activities):
        if (
            activity.travel_mode is None
            and same_city(origin.city, activity.place.city)
            and origin.id != activity.place_id
        ):
            mode = leg_mode(origin.city, activity.place.city, trip.mode, None)
            existing = maps.itinerary_route(
                origin,
                activity.place,
                mode,
                trip.route_preference,
                day=trip.date,
                compare=True,
                cached=True,
            )
            if existing is not None and existing.minutes > 0 and existing.mode != "driving":
                try:
                    alternative = maps.route(
                        origin, activity.place, "driving", trip.route_preference, day=trip.date
                    )
                except TripError:
                    alternative = None
                if alternative and alternative.minutes < existing.minutes:
                    alternatives.append((existing.minutes - alternative.minutes, index))
        origin = activity.place
    activities = trip.activities.copy()
    for _, index in sorted(alternatives, reverse=True):
        activities[index] = activities[index].model_copy(update={"travel_mode": "driving"})
        candidate = scheduler(trip.model_copy(update={"activities": activities.copy()}), maps)
        if candidate.schedule is not None:
            candidate.differences = describe_changes(
                trip, candidate.trip, candidate.schedule, previous
            )
            return candidate
    return result


def simulate(
    trip: Trip, routes: list[Route], durations: list[int], targets: list[int]
) -> Schedule | Issue:
    departure = minutes(trip.departure)
    current = departure
    day_end = minutes(trip.end_by)
    rest = trip.constraints.rest if trip.constraints else None
    items, legs = [], []
    for index, (activity, route, duration, target) in enumerate(
        zip(trip.activities, routes, durations, targets, strict=True)
    ):
        if rest and max(route.minutes, duration) > rest.every_minutes:
            return rest_conflict(activity.id, activity.title, rest)
        leg_departure = next_rest_fit(current, route.minutes, departure, rest)
        arrival = leg_departure + route.minutes
        fixed = minutes(activity.fixed_start) if activity.fixed_start else None
        deadline = minutes(activity.latest_arrival) if activity.latest_arrival else fixed
        if fixed is not None and deadline is not None:
            deadline = min(deadline, fixed)
        if deadline is not None and arrival > deadline:
            late = arrival - deadline
            return Issue(
                code="late_arrival",
                activity_id=activity.id,
                origin_id=route.origin_id,
                destination_id=route.destination_id,
                late_minutes=late,
                message=f"{activity.title}预计 {clock_text(arrival)} 到达，比最晚到场时间晚 {late} 分钟。",
                suggestion="可以尝试提前出发、缩短前序活动或换用耗时更短的路线。",
            )
        start = max(
            arrival, target, minutes(activity.earliest_start) if activity.earliest_start else 0
        )
        if fixed is not None:
            start = fixed
        available = next_rest_fit(start, duration, departure, rest)
        if rest and fixed is not None and available != fixed:
            return rest_conflict(activity.id, activity.title, rest)
        if activity.opening_hours is not None:
            possible = [
                candidate
                for window in activity.opening_hours
                if (
                    candidate := next_rest_fit(
                        max(available, minutes(window.opens)), duration, departure, rest
                    )
                )
                + duration
                <= minutes(window.closes)
                and (fixed is None or start >= minutes(window.opens))
            ]
            if not possible:
                return Issue(
                    code="outside_opening_hours",
                    activity_id=activity.id,
                    message=f"{activity.title}从 {clock_text(start)} 起找不到容纳 {duration} 分钟的开放时段。",
                    suggestion="可以核对当天开放时段，或调整这项活动的顺序和停留时间。",
                )
            start = min(possible)
        else:
            start = available
        end = start + duration
        latest_finish = minutes(activity.latest_finish) if activity.latest_finish else day_end
        if latest_finish < day_end and end > latest_finish:
            return Issue(
                code="activity_window",
                activity_id=activity.id,
                late_minutes=end - latest_finish,
                message=f"{activity.title}预计 {clock_text(end)} 结束，超过要求的 {clock_text(latest_finish)}。",
                suggestion="可以提前前序活动、调整活动顺序，或明确修改该活动的时间要求。",
            )
        if end > day_end:
            message = f"{activity.title}预计 {clock_text(end)} 结束，超过 {clock_text(day_end)} 截止时间。"
            if trip.activities[-1].terminal and index < len(routes) - 1:
                remaining_travel = sum(remaining.minutes for remaining in routes[index + 1 :])
                message += f"之后到终点还需至少 {remaining_travel} 分钟交通时间。"
            return Issue(
                code="past_day_end",
                activity_id=activity.id,
                late_minutes=end - day_end,
                message=message,
                suggestion="请提前可移动的活动、缩短非固定停留或调整景点顺序。",
            )
        items.append(
            ScheduledActivity(
                activity_id=activity.id,
                arrival=clock(arrival),
                start=clock(start),
                end=clock(end),
                duration_minutes=duration,
                breaks_before=breaks_between(current, start, departure, rest),
            )
        )
        legs.append(Leg(route=route, departure=clock(leg_departure), arrival=clock(arrival)))
        current = end
    return Schedule(items=items, legs=legs)


def candidate_routes(
    trip: Trip, maps: MapSession, *, cached: bool = False
) -> tuple[list[Route], Issue | None]:
    routes = []
    walking = trip.completed_walking_minutes
    origin = trip.origin
    for activity in trip.activities:
        mode = leg_mode(origin.city, activity.place.city, trip.mode, activity.travel_mode)
        try:
            route = maps.itinerary_route(
                origin,
                activity.place,
                mode,
                trip.route_preference,
                day=trip.date,
                compare=trip.auto_transport and activity.travel_mode is None,
                walk_limit=remaining_walk(trip.constraints, walking),
                cached=cached,
            )
        except TripError as error:
            return routes, Issue(
                code="route_missing",
                activity_id=activity.id,
                origin_id=origin.id,
                destination_id=activity.place_id,
                message=f"无法核验从 {origin.name} 到 {activity.place.name} 的{MODE_LABELS[mode]}耗时。{error}",
                suggestion=(
                    "稍等后点击「刷新路线」，已查到的路线会继续使用。"
                    if error.code == "map_rate_limited"
                    else "可以点击「刷新路线」重试，或为这段选择另一种交通方式。"
                ),
            )
        if route is None:
            break
        if issue := check_walk(trip, activity, route, walking):
            return routes, issue
        routes.append(route)
        if route.mode == "walking":
            walking += route.minutes
        origin = activity.place
    return routes, None


def evaluate_candidate(trip: Trip, maps: MapSession, previous: Snapshot | None) -> Schedule | Issue:
    if issue := check_dining(trip):
        return issue
    if (budget := review_day_budget(trip)) and budget.code == "budget_exceeded":
        return budget
    routes, issue = candidate_routes(trip, maps)
    return issue or schedule_with_routes(trip, routes, previous)


def schedule_with_routes(
    trip: Trip, routes: list[Route], previous: Snapshot | None
) -> Schedule | Issue:
    durations = [activity.minimum for activity in trip.activities]
    targets = [0] * len(durations)
    earliest = simulate(trip, routes, durations, targets)
    if isinstance(earliest, Issue):
        return earliest
    # Feasibility is monotonic in the duration or lower bound of any one activity.
    # Recover the longest feasible durations first, in the original activity order.
    for index, activity in enumerate(trip.activities):
        low, high = durations[index], activity.duration_minutes
        while low < high:
            candidate = (low + high + 1) // 2
            durations[index] = candidate
            if isinstance(simulate(trip, routes, durations, targets), Issue):
                high = candidate - 1
            else:
                low = candidate
        durations[index] = low
    old_starts = (
        {item.activity_id: item.start for item in previous.schedule.items} if previous else {}
    )
    for index, activity in enumerate(trip.activities):
        target = old_starts.get(activity.id) or activity.preferred_start
        if target is None or activity.fixed_start is not None:
            continue
        low, high = 0, minutes(target)
        while low < high:
            candidate = (low + high + 1) // 2
            targets[index] = candidate
            if isinstance(simulate(trip, routes, durations, targets), Issue):
                high = candidate - 1
            else:
                low = candidate
        targets[index] = low
    return simulate(trip, routes, durations, targets)


MEAL_WINDOWS: dict[Meal, tuple[str, int, int, int]] = {
    "lunch": ("午餐", 11 * 60 + 30, 12 * 60, 14 * 60),
    "dinner": ("晚餐", 17 * 60 + 30, 18 * 60, 20 * 60),
}


def reserve_meal(
    operation: ReserveMeal, trip: dict, activities: dict[str, dict], schedule: Schedule
) -> tuple[dict, str | None]:
    title, start, preferred, end = MEAL_WINDOWS[operation.meal]
    meal_id = operation.activity_id or f"meal-{operation.meal}"
    before = operation.before_activity_id
    existing = activities.get(meal_id)
    if operation.activity_id and existing is None:
        raise TripError("activity_not_found", f"找不到用餐活动 {meal_id}")
    if existing and existing["terminal"]:
        raise TripError("terminal_meal", "请将用餐安排设为独立活动")
    if existing is None:
        ids = list(activities)
        if before is None:
            earliest = minutes(operation.earliest_start or clock(start))
            latest = minutes(operation.latest_finish or clock(end)) - (
                operation.duration_minutes or 45
            )
            target = min(max(preferred, earliest), latest)
            ends = {slot.activity_id: minutes(slot.end) for slot in schedule.items}
            gaps = [
                (index, ends[identifier])
                for index, identifier in enumerate(ids, 1)
                if identifier in ends
                and not activities[identifier]["terminal"]
                and ends[identifier] <= latest
            ]
            position, _ = min(
                [(0, minutes(trip["departure"])), *gaps],
                key=lambda gap: abs(gap[1] - target),
            )
            before = ids[position] if position < len(ids) else None
        if before is not None and before not in activities:
            raise TripError("activity_not_found", f"找不到插入位置对应的活动 {before}")
        position = ids.index(before) if before else len(ids)
        if position == len(ids) and activities[ids[-1]]["terminal"]:
            position -= 1
            before = ids[position]
        place = activities[ids[position - 1]]["place"] if position else trip["origin"]
        existing = Activity(
            id=meal_id,
            place_id=place["id"],
            place=place,
            city=place["city"],
            title=f"{title} · 附近餐厅待选",
            duration_minutes=45,
            preferred_start=clock(preferred),
        ).model_dump()
    duration = operation.duration_minutes or existing["duration_minutes"]
    if (existing["fixed_start"] or existing["latest_arrival"]) and duration != existing[
        "duration_minutes"
    ]:
        raise TripError("locked_activity", f"{existing['title']} 是固定预约，必须保留停留时长")
    return {
        **existing,
        "duration_minutes": duration,
        "minimum_minutes": duration,
        "earliest_start": operation.earliest_start or existing["earliest_start"] or clock(start),
        "latest_finish": operation.latest_finish or existing["latest_finish"] or clock(end),
        "optional": False,
    }, before


def include_meals(result: PlanningResult, maps: MapSession) -> PlanningResult:
    if result.schedule is None or not isinstance(maps.provider, DiningProvider):
        return result
    trip, schedule = result.trip, result.schedule
    for day in range(1, trip.day_count + 1):
        daily, planned = trip.for_day(day), schedule.for_day(day)
        for kind, (title, start, preferred, end) in MEAL_WINDOWS.items():
            meal_id = f"meal-{kind}"
            if (
                len(daily.activities) >= 8
                or minutes(daily.departure) >= end - 45
                or minutes(planned.items[-1].end) < start + 30
                or any(
                    activity.id == meal_id
                    or (
                        start <= minutes(slot.start) < end
                        and (
                            title in activity.title
                            or "吃饭" in activity.title
                            or (activity.place.type_code or "").startswith("05")
                        )
                    )
                    for activity, slot in zip(daily.activities, planned.items, strict=True)
                )
            ):
                continue
            stops = [daily.origin, *(activity.place for activity in daily.activities)]
            times = [daily.departure, *(item.end for item in planned.items)]
            gaps = [
                index
                for index, time in enumerate(times)
                if minutes(time) <= end - 30
                and (index < len(daily.activities) or not daily.activities[-1].terminal)
            ]
            index = min(gaps, key=lambda i: abs(minutes(times[i]) - preferred))
            anchor = stops[index]
            preferences = daily.constraints.dining if daily.constraints else None
            candidates = dining_candidates(maps.nearby_restaurants(anchor), preferences)[:2]
            for place in [*candidates, anchor]:
                meal = Activity(
                    id=meal_id,
                    place_id=place.id,
                    place=place,
                    title=f"{title} · {place.name[:75]}"
                    if place.id != anchor.id
                    else f"{title} · 附近餐厅待选",
                    city=place.city if not same_city(place.city, daily.city) else None,
                    duration_minutes=45,
                    minimum_minutes=30,
                    earliest_start=clock(start),
                    latest_finish=clock(end),
                    preferred_start=clock(preferred),
                    optional=True,
                )
                candidate = daily.model_copy(
                    update={
                        "activities": [*daily.activities[:index], meal, *daily.activities[index:]]
                    }
                )
                revised = evaluate_candidate(candidate, maps, None)
                if isinstance(revised, Schedule):
                    daily, planned = candidate, revised
                    break
        trip = trip.with_day(day, daily)
        schedule = schedule.with_day(day, planned)
    warnings = [
        item
        for item in result.warnings
        if item.code not in {"budget_unknown", "dining_menu_unverified"}
    ]
    for day in range(1, trip.day_count + 1):
        daily = trip.for_day(day)
        for warning in (dining_warning(daily), review_day_budget(daily)):
            if warning:
                warnings.append(
                    warning.model_copy(update={"day": day if trip.day_count > 1 else None})
                )
    return review_trip_budget(
        result.model_copy(update={"trip": trip, "schedule": schedule, "warnings": warnings})
    )


def preview_day(
    trip: Trip, maps: MapSession, previous: Snapshot | None = None
) -> DaySchedule | None:
    routes, _ = candidate_routes(trip, maps, cached=True)
    if not routes:
        return None
    prefix = trip.model_copy(update={"activities": trip.activities[: len(routes)]})
    schedule = schedule_with_routes(prefix, routes, previous)
    if isinstance(schedule, Issue):
        count = next(
            (
                index
                for index, activity in enumerate(prefix.activities)
                if activity.id == schedule.activity_id
            ),
            0,
        )
        if not count:
            return None
        prefix = trip.model_copy(update={"activities": trip.activities[:count]})
        schedule = schedule_with_routes(prefix, routes[:count], previous)
    if isinstance(schedule, Schedule):
        return DaySchedule(items=schedule.items, legs=schedule.legs)
    return None


def describe_changes(
    requested: Trip,
    accepted: Trip,
    schedule: Schedule,
    previous: Snapshot | None,
) -> list[Difference]:
    if previous is None:
        return []
    if accepted.additional_days or previous.trip.additional_days:
        # A restored version can have different dates and a different number of days.
        changes = []
        for day in range(1, accepted.day_count + 1):
            daily = accepted.for_day(day)
            old_day = (daily.date - previous.trip.date).days + 1
            if 1 <= old_day <= previous.trip.day_count:
                daily_changes = describe_changes(
                    requested.for_day(day), daily, schedule.for_day(day), previous.for_day(old_day)
                )
            else:
                daily_changes = [
                    Difference(label="新增日期", after=daily.date.isoformat(), reason="加入行程")
                ]
            changes.extend(diff.for_day(day) for diff in daily_changes)
        if previous.trip.day_count > accepted.day_count:
            changes.append(
                Difference(
                    label="行程天数",
                    before=f"{previous.trip.day_count} 天",
                    after=f"{accepted.day_count} 天",
                    reason="缩短行程",
                ).for_day(accepted.day_count)
            )
        return changes
    old_slots = {item.activity_id: item for item in previous.schedule.items}
    new_slots = {item.activity_id: item for item in schedule.items}
    old_activities = {activity.id: activity for activity in previous.trip.activities}
    new_activities = {activity.id: activity for activity in accepted.activities}
    old_modes = {
        item.activity_id: leg.route.mode
        for item, leg in zip(previous.schedule.items, previous.schedule.legs, strict=True)
    }
    new_modes = {
        item.activity_id: leg.route.mode
        for item, leg in zip(schedule.items, schedule.legs, strict=True)
    }
    completed_ids = {activity.id for activity in accepted.completed_activities}
    differences = []
    old_constraints = constraint_labels(previous.trip.constraints, previous.trip.total_budget_cents)
    new_constraints = constraint_labels(accepted.constraints, accepted.total_budget_cents)
    differences.extend(
        Difference(
            label=label,
            before=old_constraints.get(label),
            after=new_constraints.get(label),
            reason="按用户请求更新约束" if label in new_constraints else "已取消该约束",
        )
        for label in dict.fromkeys([*old_constraints, *new_constraints])
        if old_constraints.get(label) != new_constraints.get(label)
    )
    if previous.trip.origin_id != accepted.origin_id:
        differences.append(
            Difference(
                label="出发地点",
                before=previous.trip.origin.name,
                after=accepted.origin.name,
                reason="从当前位置继续行程" if accepted.from_current_position else "按用户请求调整",
            )
        )
    if previous.trip.departure != accepted.departure:
        differences.append(
            Difference(
                label="出发时间",
                before=previous.trip.departure.strftime("%H:%M"),
                after=accepted.departure.strftime("%H:%M"),
                reason="按用户请求调整",
            )
        )
    if previous.trip.end_by != accepted.end_by:
        differences.append(
            Difference(
                label="最晚结束时间",
                before=previous.trip.end_by.strftime("%H:%M"),
                after=accepted.end_by.strftime("%H:%M"),
                reason="按用户请求调整",
            )
        )
    if previous.trip.mode != accepted.mode:
        differences.append(
            Difference(
                label="交通方式",
                before=MODE_LABELS[previous.trip.mode],
                after=MODE_LABELS[accepted.mode],
                reason="按用户请求调整",
            )
        )
    later_changes = []
    for identifier in dict.fromkeys([*old_activities, *(a.id for a in requested.activities)]):
        old, new = old_slots.get(identifier), new_slots.get(identifier)
        before, after = old_activities.get(identifier), new_activities.get(identifier)
        label = (
            after or before or next(a for a in requested.activities if a.id == identifier)
        ).title
        if before and after:
            for name, old_value, new_value in (
                ("固定开始", _time_text(before.fixed_start), _time_text(after.fixed_start)),
                ("最晚到达", _time_text(before.latest_arrival), _time_text(after.latest_arrival)),
                ("开始时限", _time_text(before.earliest_start), _time_text(after.earliest_start)),
                ("结束时限", _time_text(before.latest_finish), _time_text(after.latest_finish)),
                (
                    "活动要求",
                    "可选" if before.optional else "必去",
                    "可选" if after.optional else "必去",
                ),
                (
                    "预计费用",
                    money_text(before.estimated_cost_cents)
                    if before.estimated_cost_cents is not None
                    else None,
                    money_text(after.estimated_cost_cents)
                    if after.estimated_cost_cents is not None
                    else None,
                ),
            ):
                if old_value != new_value:
                    differences.append(
                        Difference(
                            activity_id=identifier,
                            label=f"{label} · {name}",
                            before=old_value,
                            after=new_value,
                            reason="按用户请求调整",
                        )
                    )
        route_changed = (
            identifier in old_modes
            and identifier in new_modes
            and old_modes[identifier] != new_modes[identifier]
        )
        if route_changed:
            differences.append(
                Difference(
                    activity_id=identifier,
                    label=f"前往{after.place.name} · 出行方式",
                    before=MODE_LABELS[old_modes[identifier]],
                    after=MODE_LABELS[new_modes[identifier]],
                    reason="按用户请求调整",
                )
            )
        duration_changed = bool(old and new and old.duration_minutes != new.duration_minutes)
        if duration_changed:
            differences.append(
                Difference(
                    activity_id=identifier,
                    label=f"{label} · 停留时长",
                    before=f"{old.duration_minutes} 分钟",
                    after=f"{new.duration_minutes} 分钟",
                    reason="按停留约束重新计算",
                )
            )
        original = _slot_text(old, before) or (before.place.name if before else None)
        revised = _slot_text(new, after)
        # A partial route preview has no previous time for unverified stops.
        if original == revised or (
            before and not old and after and before.place_id == after.place_id
        ):
            continue
        removed = after is None
        auto_skipped = removed and any(
            activity.id == identifier for activity in requested.activities
        )
        if removed and identifier in completed_ids:
            reason = "标记为已完成"
        elif auto_skipped:
            reason = "跳过允许取消的活动，保留满足约束的安排"
        elif removed:
            reason = "按用户请求删除"
        elif before and after.place_id != before.place_id:
            reason = "按用户请求更换地点"
        elif new.duration_minutes < after.duration_minutes:
            reason = "缩短停留以满足时间约束"
        elif before is None:
            reason = "加入行程"
        else:
            reason = "根据出发、路线或开放时段重新计算"
        target = (
            differences
            if removed or before is None or before.place_id != after.place_id
            else later_changes
        )
        target.append(
            Difference(
                activity_id=identifier,
                label=label,
                reason=reason,
                before=original,
                after=revised,
            )
        )
    return [*differences, *later_changes]


def _slot_text(slot: ScheduledActivity | None, activity: Activity | None) -> str | None:
    if slot is None or activity is None:
        return None
    return f"{slot.start:%H:%M}–{slot.end:%H:%M} · {activity.place.name}"


def _time_text(value: time | None) -> str | None:
    return value.strftime("%H:%M") if value is not None else None


@dataclass(frozen=True)
class _Choice:
    trip: Trip
    schedule: Schedule
    score: tuple[int, int, int]  # skipped stops, shifted minutes, travel minutes
    cost: int


def _within_budget(days: list[list[_Choice]], limit: int) -> list[_Choice] | None:
    """Keep a prefix only if no cheaper prefix has an equal or better score."""
    frontier = {0: ((0, 0, 0), [])}
    for i, choices in enumerate(days):
        following = days[i + 1][0].trip if i + 1 < len(days) else None
        merged = {}
        for choice in choices:
            if (
                following
                and not following.from_current_position
                and not same_city(choice.trip.activities[-1].place.city, following.origin.city)
            ):
                continue
            for spent, (score, prefix) in frontier.items():
                cost = spent + choice.cost
                if cost > limit:
                    continue
                rank = tuple(a + b for a, b in zip(score, choice.score))
                if cost not in merged or rank < merged[cost][0]:
                    merged[cost] = rank, [*prefix, choice]
        if not merged:
            return None
        frontier = {}
        best = None
        for cost, (rank, prefix) in sorted(merged.items()):
            if best is None or rank < best:
                frontier[cost] = rank, prefix
                best = rank
    return min(frontier.values(), key=lambda item: item[0])[1]


def plan(
    trip: Trip,
    maps: MapSession,
    previous: Snapshot | None = None,
    *,
    allow_optional_skips: bool = True,
) -> PlanningResult:
    by_date = (
        {
            previous.trip.for_day(day).date: previous.for_day(day)
            for day in range(1, previous.trip.day_count + 1)
        }
        if previous
        else {}
    )
    cap = trip.total_budget_cents
    # Keep the usual first-feasible-layer search when the whole request already fits.
    combine = (
        cap is not None
        and trip.day_count > 1
        and allow_optional_skips
        and sum(c or 0 for d in (trip, *trip.additional_days) for c in budget_items(d)) > cap
    )
    days = []
    previews = {}
    conflicts, warnings, differences = [], [], []
    for day in range(1, trip.day_count + 1):
        daily = trip.for_day(day)
        old = by_date.get(daily.date)
        choices, issues = _day_choices(daily, maps, old, allow_optional_skips, combine)
        if choices:
            days.append(choices)
            previews[day] = choices[0].schedule
        else:
            if preview := preview_day(daily, maps, old):
                previews[day] = preview
            conflicts.extend(
                issue.model_copy(update={"day": day}) if trip.additional_days else issue
                for issue in issues
            )
    if conflicts:
        for choices in days:
            daily = choices[0].trip
            number = (daily.date - trip.date).days + 1
            warnings.extend(w.model_copy(update={"day": number}) for w in _day_warnings(daily))
        return PlanningResult(
            trip=trip, day_previews=previews, conflicts=conflicts, warnings=warnings
        )
    selected = _within_budget(days, cap) if combine else None
    # If even the cheapest valid combination fails, preserve the previews for editing.
    selected = selected or [choices[0] for choices in days]
    planned_days = [choice.trip for choice in selected]
    schedules = [choice.schedule for choice in selected]
    for day, choice in enumerate(selected, 1):
        requested = trip.for_day(day)
        changes = describe_changes(
            requested, choice.trip, choice.schedule, by_date.get(requested.date)
        )
        daily_warnings = _day_warnings(choice.trip)
        if trip.additional_days:
            changes = [diff.for_day(day) for diff in changes]
            daily_warnings = [w.model_copy(update={"day": day}) for w in daily_warnings]
        differences.extend(changes)
        warnings.extend(daily_warnings)
    if not trip.additional_days:
        return PlanningResult(
            trip=planned_days[0], schedule=schedules[0], warnings=warnings, differences=differences
        )
    planned = planned_days[0].model_copy(
        update={"additional_days": [daily.as_day() for daily in planned_days[1:]]}
    )
    if conflicts := transfer_conflicts(planned):
        return PlanningResult(
            trip=trip, day_previews=previews, conflicts=conflicts, warnings=warnings
        )
    combined = schedules[0].model_copy(
        update={
            "additional_days": [
                DaySchedule(items=schedule.items, legs=schedule.legs) for schedule in schedules[1:]
            ]
        }
    )
    return review_trip_budget(
        PlanningResult(trip=planned, schedule=combined, warnings=warnings, differences=differences)
    )


def _day_warnings(accepted: Trip) -> list[Issue]:
    warnings = [
        Issue(
            code="opening_hours_unknown",
            activity_id=activity.id,
            message=f"{activity.place.name}的当天开放时段待核实。",
        )
        for activity in accepted.activities
        if activity.opening_hours is None
    ]
    warnings.extend(
        warning for warning in (dining_warning(accepted), review_day_budget(accepted)) if warning
    )
    return warnings


def _day_choices(
    trip: Trip,
    maps: MapSession,
    previous: Snapshot | None,
    allow_optional_skips: bool,
    collect_alternatives: bool,
) -> tuple[list[_Choice], list[Issue]]:
    options = (
        [activity.id for activity in trip.activities if activity.optional]
        if allow_optional_skips
        else []
    )
    old_starts = (
        {item.activity_id: minutes(item.start) for item in previous.schedule.items}
        if previous
        else {}
    )
    rejected: dict[tuple, Issue] = {}
    attempts = []
    feasible = []
    for drop_count in range(len(options) + 1):
        for dropped in combinations(options, drop_count):
            candidate = trip.model_copy(
                update={"activities": [a for a in trip.activities if a.id not in dropped]}
            )
            result = evaluate_candidate(candidate, maps, previous)
            if isinstance(result, Issue):
                rejected[(result.code, result.activity_id, result.origin_id, result.message)] = (
                    result
                )
                attempts.append({"dropped": dropped, "issue": result.model_dump(exclude_none=True)})
                continue
            shift = sum(
                abs(minutes(item.start) - old_starts.get(item.activity_id, minutes(item.start)))
                for item in result.items
            )
            travel = sum(leg.route.minutes for leg in result.legs)
            cost = sum(c or 0 for c in budget_items(candidate))
            feasible.append(_Choice(candidate, result, (drop_count, shift, travel), cost))
        if feasible and not collect_alternatives:
            break
    maps.trace.append(
        ToolCall(
            name="validate_schedule",
            arguments={"activity_ids": [a.id for a in trip.activities]},
            result={"feasible": bool(feasible), "rejected": attempts},
            ok=bool(feasible),
        )
    )
    return sorted(feasible, key=lambda choice: choice.score), list(rejected.values())
