"""Opt-in V3 itinerary constraints over the shared trip and route contracts."""

from decimal import Decimal

from .domain import (
    Activity,
    DayConstraints,
    DaySchedule,
    DiningPreferences,
    Issue,
    Place,
    PlanningResult,
    RestRule,
    Route,
    ScheduledBreak,
    Trip,
    clock,
)


def remaining_walk(constraints: DayConstraints | None, used: int) -> int | None:
    if not constraints:
        return None
    caps = [constraints.max_walk_leg_minutes]
    if constraints.max_walk_total_minutes is not None:
        caps.append(max(0, constraints.max_walk_total_minutes - used))
    return min((cap for cap in caps if cap is not None), default=None)


def check_walk(trip: Trip, activity: Activity, route: Route, used: int) -> Issue | None:
    limit = remaining_walk(trip.constraints, used)
    if route.mode != "walking" or limit is None or route.minutes <= limit:
        return None
    leg_limit = trip.constraints.max_walk_leg_minutes
    requirement = (
        f"单段最多步行 {leg_limit} 分钟"
        if leg_limit is not None and route.minutes > leg_limit
        else f"全天剩余的步行额度为 {limit} 分钟"
    )
    return Issue(
        code="walking_limit",
        activity_id=activity.id,
        origin_id=route.origin_id,
        destination_id=route.destination_id,
        message=f"前往{activity.title}需步行 {route.minutes} 分钟，{requirement}。",
        suggestion="可为这段选择其他出行方式，或在对话里调整步行要求。",
    )


def next_rest_fit(start: int, duration: int, departure: int, rule: RestRule | None) -> int:
    if rule is None or duration == 0:
        return start
    cycle = rule.every_minutes + rule.duration_minutes
    offset = (start - departure) % cycle
    if offset + duration <= rule.every_minutes:
        return start
    return start + cycle - offset


