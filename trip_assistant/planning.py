"""Conversation and itinerary workflows on top of the scheduling engine."""

from __future__ import annotations

import re
from collections.abc import Iterable
from hashlib import sha256
from typing import TYPE_CHECKING

from .constraints import budget_items, review_trip_budget
from .domain import (
    MODE_LABELS,
    RAIL_MODES,
    TRAVEL_MODE_SELECTION,
    Adjustment,
    Changes,
    ChatResult,
    CompletedActivity,
    ContextStats,
    Creation,
    DayApproval,
    DayApprovalStatus,
    DayApprovalStore,
    DaySchedule,
    Draft,
    DraftRefresh,
    PlanningResult,
    PositionUpdate,
    Reorder,
    RouteModeUpdate,
    Schedule,
    Snapshot,
    ToolCall,
    Trip,
    TripError,
    TripForm,
    TripInput,
    TripStore,
    conversation_travel_mode,
    minutes,
)
from .harness import context_notes
from .maps import MapSession, TravelData, leg_mode, same_city
from .scheduling import (
    Scheduler,
    describe_changes,
    hydrate,
    plan,
    preview_day,
    recalculate_day,
    reschedule_changes,
    transfer_conflicts,
)

if TYPE_CHECKING:
    from .agent import TripAgent


# Itinerary creation, adjustments, and drafts


PLAN_REQUEST = re.compile(
    r"按演示行程创建|(?:帮我|请|现在|开始|可以|直接|给我|麻烦你)\s*"
    r"(?:安排|规划|生成|制定|创建|确定|排|做).{0,32}(?:行程|初稿|草稿|出行方案|[一二两三四五六七八九十百千万\d]+日游)"
    r"|^(?:安排|规划|生成|制定|创建|确定|排|做).{0,16}(?:行程|初稿|草稿|出行方案)(?:吧|一下|了)?$"
    r"|(?:就按|按)(?:这个|刚才(?:说的|聊的)?|我们聊的|上面(?:说的)?|这些).{0,10}(?:安排|规划|生成|定下来|定吧)"
    r"|(?:行程|初稿)(?:就|可以)?(?:这么定|定下来|生成)"
    r"|(?:帮我|请|给我|直接|开始)(?:规划|安排|做|排).{0,12}[一二两三四五六七八九十百千万\d]+\s*(?:天|(?:个)?(?:周|星期))"
    r"|^(?:帮我|请|给我|直接|开始)?(?:规划|安排)(?:一下|吧)$"
    r"|^(?:规划|安排)\s*[一二两三四五六七八九十百千万\d]+\s*(?:日游|天|(?:个)?(?:周|星期))"
    r"|^(?:就)?(?:按|照)(?:这个|刚才(?:说的|聊的|的内容)?|我们聊的|上面(?:说的)?)(?:来|走|再试一次)(?:吧|就行)?$"
)
PLAN_PAUSE = re.compile(
    r"(?:先别|先不|暂时不|暂不|不用|不急着|不着急|不要|别).{0,10}"
    r"(?:安排|规划|生成|定|创建|做|排)(?:.{0,8}(?:行程|初稿|草稿)|(?:了|吧)?$)"
    r"|(?:先聊聊|只(?:想)?(?:了解|看看|看一下|问问|推荐))"
)


def planning_requested(messages: list[dict]) -> bool:
    for message in reversed(messages):
        if message["role"] != "user":
            continue
        for clause in reversed(re.split(r"[，,。；;！？!?\n]", message["content"])):
            clause = clause.strip()
            if PLAN_PAUSE.search(clause):
                return False
            if PLAN_REQUEST.search(clause):
                return True
        content = message["content"]
        if (
            not re.search(r"[？?]|怎么|怎样|推荐|可行吗|可以吗|怎么样|合适吗", content)
            and re.search(
                r"(?:\d{1,2}[:：]\d{2}|[\d零一二两三四五六七八九十]{1,3}点(?:半)?)"
                r".{0,30}从.{1,40}出发",
                content,
                re.S,
            )
            and re.search(
                r"(?:先去|先到|先参观).+?(?:再去|然后去|接着去|最后去|下午去)", content, re.S
            )
        ):
            return True
    return False