def breaks_between(
    start: int, end: int, departure: int, rule: RestRule | None
) -> list[ScheduledBreak]:
    if rule is None:
        return []
    cycle = rule.every_minutes + rule.duration_minutes
    first = departure + rule.every_minutes
    first += max(0, -((first - start) // cycle)) * cycle
    return [
        ScheduledBreak(start=clock(rest_start), end=clock(rest_start + rule.duration_minutes))
        for rest_start in range(first, end - rule.duration_minutes + 1, cycle)
    ]


def rest_conflict(id_: str, title: str, rule: RestRule) -> Issue:
    return Issue(
        code="rest_conflict",
        activity_id=id_,
        message=f"{title}无法放进每 {rule.every_minutes} 分钟预留 {rule.duration_minutes} 分钟的休息安排。",
        suggestion="可以调整休息间隔、改短这段活动，或改用更快的出行方式。",
    )


def dining_tags(place: Place) -> str:
    return " ".join((place.name, place.type_name or "")).casefold()


def food_matches(place: Place, terms: list[str]) -> list[str]:
    tags = dining_tags(place)
    return [term for term in terms if term.casefold() in tags]


def dining_candidates(places: list[Place], preferences: DiningPreferences | None) -> list[Place]:
    if preferences is None:
        return places
    compatible = [place for place in places if not food_matches(place, preferences.avoid_foods)]
    return sorted(
        compatible,
        key=lambda place: -len(food_matches(place, preferences.preferred_cuisines)),
    )


def is_meal(activity: Activity) -> bool:
    return (
        activity.id in {"meal-lunch", "meal-dinner"}
        or (activity.place.type_code or "").startswith("05")
        or any(word in activity.title for word in ("午餐", "晚餐", "早餐", "用餐", "吃饭"))
    )


def check_dining(trip: Trip) -> Issue | None:
    prefs = trip.constraints.dining if trip.constraints else None
    if prefs and prefs.avoid_foods:
        for activity in trip.activities:
            if is_meal(activity) and "餐厅待选" not in activity.title:
                if matched := food_matches(activity.place, prefs.avoid_foods):
                    return Issue(
                        code="dining_restriction",
                        activity_id=activity.id,
                        message=f"{activity.title}的地图标注涉及{'、'.join(matched)}，与用餐要求有冲突。",
                        suggestion="可以换一家餐厅，或先保留用餐时间并将餐厅待定。",
                    )
    return None


def dining_warning(trip: Trip) -> Issue | None:
    prefs = trip.constraints.dining if trip.constraints else None
    if prefs and prefs.avoid_foods and any(is_meal(activity) for activity in trip.activities):
        return Issue(
            code="dining_menu_unverified",
            message=f"需避开{'、'.join(prefs.avoid_foods)}。地图未核验菜品和食材，请向餐厅确认。",
        )
    return None


def money_text(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f} 元"


def constraint_labels(
    constraints: DayConstraints | None, total_budget: int | None
) -> dict[str, str]:
    labels = {}
    if constraints:
        if constraints.max_walk_leg_minutes:
            labels["单段步行"] = f"最多 {constraints.max_walk_leg_minutes} 分钟"
        if constraints.max_walk_total_minutes:
            labels["全天步行"] = f"最多 {constraints.max_walk_total_minutes} 分钟"
        if rest := constraints.rest:
            labels["休息"] = f"每 {rest.every_minutes} 分钟预留 {rest.duration_minutes} 分钟"
        if dining := constraints.dining:
            if dining.preferred_cuisines:
                labels["餐饮偏好"] = "、".join(dining.preferred_cuisines)
            if dining.avoid_foods:
                labels["忌口"] = "、".join(dining.avoid_foods)
        if constraints.budget_cents is not None:
            labels["当天预算"] = money_text(constraints.budget_cents)
    if total_budget is not None:
        labels["全程预算"] = money_text(total_budget)
    return labels


def budget_items(trip: Trip) -> list[int | None]:
    return [a.estimated_cost_cents for a in (*trip.completed_activities, *trip.activities)]


def review_costs(costs: list[int | None], cap: int, label: str) -> Issue | None:
    spent = sum(cost for cost in costs if cost is not None)
    if spent > cap:
        return Issue(
            code="budget_exceeded",
            message=f"{label}已填费用 {money_text(spent)}，超过上限 {money_text(cap)}。",
            suggestion="可降低费用、替换活动，或修改预算上限。",
        )
    if None in costs:
        return Issue(
            code="budget_unknown",
            message=f"{label}还有 {costs.count(None)} 项费用待核实，暂无法确认总费用是否在 {money_text(cap)} 以内。",
        )
    return None


def review_day_budget(trip: Trip) -> Issue | None:
    caps = []
    if trip.constraints and trip.constraints.budget_cents is not None:
        caps.append((trip.constraints.budget_cents, "当天"))
    if trip.total_budget_cents is not None:
        caps.append((trip.total_budget_cents, "全程"))
    if not caps:
        return None
    cap, label = min(caps)
    return review_costs(budget_items(trip), cap, label)


def review_trip_budget(result: PlanningResult) -> PlanningResult:
    trip = result.trip
    if trip.total_budget_cents is None or result.schedule is None or trip.day_count == 1:
        return result
    costs = [
        activity.estimated_cost_cents
        for day in (trip, *trip.additional_days)
        for activity in (*day.completed_activities, *day.activities)
    ]
    issue = review_costs(costs, trip.total_budget_cents, "全程")
    if issue is None:
        return result
    warnings = [
        warning
        for warning in result.warnings
        if warning.code != "budget_unknown" or not warning.message.startswith("全程")
    ]
    if issue.code == "budget_unknown":
        return result.model_copy(update={"warnings": [*warnings, issue]})
    previews = {
        day: DaySchedule.model_validate(
            result.schedule.for_day(day).model_dump(exclude={"additional_days"})
        )
        for day in range(1, trip.day_count + 1)
    }
    return result.model_copy(
        update={
            "warnings": warnings,
            "conflicts": [issue],
            "schedule": None,
            "day_previews": previews,
        }
    )