CHINESE_NUMERALS = "零〇一二两三四五六七八九十百千万"
STATED_DURATION = re.compile(
    rf"半小时|[\d{CHINESE_NUMERALS}]+(?:[.．]\d+)?\s*(?:个半?)?\s*(?:分钟|小时|钟头|刻钟)"
    rf"|(?:停留|参观|游览|逛|用餐)\s*[\d{CHINESE_NUMERALS}]+分"
)
DAY_COUNT = re.compile(
    rf"(?<![第月多\d{CHINESE_NUMERALS}])([1-9][0-9]*|[{CHINESE_NUMERALS}]+)"
    r"\s*(日游|天(?!后|前|内|以|之)|日[一二两三四五六七八九\d]夜|(?:个)?(?:周|星期)(?!后|前|内|以|之))"
)
DAY_NUMBER = re.compile(rf"第\s*([1-9][0-9]*|[{CHINESE_NUMERALS}]+)\s*[天日]")
CONTINUED_STAY = re.compile(r"^(?:那就|那)?\s*(?:再|然后|接着|接下来|最后|另外)")
RESIZE_TRIP = re.compile(r"改成|改为|调整为|调整成|延长|缩短|总共|一共|合计|只玩|安排|规划|想玩")
ADD_TRIP_DAYS = re.compile(r"(?:再|额外)\s*(?:加|多玩|增加|多留)")

CONTEXT_MESSAGE_LIMIT = 21
CONTEXT_CHARACTER_LIMIT = 9_000


def creation_context(history: list[dict]) -> list[dict]:
    """Keep recent complete turns and retain the initial request when older turns are trimmed."""
    if (
        len(history) <= CONTEXT_MESSAGE_LIMIT
        and sum(len(item["content"]) for item in history) <= CONTEXT_CHARACTER_LIMIT
    ):
        return history
    anchor = history[0]
    latest = history[-1]
    selected = []
    remaining = CONTEXT_CHARACTER_LIMIT - len(anchor["content"]) - len(latest["content"])
    past = history[:-1]
    # History is persisted as user/assistant pairs, followed by the newest user message.
    for index in range(len(past) - 2, 0, -2):
        pair = past[index : index + 2]
        characters = sum(len(item["content"]) for item in pair)
        if len(selected) + 4 > CONTEXT_MESSAGE_LIMIT or characters > remaining:
            break
        selected[:0] = pair
        remaining -= characters
    return [anchor, *selected, latest]


def parse_day_count(text: str) -> int | None:
    text = DAY_NUMBER.sub("", text)
    matches = list(DAY_COUNT.finditer(text))
    if not matches:
        return None

    def duration(match):
        number = day_number(match[1])
        return number * 7 if number and match[2].endswith(("周", "星期")) else number

    for match in matches:
        prefix = text[max(0, match.start() - 4) : match.start()].rstrip()
        suffix = text[match.end() :].lstrip()
        if (
            "日" in match[0]
            or prefix.endswith(("总共", "一共", "共", "合计", "安排", "规划", "计划", "上述"))
            or re.match(r"(?:的)?(?:行程|旅行|旅程|计划)", suffix)
        ):
            return duration(match)
    sections = [
        re.split(r"[。！？!?\n]", text[left.end() : right.start()])[-1]
        for left, right in zip(matches, matches[1:])
    ]
    if sections and all(
        re.search(r"再|然后|接着|接下来|最后|之后|[，,；;、]", section)
        and not re.search(r"或|到\s*$|至\s*$|^\s*[-~到至]", section)
        for section in sections
    ):
        return sum(duration(match) or 0 for match in matches)
    return duration(matches[0])


def requested_day_count(requests: Iterable[str]) -> int | None:
    total = None
    for request in requests:
        if (days := parse_day_count(request)) is not None:
            total = (total or 0) + days if CONTINUED_STAY.match(request) else days
    return total


def day_number(value: str) -> int | None:
    if value.isascii() and value.isdecimal():
        return int(value)
    digits = {character: index for index, character in enumerate("零一二三四五六七八九")}
    digits.update({"两": 2, "〇": 0})
    units = {"十": 10, "百": 100, "千": 1000}
    if all(character in digits for character in value):
        return day_number("".join(str(digits[character]) for character in value))
    total = section = digit = 0
    for character in value:
        if character in units:
            section += (digit or 1) * units[character]
            digit = 0
        elif character == "万":
            total += (section + digit or 1) * 10_000
            section = digit = 0
        else:
            digit = digits[character]
    return total + section + digit or None


def _day_snapshot(draft: Draft, day: int) -> Snapshot | None:
    result = draft.result
    trip = result.trip.for_day(day)
    if result.schedule:
        return Snapshot(trip=trip, schedule=result.schedule.for_day(day))
    partial = result.day_previews.get(day)
    if not partial or any(issue.day in {None, day} for issue in result.conflicts):
        return None
    scheduled = {item.activity_id for item in partial.items}
    if any(not activity.optional and activity.id not in scheduled for activity in trip.activities):
        return None
    trip = trip.model_copy(update={"activities": [a for a in trip.activities if a.id in scheduled]})
    return Snapshot(trip=trip, schedule=Schedule(items=partial.items, legs=partial.legs))


def _same_day(left: Snapshot, right: Snapshot) -> bool:
    return left.trip.as_day() == right.trip.as_day() and left.schedule == right.schedule


class TripService:
    def __init__(
        self,
        repository: TripStore,
        travel_data: TravelData,
        agent: TripAgent | None = None,
        *,
        scheduler: Scheduler = plan,
    ):
        self.repository = repository
        self.travel_data = travel_data
        self.agent = agent
        self.scheduler = scheduler

    def create(self, data: TripInput, trip_id: str | None = None) -> Draft:
        if trip_id is not None and self.repository.current(trip_id)[0] != 0:
            raise TripError("already_confirmed", "行程已有正式版本，请通过调整入口修改", 409)
        maps = self.travel_data.session(data.city)
        return self.repository.save_draft(
            trip_id, 0, self.scheduler(hydrate(data, maps), maps), maps.trace
        )

    def _basis(self, trip_id: str) -> tuple[int, Snapshot, MapSession]:
        base, previous = self.repository.current(trip_id)
        if previous is None:
            raise TripError("no_confirmed_version", "请先确认第一份行程草稿", 409)
        return base, previous, self.travel_data.for_trip(previous.trip)

    def drafts(self, trip_id: str) -> list[Draft]:
        drafts = [self.with_previews(draft) for draft in self.repository.drafts(trip_id)]
        # The oldest draft predates any edits. Legacy plans listed each new stop as a change.
        if drafts and drafts[-1].base_version == 0 and drafts[-1].result.differences:
            first = drafts[-1]
            drafts[-1] = first.model_copy(
                update={"result": first.result.model_copy(update={"differences": []})}
            )
        return drafts

    def with_previews(self, draft: Draft) -> Draft:
        result = draft.result
        if draft.status != "blocked" or result.day_previews:
            return draft
        trip = result.trip
        maps = self.travel_data.for_trip(trip)
        maps.seed_route_trace(draft.trace)
        previews = {}
        for day in range(1, trip.day_count + 1):
            if preview := preview_day(trip.for_day(day), maps):
                previews[day] = preview
        return draft.model_copy(
            update={"result": result.model_copy(update={"day_previews": previews})}
        )

    def _day_approvals(self, trip_id: str) -> list[DayApproval]:
        if isinstance(self.repository, DayApprovalStore):
            return self.repository.day_approvals(trip_id)
        return []

    def day_status(self, trip_id: str, draft_id: str) -> list[DayApprovalStatus]:
        draft = self.with_previews(self.repository.draft(trip_id, draft_id))
        _, current = self.repository.current(trip_id)
        approved = {item.snapshot.trip.date: item.snapshot for item in self._day_approvals(trip_id)}
        if current:
            for day in range(1, current.trip.day_count + 1):
                snapshot = current.for_day(day)
                approved.setdefault(snapshot.trip.date, snapshot)
        statuses = []
        for day in range(1, draft.result.trip.day_count + 1):
            candidate = _day_snapshot(draft, day)
            date = draft.result.trip.for_day(day).date
            saved = approved.get(date)
            confirmed = candidate is not None and saved is not None and _same_day(candidate, saved)
            statuses.append(
                DayApprovalStatus(
                    day=day,
                    date=date,
                    ready=candidate is not None,
                    confirmed=confirmed,
                    changed_since_confirmation=saved is not None and not confirmed,
                )
            )
        return statuses

    def approve_day(self, trip_id: str, draft_id: str, day: int) -> DayApproval:
        draft = self.with_previews(self.repository.draft(trip_id, draft_id))
        snapshot = _day_snapshot(draft, day)
        if snapshot is None:
            raise TripError("day_not_ready", "当天还有待处理的问题，请先补齐路线或调整安排", 409)
        if not isinstance(self.repository, DayApprovalStore):
            raise TripError("day_approval_unavailable", "当前存储不支持按天确认", 503)
        return self.repository.approve_day(trip_id, draft_id, snapshot)

    def confirmed_days(self, trip_id: str) -> list[Snapshot]:
        _, snapshot = self.repository.current(trip_id)
        days = {}
        if snapshot:
            for number in range(1, snapshot.trip.day_count + 1):
                day = snapshot.for_day(number)
                days[day.trip.date] = day
        days.update(
            {item.snapshot.trip.date: item.snapshot for item in self._day_approvals(trip_id)}
        )
        return [days[date] for date in sorted(days)]

    def _combine_day(
        self,
        full_trip: Trip,
        schedule: Schedule | None,
        result: PlanningResult,
        day: int,
        maps: MapSession,
        *,
        allow_optional_skips: bool = True,
    ) -> PlanningResult:
        if full_trip.day_count == 1:
            return result
        if result.trip.date != full_trip.for_day(day).date:
            raise TripError("itinerary_day_date", "本次调整须保留该天的日期。")
        if self.agent and self.agent.settings.replan_strategy == "full" and schedule:
            updated = full_trip.with_day(day, result.budget_request or result.trip)
            return self.scheduler(
                updated,
                maps,
                Snapshot(trip=full_trip, schedule=schedule),
                allow_optional_skips=allow_optional_skips,
            )
        if result.budget_request:
            requested = full_trip.with_day(day, result.budget_request)
            cap = requested.total_budget_cents
            # Only a binding shared cap requires reconsidering otherwise unchanged days.
            if (
                not schedule
                or not result.schedule
                or (
                    cap is not None
                    and sum(
                        cost or 0
                        for d in (requested, *requested.additional_days)
                        for cost in budget_items(d)
                    )
                    > cap
                )
            ):
                previous = Snapshot(trip=full_trip, schedule=schedule) if schedule else None
                return self.scheduler(
                    requested, maps, previous, allow_optional_skips=allow_optional_skips
                )
        trip = full_trip.with_day(day, result.trip)
        resulting_schedule = None
        conflicts = [issue.model_copy(update={"day": day}) for issue in result.conflicts]
        if result.schedule is not None:
            if schedule is None:
                maps.seed_routes(Snapshot(trip=result.trip, schedule=result.schedule))
                return self.scheduler(trip, maps, allow_optional_skips=allow_optional_skips)
            resulting_schedule = schedule.with_day(day, result.schedule)
        conflicts.extend(transfer_conflicts(trip))
        previews = {}
        if conflicts:
            if schedule is not None:
                previews = {
                    number: schedule.for_day(number)
                    for number in range(1, trip.day_count + 1)
                    if number != day
                }
            else:
                for number in range(1, trip.day_count + 1):
                    if number != day and (preview := preview_day(trip.for_day(number), maps)):
                        previews[number] = preview
            if preview := result.schedule or result.day_previews.get(1):
                previews[day] = preview
        return review_trip_budget(
            result.model_copy(
                update={
                    "trip": trip,
                    "schedule": None if conflicts else resulting_schedule,
                    "day_previews": previews,
                    "conflicts": conflicts,
                    "differences": [diff.for_day(day) for diff in result.differences],
                }
            )
        )

    def candidates(self, trip_id: str, day: int, draft_id: str | None = None):
        """Compare adjacent swaps without crossing fixed appointments or changing other days."""
        base, current = self.repository.current(trip_id)
        if draft_id:
            draft = self._editable_draft(trip_id, draft_id, base)
            trip, schedule = draft.result.trip, draft.result.schedule
        elif current:
            trip, schedule = current.trip, current.schedule
        else:
            raise TripError("no_confirmed_version", "请先选择要比较的草稿", 409)
        daily = trip.for_day(day)
        prior = schedule.for_day(day) if schedule else Schedule(items=[], legs=[])
        baseline = Snapshot(trip=daily, schedule=prior)
        maps = self.travel_data.for_trip(trip)
        if draft_id:
            self._reuse_draft_routes(draft, maps)
        else:
            maps.seed_routes(current)
        activities = daily.activities
        original = [a.id for a in activities]
        orders = [original]
        for i, (left, right) in enumerate(zip(activities, activities[1:])):
            if left.locked or right.locked or left.terminal or right.terminal:
                continue
            if not same_city(left.place.city, right.place.city):
                continue
            orders.append([*original[:i], right.id, left.id, *original[i + 2 :]])
        starts = {item.activity_id: minutes(item.start) for item in prior.items}
        ranked = {}
        rejected = []
        for order in orders:
            changes = Changes(operations=[Reorder(activity_ids=order)], day=day, base_version=base)
            result = reschedule_changes(baseline, changes, maps, self.scheduler)
            full = self._combine_day(trip, schedule, result, day, maps)
            if full.schedule is None:
                rejected.extend(full.conflicts)
                continue
            accepted = full.schedule.for_day(day)
            ids = tuple(item.activity_id for item in accepted.items)
            if ids in ranked:
                continue
            shift = sum(
                abs(minutes(item.start) - starts.get(item.activity_id, minutes(item.start)))
                for item in accepted.items
            )
            travel = sum(leg.route.minutes for leg in accepted.legs)
            ranked[ids] = {
                "changes": changes,
                "schedule": accepted,
                "score": (len(original) - len(ids), shift, travel),
                "warnings": full.warnings,
            }
        return {
            "options": sorted(ranked.values(), key=lambda item: item["score"]),
            "conflicts": [] if ranked else rejected,
        }

    def change(self, trip_id: str, changes: Changes) -> Draft:
        base, previous, maps = self._basis(trip_id)
        if changes.base_version is not None and changes.base_version != base:
            raise TripError("stale_version", "行程已更新，请打开最新版本后再选择地点", 409)
        daily = previous.for_day(changes.day)
        maps.seed_routes(previous)
        result = reschedule_changes(daily, changes, maps, self.scheduler)
        result = self._combine_day(previous.trip, previous.schedule, result, changes.day, maps)
        return self.repository.save_draft(trip_id, base, result, maps.trace)

    def _editable_draft(
        self, trip_id: str, draft_id: str, base: int, *, statuses=("pending", "blocked")
    ) -> Draft:
        draft = self.repository.draft(trip_id, draft_id)
        if draft.base_version != base or draft.status not in statuses:
            raise TripError("stale_draft", "请打开当前可编辑的草稿再试", 409)
        return draft

    @staticmethod
    def _reuse_draft_routes(draft: Draft, maps: MapSession) -> list[ToolCall]:
        result = draft.result
        reused = maps.seed_route_trace(draft.trace)
        if result.schedule:
            maps.seed_routes(Snapshot(trip=result.trip, schedule=result.schedule))
        else:
            for day, preview in result.day_previews.items():
                maps.seed_day_routes(result.trip.for_day(day), preview)
        return reused

    def _save_recalculation(
        self,
        trip_id: str,
        base: int,
        result: PlanningResult,
        maps: MapSession,
        reused: list[ToolCall],
    ) -> Draft:
        trace = maps.trace if result.schedule is not None else [*reused, *maps.trace]
        return self.repository.save_draft(trip_id, base, result, trace)

    def change_draft(self, trip_id: str, draft_id: str, changes: Changes) -> Draft:
        base, previous = self.repository.current(trip_id)
        if changes.base_version is not None and changes.base_version != base:
            raise TripError("stale_version", "行程已更新，请打开最新版本后再选择地点", 409)
        draft = self._editable_draft(trip_id, draft_id, base)
        trip, schedule = draft.result.trip, draft.result.schedule
        daily = trip.for_day(changes.day)
        maps = self.travel_data.for_trip(trip)
        prior = schedule.for_day(changes.day) if schedule else None
        reused = self._reuse_draft_routes(draft, maps)
        if previous is not None:
            maps.seed_routes(previous)
        baseline = Snapshot(trip=daily, schedule=prior or Schedule(items=[], legs=[]))
        result = reschedule_changes(baseline, changes, maps, self.scheduler)
        result = self._combine_day(trip, schedule, result, changes.day, maps)
        return self._save_recalculation(trip_id, base, result, maps, reused)

    def change_route_mode(self, trip_id: str, update: RouteModeUpdate) -> Draft:
        base, previous = self.repository.current(trip_id)
        if base != update.base_version:
            raise TripError("stale_version", "行程已更新，请从最新版本选择出行方式", 409)
        draft = None
        if update.draft_id is not None:
            draft = self._editable_draft(trip_id, update.draft_id, base)
            trip, schedule = draft.result.trip, draft.result.schedule
            previous = Snapshot(trip=trip, schedule=schedule) if schedule is not None else None
        elif previous is not None:
            trip = previous.trip
        else:
            raise TripError("no_confirmed_version", "请打开草稿后选择出行方式", 409)
        full_trip = trip
        full_schedule = previous.schedule if previous else None
        trip = full_trip.for_day(update.day)
        previous_day = previous.for_day(update.day) if previous else None
        stops = {activity.id: index for index, activity in enumerate(trip.activities)}
        if update.activity_id not in stops:
            raise TripError("activity_not_found", "请从当前行程中选择要调整的路段")
        index = stops[update.activity_id]
        activity = trip.activities[index]
        origin = trip.activities[index - 1].place if index else trip.origin
        if origin.id == activity.place_id:
            raise TripError("same_place", "起终点是同一地点，无需选择出行方式")
        activities = trip.activities.copy()
        if trip.auto_transport or update.mode != leg_mode(
            origin.city, activity.place.city, trip.mode, activity.travel_mode
        ):
            activities[index] = activity.model_copy(update={"travel_mode": update.mode})
        revised = trip.model_copy(update={"activities": activities})
        maps = self.travel_data.for_trip(full_trip)
        reused = self._reuse_draft_routes(draft, maps) if draft is not None else []
        if draft is None and previous is not None:
            maps.seed_routes(previous)
        result = self.scheduler(revised, maps, previous_day, allow_optional_skips=False)
        result = self._combine_day(
            full_trip, full_schedule, result, update.day, maps, allow_optional_skips=False
        )
        return self._save_recalculation(trip_id, base, result, maps, reused)

    def refresh_routes(self, trip_id: str, draft_id: str, refresh: DraftRefresh) -> Draft:
        base, previous = self.repository.current(trip_id)
        draft = self._editable_draft(trip_id, draft_id, base)
        trip = draft.result.trip
        maps = self.travel_data.for_trip(trip)
        reused = self._reuse_draft_routes(draft, maps)
        if previous is not None:
            maps.seed_routes(previous)
        if (day := refresh.replan_day) is not None:
            daily = trip.for_day(day)
            schedule = draft.result.schedule
            preview = schedule.for_day(day) if schedule else draft.result.day_previews.get(day)
            if preview is None:
                preview = preview_day(daily, maps)
            baseline = Snapshot(
                trip=daily,
                schedule=Schedule(**preview.model_dump())
                if preview
                else Schedule(items=[], legs=[]),
            )
            result = recalculate_day(baseline, maps, self.scheduler)
            result = self._combine_day(trip, schedule, result, day, maps)
        else:
            result = self.scheduler(trip, maps, previous, allow_optional_skips=False)
        if result.model_dump(exclude={"differences"}) == draft.result.model_dump(
            exclude={"differences"}
        ):
            return draft.model_copy(update={"trace": [*reused, *maps.trace]})
        return self._save_recalculation(trip_id, base, result, maps, reused)

    def replan(self, trip_id: str, update: PositionUpdate) -> Draft:
        base, previous, maps = self._basis(trip_id)
        if base != update.base_version:
            raise TripError("stale_version", "行程已更新，请根据最新行程选择下一站", 409)
        daily = previous.for_day(update.day)
        trip = daily.trip
        if update.departure >= trip.end_by:
            raise TripError("outside_day", "当前位置的出发时间必须早于行程结束时间")
        if trip.completed_activities and update.departure < trip.departure:
            raise TripError("outside_progress", "当前位置的出发时间不能早于上次更新的时间")
        stops = {activity.id: index for index, activity in enumerate(trip.activities)}
        if update.next_activity_id not in stops:
            raise TripError("activity_not_found", "请从剩余行程中选择下一站")
        index = stops[update.next_activity_id]
        remaining = trip.activities[index:]
        origin = maps.place(update.place_id, city=update.city or trip.city)
        next_stop = remaining[0]
        if next_stop.travel_mode in RAIL_MODES and same_city(origin.city, next_stop.place.city):
            next_stop = next_stop.model_copy(update={"travel_mode": None})
        # Keep the next stop the user explicitly selected, even if it was originally optional.
        remaining[0] = next_stop.model_copy(update={"optional": False})
        completed = [
            CompletedActivity(
                id=activity.id,
                title=activity.title,
                place=activity.place,
                estimated_cost_cents=activity.estimated_cost_cents,
            )
            for activity in trip.activities[:index]
        ]
        completed_walking = sum(
            leg.route.minutes for leg in daily.schedule.legs[:index] if leg.route.mode == "walking"
        )
        revised = trip.model_copy(
            update={
                "origin_id": update.place_id,
                "origin": origin,
                "origin_city": origin.city if not same_city(origin.city, trip.city) else None,
                "departure": update.departure,
                "activities": remaining,
                "completed_activities": [*trip.completed_activities, *completed],
                "completed_walking_minutes": trip.completed_walking_minutes + completed_walking,
                "from_current_position": True,
            }
        )
        result = self.scheduler(revised, maps, daily)
        result = self._combine_day(previous.trip, previous.schedule, result, update.day, maps)
        return self.repository.save_draft(trip_id, base, result, maps.trace)

    def adjust(self, trip_id: str, adjustment: Adjustment) -> ChatResult:
        base, previous, maps = self._basis(trip_id)
        return self._edit_chat(adjustment, trip_id, base, previous.trip, previous.schedule, maps)

    @staticmethod
    def creation_scope(creation: Creation):
        form = creation.previous_form
        return f"form:{sha256(form.model_dump_json().encode()).hexdigest()}" if form else None

    def create_in_chat(self, creation: Creation) -> ChatResult:
        form = creation.previous_form
        return self._chat(
            creation,
            self.travel_data.session(creation.city or ""),
            prepare_form=creation.prepare_form,
            conversation_first=creation.conversation_first and form is None,
            plan_requested=creation.plan_requested,
            revision_form=form,
            revision_scope=self.creation_scope(creation),
        )

    def creation_history(self, clarification_id: str) -> ChatResult:
        messages, trace = self.repository.creation_clarification("", clarification_id)
        maps = self.travel_data.session("")
        maps.trace = trace
        return ChatResult(
            status="clarification",
            question=messages[-1]["content"],
            clarification_id=clarification_id,
            suggestions=maps.recent_suggestions(),
            messages=messages,
        )

    def revise_in_chat(self, trip_id: str, draft_id: str, adjustment: Adjustment) -> ChatResult:
        base, previous = self.repository.current(trip_id)
        draft = self.with_previews(self._editable_draft(trip_id, draft_id, base))
        trip, schedule = draft.result.trip, draft.result.schedule
        maps = self.travel_data.for_trip(trip)
        reused = self._reuse_draft_routes(draft, maps)
        if previous is not None:
            maps.seed_routes(previous)
        if not adjustment.clarification_id:
            maps.trace.extend(reused)
        return self._edit_chat(
            adjustment,
            trip_id,
            base,
            trip,
            schedule,
            maps,
            scope=f"draft:{draft_id}",
            previews=draft.result.day_previews,
        )

    def _edit_chat(
        self,
        adjustment: Adjustment,
        trip_id: str,
        base: int,
        trip: Trip,
        schedule: Schedule | None,
        maps: MapSession,
        *,
        scope: str | None = None,
        previews: dict[int, DaySchedule] | None = None,
    ) -> ChatResult:
        saved = self.chat_history(adjustment, trip_id, base, scope, maps.city)
        requests = [
            adjustment.request,
            *(item["content"] for item in reversed(saved[0]) if item["role"] == "user"),
        ]
        count = None
        for content in requests:
            days = parse_day_count(content)
            if days and ADD_TRIP_DAYS.search(content):
                count = trip.day_count + days
                break
            if days and RESIZE_TRIP.search(content):
                count = days
                break
        match = next((match for content in requests if (match := DAY_NUMBER.search(content))), None)
        selected_day = day_number(match[1]) if match else None
        if selected_day and selected_day > trip.day_count:
            count = max(count or 0, selected_day)
        if count is not None and count != trip.day_count:
            return self._chat(
                adjustment,
                maps,
                trip_id,
                base,
                revision_form=trip,
                revision_scope=scope,
                saved=saved,
                required_days=count,
                compare_to=Snapshot(trip=trip, schedule=schedule) if schedule else None,
            )
        day = selected_day or adjustment.day
        daily = trip.for_day(day)
        maps.city = daily.city
        day_schedule = schedule.for_day(day) if schedule else None
        if day_schedule is None and previews and (preview := previews.get(day)):
            day_schedule = Schedule(items=preview.items, legs=preview.legs)
        baseline = Snapshot(trip=daily, schedule=day_schedule or Schedule(items=[], legs=[]))
        return self._chat(
            adjustment,
            maps,
            trip_id,
            base,
            baseline,
            revision_scope=scope,
            parent=(trip, schedule, day) if trip.additional_days else None,
            saved=saved,
        )

    def chat_history(self, adjustment, trip_id, base, revision_scope, city):
        identifier = adjustment.clarification_id
        if identifier is None:
            return [], []
        if trip_id is not None and revision_scope is None:
            return self.repository.clarification(trip_id, base, identifier)
        return self.repository.creation_clarification(revision_scope or city, identifier)

    def _chat(
        self,
        adjustment: Adjustment,
        maps: MapSession,
        trip_id: str | None = None,
        base: int = 0,
        previous: Snapshot | None = None,
        *,
        prepare_form: bool = False,
        conversation_first: bool = False,
        plan_requested: bool = False,
        revision_form: TripForm | None = None,
        revision_scope: str | None = None,
        parent: tuple[Trip, Schedule | None, int] | None = None,
        saved: tuple[list[dict], list[ToolCall]] | None = None,
        required_days: int | None = None,
        compare_to: Snapshot | None = None,
    ) -> ChatResult:
        if self.agent is None:
            raise TripError(
                "agent_unconfigured", "请先为选定的模型配置 API Key，例如 TRIP_QWEN_API_KEY", 503
            )
        scope = revision_scope or maps.city
        use_version_clarification = trip_id is not None and revision_scope is None
        if saved is None:
            saved = self.chat_history(adjustment, trip_id, base, revision_scope, maps.city)
        messages, trace = saved
        maps.trace.extend(trace)
        if previous is not None:
            maps.seed_route_trace(trace)
        content = adjustment.request
        if plan_requested and content != "安排行程":
            content += "\n安排行程"
        travel_mode = None
        endpoints = (None, None)
        if isinstance(adjustment, Creation):
            previous_mode = conversation_travel_mode(messages)
            travel_mode = (
                adjustment.travel_mode
                if "travel_mode" in adjustment.model_fields_set
                else previous_mode
            )
            if travel_mode != previous_mode:
                label = MODE_LABELS[travel_mode] if travel_mode else "按对话"
                content += f"\n{TRAVEL_MODE_SELECTION}{label}。"
            endpoints = tuple(
                maps.place(selection.place_id, city=selection.city or adjustment.city)
                if selection
                else None
                for selection in (adjustment.origin, adjustment.destination)
            )
        messages.append({"role": "user", "content": content})
        context = (
            messages
            if self.agent.settings.context_strategy == "full"
            else creation_context(messages)
        )
        context_stats = ContextStats(
            history_messages=len(messages),
            included_messages=len(context),
            included_characters=sum(len(item["content"]) for item in context),
        )
        if required_days is None and trip_id is None:
            required_days = requested_day_count(
                item["content"] for item in messages if item["role"] == "user"
            )
        try:
            state = self.agent.invoke(
                previous,
                maps,
                context,
                notes=context_notes(messages, context),
                history=messages,
                strategy=adjustment.agent_strategy,
                prepare_form=prepare_form,
                revision_form=revision_form,
                conversation_first=conversation_first,
                discussion_only=conversation_first
                and not (plan_requested or planning_requested(messages)),
                required_days=required_days,
                travel_mode=travel_mode,
                endpoints=endpoints,
                allow_default_shortening=not any(
                    STATED_DURATION.search(message["content"])
                    for message in messages
                    if message["role"] == "user"
                ),
            )
        except TripError as error:
            maps.failure("agent_request", {"operation": "adjust" if trip_id else "create"}, error)
            raise
        context_stats.execution = state.get("execution")
        suggestions = maps.recent_suggestions()
        if "result" in state:
            result = state["result"]
            if parent is not None:
                trip, schedule, day = parent
                result = self._combine_day(trip, schedule, result, day, maps)
            elif compare_to and result.schedule:
                result.differences = describe_changes(
                    result.trip, result.trip, result.schedule, compare_to
                )
            draft = self.repository.save_draft(trip_id, base, result, maps.trace)
            return ChatResult(
                status="draft",
                draft=draft,
                suggestions=suggestions,
                trace=maps.trace,
                messages=messages if conversation_first else None,
                context=context_stats,
            )
        if "trip_form" in state:
            return ChatResult(
                status="editable_form",
                trip_form=state["trip_form"],
                suggestions=suggestions,
                trace=maps.trace,
                context=context_stats,
            )
        question = state["question"]
        messages.append({"role": "assistant", "content": question})
        clarification = (
            self.repository.save_clarification(trip_id, base, messages, maps.trace)
            if use_version_clarification
            else self.repository.save_creation_clarification(
                scope,
                messages,
                maps.trace,
                previous_id=adjustment.clarification_id if conversation_first else None,
            )
        )
        return ChatResult(
            status="clarification",
            question=question,
            clarification_id=clarification,
            suggestions=suggestions,
            trace=maps.trace,
            messages=messages if conversation_first else None,
            context=context_stats,
        )

    def restore(self, trip_id: str, version: int) -> Draft:
        base, previous, _ = self._basis(trip_id)
        historic = self.repository.version(trip_id, version)
        trip = historic.trip
        maps = self.travel_data.for_trip(trip)
        # Restore the selected snapshot as the target; use the current version for the displayed diff.
        result = self.scheduler(trip, maps, historic)
        if result.schedule:
            result.differences = describe_changes(trip, result.trip, result.schedule, previous)
        return self.repository.save_draft(trip_id, base, result, maps.trace)
