"""Shared itinerary, travel, API and storage data contracts."""

from datetime import date, time
from hashlib import sha256
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    model_validator,
)


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def clock_text_input(value: object) -> object:
    if not isinstance(value, str):
        return value
    value = value.strip()
    if len(value) >= 2 and (value[0], value[-1]) in {('"', '"'), ("'", "'"), ("“", "”")}:
        return value[1:-1].strip()
    return value


def minute_precision(value: time) -> time:
    if value.tzinfo is not None or value.second or value.microsecond:
        raise ValueError("时间必须为当地时区的 HH:MM，精确到分钟")
    return value


Clock = Annotated[time, BeforeValidator(clock_text_input), AfterValidator(minute_precision)]
Name = Annotated[str, StringConstraints(min_length=1, max_length=80)]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[\w-]+$")]
Adcode = Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")]
DayDate = date
Duration = Annotated[int, Field(ge=1, le=720, strict=True)]
Cents = Annotated[int, Field(ge=0, le=100_000_000, strict=True)]
Mode = Literal["walking", "cycling", "transit", "driving", "rail", "high_speed_rail"]
Meal = Literal["lunch", "dinner"]
RAIL_MODES = {"rail", "high_speed_rail"}
MODE_LABELS: dict[Mode, str] = {
    "walking": "步行",
    "cycling": "骑行",
    "transit": "公交地铁",
    "driving": "驾车",
    "rail": "铁路",
    "high_speed_rail": "高铁/动车",
}
TRAVEL_MODE_SELECTION = "出行方式选择："
RoutePreference = Literal["shortest", "fastest"]
Coordinate = tuple[Annotated[float, Field(ge=-180, le=180)], Annotated[float, Field(ge=-90, le=90)]]


def minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def clock(value: int) -> time:
    return time(*divmod(value, 60))


def clock_text(value: int) -> str:
    hour, minute = divmod(value, 60)
    return f"{hour:02d}:{minute:02d}"


class Window(Schema):
    opens: Clock
    closes: Clock

    @model_validator(mode="after")
    def check_order(self):
        if self.opens >= self.closes:
            raise ValueError("开放时间必须早于关闭时间，且在同一天内")
        return self


class Place(Schema):
    id: Identifier
    name: Name
    city: Name
    city_code: str | None = None
    adcode: Adcode | None = None
    longitude: float | None = Field(default=None, ge=-180, le=180)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    address: str = ""
    source: str
    type_code: str | None = None
    type_name: str | None = None
    hours_note: str | None = None
    phone: str | None = None
    rating: float | None = Field(default=None, ge=0, le=5)


class ActivityInput(Schema):
    id: Identifier
    place_id: Identifier
    title: Name
    city: Name | None = Field(default=None, description="本站所在城市；省略时沿用当天的目的城市")
    travel_mode: Mode | None = Field(
        default=None, description="从上一站或出发地点前往此活动的交通方式"
    )
    duration_minutes: Duration
    minimum_minutes: Duration | None = None
    preferred_start: Clock | None = None
    earliest_start: Clock | None = None
    latest_finish: Clock | None = None
    fixed_start: Clock | None = None
    latest_arrival: Clock | None = None
    optional: bool = False
    terminal: bool = False
    opening_hours: list[Window] | None = Field(default=None, max_length=8)
    hours_source: Name | None = None
    estimated_cost_cents: Cents | None = Field(
        default=None, description="用户提供的本站门票、餐费、前往本站交通等费用合计，人民币分"
    )

    @property
    def minimum(self) -> int:
        return self.minimum_minutes or self.duration_minutes

    @property
    def locked(self) -> bool:
        return self.fixed_start is not None or self.latest_arrival is not None

    @model_validator(mode="after")
    def check_constraints(self):
        if self.minimum > self.duration_minutes:
            raise ValueError("最短停留时间不能超过计划停留时间")
        if self.locked and (self.optional or self.minimum != self.duration_minutes):
            raise ValueError("固定预约必须保留，且停留时间固定")
        if (self.opening_hours is None) != (self.hours_source is None):
            raise ValueError("开放时段和来源需同时填写，空时段表示当天关闭")
        if self.fixed_start and self.earliest_start and self.fixed_start < self.earliest_start:
            raise ValueError("固定开始时间早于活动允许的最早开始时间")
        if self.earliest_start and self.latest_finish and self.earliest_start >= self.latest_finish:
            raise ValueError("活动最早开始时间必须早于最晚结束时间")
        return self


class Activity(ActivityInput):
    place: Place


class RestRule(Schema):
    every_minutes: Duration
    duration_minutes: Duration


class DiningPreferences(Schema):
    preferred_cuisines: list[Name] = Field(default_factory=list, max_length=10)
    avoid_foods: list[Name] = Field(default_factory=list, max_length=10)


class DayConstraints(Schema):
    max_walk_leg_minutes: Duration | None = None
    max_walk_total_minutes: Duration | None = None
    rest: RestRule | None = None
    dining: DiningPreferences | None = None
    budget_cents: Cents | None = None


class DayInput(Schema):
    date: date
    city: Name | None = Field(
        default=None, description="当天的主要目的城市；省略时沿用行程首日城市"
    )
    origin_id: Identifier
    origin_city: Name | None = Field(
        default=None, description="当天起点城市。跨城当天若与目的城市不同则必须填写"
    )
    departure: Clock
    end_by: Clock = time(23, 59)
    mode: Mode = "walking"
    auto_transport: bool = Field(
        default=False, description="未指定的市内路段自动比较步行和公交地铁"
    )
    route_preference: RoutePreference | None = None
    constraints: DayConstraints | None = None
    activities: list[ActivityInput] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def check_day(self):
        if self.departure >= self.end_by:
            raise ValueError("出发时间必须早于行程结束时间")
        if len({activity.id for activity in self.activities}) != len(self.activities):
            raise ValueError("活动 ID 必须唯一")
        if all(activity.optional for activity in self.activities):
            raise ValueError("行程至少需要一项必去活动")
        return self


class TripInput(DayInput):
    title: Name
    city: Name
    total_budget_cents: Cents | None = None
    additional_days: list[DayInput] = Field(
        default_factory=list, description="从第二天开始，按日期连续排列的每日安排"
    )

    @model_validator(mode="after")
    def check_dates(self):
        if any(
            (day.date - self.date).days != offset
            for offset, day in enumerate(self.additional_days, start=1)
        ):
            raise ValueError("多日行程必须按连续日期排列")
        return self


class CompletedActivity(Schema):
    id: Identifier
    title: Name
    place: Place
    estimated_cost_cents: Cents | None = None


class TripDay(DayInput):
    origin: Place
    activities: list[Activity] = Field(min_length=1, max_length=8)
    completed_activities: list[CompletedActivity] = Field(default_factory=list)
    completed_walking_minutes: int = Field(default=0, ge=0)
    from_current_position: bool = False

    @model_validator(mode="after")
    def check_completed_activities(self):
        identifiers = [activity.id for activity in [*self.completed_activities, *self.activities]]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("已完成的活动和剩余活动必须使用不同的 ID")
        return self


class TripForm(TripInput):
    origin: Place
    activities: list[Activity] = Field(min_length=1, max_length=8)
    additional_days: list[TripDay] = Field(default_factory=list)

    def as_day(self) -> TripDay:
        return TripDay.model_validate(self.model_dump(include=set(TripDay.model_fields)))

    def date_slice(self, start: int, end: int) -> "TripForm | None":
        if start > len(self.additional_days):
            return None
        if start == 0:
            return self.model_copy(update={"additional_days": self.additional_days[: end - 1]})
        first = self.additional_days[start - 1]
        return TripForm(
            title=self.title,
            city=first.city or self.city,
            total_budget_cents=self.total_budget_cents,
            **first.model_dump(
                exclude={
                    "city",
                    "completed_activities",
                    "completed_walking_minutes",
                    "from_current_position",
                }
            ),
            additional_days=self.additional_days[start : end - 1],
        )


class Trip(TripForm):
    completed_activities: list[CompletedActivity] = Field(default_factory=list)
    completed_walking_minutes: int = Field(default=0, ge=0)
    from_current_position: bool = False

    @model_validator(mode="after")
    def check_completed_activities(self):
        identifiers = [activity.id for activity in [*self.completed_activities, *self.activities]]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("已完成的活动和剩余活动必须使用不同的 ID")
        return self

    @property
    def day_count(self) -> int:
        return 1 + len(self.additional_days)

    def for_day(self, day: int) -> "Trip":
        if not 1 <= day <= self.day_count:
            raise TripError("day_not_found", "请选择行程中已有的日期")
        if day == 1:
            return self.model_copy(update={"additional_days": []})
        daily = self.additional_days[day - 2]
        return Trip(
            title=self.title,
            city=daily.city or self.city,
            total_budget_cents=self.total_budget_cents,
            **daily.model_dump(exclude={"city"}),
        )

    def with_day(self, day: int, updated: "Trip") -> "Trip":
        additional_days = self.additional_days.copy()
        if day == 1:
            return updated.model_copy(update={"additional_days": additional_days})
        additional_days[day - 2] = updated.as_day()
        return self.model_copy(
            update={
                "additional_days": additional_days,
                "total_budget_cents": updated.total_budget_cents,
            }
        )


class Route(Schema):
    origin_id: Identifier
    destination_id: Identifier
    mode: Mode
    minutes: int = Field(ge=0)
    source: str
    distance_m: int | None = Field(default=None, ge=0)
    steps: list[str] = Field(default_factory=list)
    paths: list[list[Coordinate]] = Field(default_factory=list)
    candidate_count: int = Field(default=1, ge=1)
    rail_services: list[str] = Field(default_factory=list)


class Leg(Schema):
    route: Route
    departure: Clock
    arrival: Clock


class ScheduledBreak(Schema):
    start: Clock
    end: Clock


class ScheduledActivity(Schema):
    activity_id: Identifier
    arrival: Clock
    start: Clock
    end: Clock
    duration_minutes: Duration
    breaks_before: list[ScheduledBreak] = Field(default_factory=list)


class Issue(Schema):
    code: str
    message: str
    activity_id: str | None = None
    origin_id: str | None = None
    destination_id: str | None = None
    late_minutes: int | None = None
    suggestion: str | None = None
    day: int | None = None


class ToolCall(Schema):
    name: str
    arguments: dict
    result: dict | list
    ok: bool = True


class DaySchedule(Schema):
    items: list[ScheduledActivity]
    legs: list[Leg]


class Schedule(DaySchedule):
    additional_days: list[DaySchedule] = Field(default_factory=list)

    def for_day(self, day: int) -> "Schedule":
        if day == 1:
            return self.model_copy(update={"additional_days": []})
        return Schedule(**self.additional_days[day - 2].model_dump())

    def with_day(self, day: int, updated: "Schedule") -> "Schedule":
        additional_days = self.additional_days.copy()
        if day == 1:
            return updated.model_copy(update={"additional_days": additional_days})
        additional_days[day - 2] = DaySchedule(items=updated.items, legs=updated.legs)
        return self.model_copy(update={"additional_days": additional_days})


class Difference(Schema):
    day: int | None = Field(default=None, ge=1)
    activity_id: str | None = None
    label: str
    before: str | None = None
    after: str | None = None
    reason: str

    def for_day(self, day: int) -> "Difference":
        return self.model_copy(update={"day": day, "label": f"第 {day} 天 · {self.label}"})


class PlanningResult(Schema):
    trip: Trip
    schedule: Schedule | None = None
    day_previews: dict[int, DaySchedule] = Field(default_factory=dict)
    conflicts: list[Issue] = Field(default_factory=list)
    warnings: list[Issue] = Field(default_factory=list)
    differences: list[Difference] = Field(default_factory=list)


class DepartLater(Schema):
    type: Literal["depart_later"]
    minutes: Duration


class SetDeparture(Schema):
    type: Literal["set_departure"]
    departure: Clock


class SetEndBy(Schema):
    type: Literal["set_end_by"]
    end_by: Clock


class OptimizeTiming(Schema):
    type: Literal["optimize_timing"]
    shorten_stays: bool = False


class SetConstraints(DayConstraints):
    type: Literal["set_constraints"]
    total_budget_cents: Cents | None = None


class EndpointSelection(Schema):
    place_id: Identifier
    city: Name | None = None


class SetOrigin(EndpointSelection):
    type: Literal["set_origin"]


class SetDestination(EndpointSelection):
    type: Literal["set_destination"]


class SetMode(Schema):
    type: Literal["set_mode"]
    mode: Mode | Literal["auto"]


class ActivityChange(Schema):
    activity_id: Identifier


class SetTravelMode(ActivityChange):
    type: Literal["set_travel_mode"]
    mode: Mode


class SetArrivalDeadline(ActivityChange):
    type: Literal["set_arrival_deadline"]
    latest_arrival: Clock


class SetActivityCost(ActivityChange):
    type: Literal["set_activity_cost"]
    estimated_cost_cents: Cents | None


class Remove(ActivityChange):
    type: Literal["remove"]


class Delay(ActivityChange):
    type: Literal["delay"]
    minutes: Duration


class Replace(ActivityChange):
    type: Literal["replace"]
    place_id: Identifier
    title: Name
    city: Name | None = None


class Keep(ActivityChange):
    type: Literal["keep"]


class AllowSkip(ActivityChange):
    type: Literal["allow_skip"]


class AllowShorten(ActivityChange):
    type: Literal["allow_shorten"]
    minimum_minutes: Duration


class Add(Schema):
    type: Literal["add"]
    activity: ActivityInput
    before_activity_id: Identifier | None = None


class ReserveMeal(Schema):
    type: Literal["reserve_meal"]
    meal: Meal
    earliest_start: Clock | None = None
    latest_finish: Clock | None = None
    duration_minutes: Duration | None = None
    activity_id: Identifier | None = Field(default=None, description="已有用餐活动的 ID")
    before_activity_id: Identifier | None = Field(
        default=None, description="新增用餐时插到此活动前"
    )


class Reorder(Schema):
    type: Literal["reorder"] = "reorder"
    activity_ids: list[Identifier] = Field(min_length=1, max_length=8)


Operation = Annotated[
    DepartLater
    | SetDeparture
    | SetEndBy
    | OptimizeTiming
    | SetConstraints
    | SetOrigin
    | SetDestination
    | SetMode
    | SetTravelMode
    | SetArrivalDeadline
    | SetActivityCost
    | Remove
    | Delay
    | Replace
    | Keep
    | AllowSkip
    | AllowShorten
    | Add
    | ReserveMeal
    | Reorder,
    Field(discriminator="type"),
]


class Changes(Schema):
    operations: list[Operation] = Field(min_length=1, max_length=16)
    day: int = Field(default=1, ge=1)
    base_version: int | None = Field(default=None, ge=0)


class Snapshot(Schema):
    confirmed_at: str | None = None
    schema_version: Literal[1] = 1
    trip: Trip
    schedule: Schedule

    def for_day(self, day: int) -> "Snapshot":
        return Snapshot(trip=self.trip.for_day(day), schedule=self.schedule.for_day(day))


class TripError(Exception):
    def __init__(self, code: str, message: str, status: int = 422):
        super().__init__(message)
        self.code = code
        self.status = status
        self.trace: list[ToolCall] = []


# Forecasts and attraction results


AMAP_SOURCE = "高德地图"

AttractionCategory = Literal["all", "indoor", "parks"]


class AttractionSuggestions(Schema):
    city: Name
    category: AttractionCategory
    places: list[Place]


class Forecast(Schema):
    date: date
    area: str
    day_weather: str | None = None
    night_weather: str | None = None
    day_temperature: int | None = None
    night_temperature: int | None = None
    reported_at: str | None = None
    source: str

    @property
    def conditions(self) -> str:
        return " ".join(value for value in (self.day_weather, self.night_weather) if value)

    def favors_indoor(self) -> bool:
        return any(
            word in self.conditions
            for word in ("雨", "雪", "冰雹", "冰冻", "大风", "强风", "台风", "烈风", "雾", "沙尘")
        )

    def reminders(self) -> list[str]:
        conditions = self.conditions
        reminders = []
        if any(word in conditions for word in ("雷", "冰雹")):
            reminders.append("有雷雨或冰雹预报，可优先安排室内活动。")
        elif any(word in conditions for word in ("雪", "冻雨", "冰冻")):
            reminders.append("有降雪或结冰风险，步行和骑行请留意路面，预留出行时间。")
        elif "雨" in conditions:
            reminders.append("有降雨预报，记得带雨具，也可以准备室内景点备选。")
        if any(word in conditions for word in ("大风", "强风", "台风", "烈风")):
            reminders.append("有大风预报，留意户外景点的开放安排。")
        if any(word in conditions for word in ("雾", "沙尘")):
            reminders.append("能见度可能较低，记得预留交通时间。")
        return reminders


# API requests and responses


class Draft(Schema):
    id: str
    trip_id: str
    base_version: int
    status: str
    result: PlanningResult
    trace: list[ToolCall]
    confirmed_version: int | None
    created_at: str | None = None


class TripSummary(Schema):
    id: str
    title: str
    current_version: int


class TripState(Schema):
    id: str
    version: int
    snapshot: Snapshot | None


class HealthStatus(Schema):
    status: Literal["ok"]
    map_provider: str
    demo: bool
    agent_enabled: bool
    agent_mode: Literal["demo", "model", "disabled"]
    interactive_map: bool
    day_approval_enabled: bool = False
    workspace_enabled: bool = False


class Adjustment(Schema):
    request: Annotated[str, StringConstraints(min_length=1, max_length=1200)]
    clarification_id: str | None = None
    day: int = Field(default=1, ge=1)


class Creation(Adjustment):
    city: Name | None = None
    prepare_form: bool = False
    previous_form: TripForm | None = None
    conversation_first: bool = False
    plan_requested: bool = False
    travel_mode: Mode | None = None
    origin: EndpointSelection | None = None
    destination: EndpointSelection | None = None


def conversation_travel_mode(messages: list[dict]) -> Mode | None:
    for message in reversed(messages):
        if message["role"] != "user":
            continue
        _, marker, label = message["content"].rpartition(f"\n{TRAVEL_MODE_SELECTION}")
        if marker:
            return next(
                (mode for mode, name in MODE_LABELS.items() if label.rstrip("。") == name), None
            )
    return None


class PositionUpdate(Schema):
    base_version: int = Field(ge=1)
    place_id: Identifier
    departure: Clock
    next_activity_id: Identifier
    day: int = Field(default=1, ge=1)
    city: Name | None = None


class RouteModeUpdate(Schema):
    base_version: int = Field(ge=0)
    draft_id: Identifier | None = None
    activity_id: Identifier
    mode: Mode
    day: int = Field(default=1, ge=1)


class DraftRefresh(Schema):
    replan_day: int | None = Field(default=None, ge=1)


class ContextStats(Schema):
    history_messages: int
    included_messages: int
    included_characters: int


class ChatResult(Schema):
    status: Literal["clarification", "draft", "editable_form"]
    question: str | None = None
    clarification_id: str | None = None
    draft: Draft | None = None
    trip_form: TripForm | None = None
    suggestions: AttractionSuggestions | None = None
    trace: list[ToolCall] = Field(default_factory=list)
    messages: list[dict[str, str]] | None = None
    context: ContextStats | None = None


class DayApproval(Schema):
    snapshot: Snapshot
    draft_id: Identifier
    confirmed_at: str


class DayApprovalStatus(Schema):
    day: int
    date: date
    ready: bool
    confirmed: bool
    changed_since_confirmation: bool = False


class ChecklistItem(Schema):
    kind: Literal["checklist"] = "checklist"
    id: Identifier
    title: Name
    completed: bool = False
    date: DayDate | None = Field(default=None, exclude_if=lambda value: value is None)


class StopReference(Schema):
    activity_id: Identifier
    place_id: Identifier

    def day_key(self, on: DayDate) -> str:
        return sha256(f"{on}:{self.activity_id}:{self.place_id}".encode()).hexdigest()[:24]

    def matches(self, activity: Activity | CompletedActivity) -> bool:
        return self.activity_id == activity.id and self.place_id == activity.place.id


class Expense(Schema):
    kind: Literal["expense"] = "expense"
    id: Identifier
    title: Name
    category: Literal["transport", "lodging", "food", "tickets", "other"]
    amount_cents: int = Field(gt=0, le=100_000_000, strict=True)
    paid: bool = False
    date: DayDate | None = None
    stop: StopReference | None = None

    @model_validator(mode="after")
    def check_stop_date(self):
        if self.stop is not None and self.date is None:
            raise ValueError("关联站点的支出需要填写日期")
        return self


class Reservation(Schema):
    kind: Literal["reservation"] = "reservation"
    id: Identifier
    title: Name
    category: Literal["transport", "lodging", "tickets", "food", "other"]
    date: date
    time: Clock | None = None
    confirmed: bool = False
    url: HttpUrl | None = None
    stop: StopReference | None = None


class SavedPlace(Schema):
    kind: Literal["place"] = "place"
    id: Identifier
    place: Place
    visited: bool = False


class TravelNote(Schema):
    kind: Literal["note"] = "note"
    id: Identifier
    title: Name
    date: date
    text: Annotated[str, StringConstraints(min_length=1, max_length=4000)]


WorkspaceEntry = Annotated[
    ChecklistItem | Expense | Reservation | SavedPlace | TravelNote,
    Field(discriminator="kind"),
]


DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def record_label(entry: WorkspaceEntry) -> str:
    if entry.kind == "checklist":
        if entry.id.startswith("auto-pack-"):
            return "携带"
        if entry.id.startswith("auto-check-"):
            return "预约"
        return "提醒"
    return {"reservation": "预约", "expense": "费用", "place": "收藏", "note": "笔记"}[entry.kind]


class TripWorkspace(Schema):
    revision: int = Field(default=0, ge=0)
    budget_cents: Cents | None = None
    entries: list[WorkspaceEntry] = Field(default_factory=list)

    def admission_checked(self, on: date, stop: StopReference) -> bool:
        key = f"auto-check-{stop.day_key(on)}"
        return any(
            item.kind == "checklist" and item.id == key and item.date == on and item.completed
            for item in self.entries
        )

    def bookings_for(self, on: date, activity_id: str, place_id: str) -> list[Reservation]:
        return [
            entry
            for entry in self.entries
            if entry.kind == "reservation"
            and entry.confirmed
            and entry.date == on
            and entry.stop
            and entry.stop.activity_id == activity_id
            and entry.stop.place_id == place_id
        ]

    @model_validator(mode="after")
    def unique_entries(self):
        if len({entry.id for entry in self.entries}) != len(self.entries):
            raise ValueError("工作台条目的 ID 必须唯一")
        places = [entry.place.id for entry in self.entries if entry.kind == "place"]
        if len(set(places)) != len(places):
            raise ValueError("同一个地点只需收藏一次")
        return self


class PackingRequest(Schema):
    day: int = Field(ge=1)
    version: int = Field(ge=0)
    draft_id: Identifier | None = None
    weather: Forecast | None = None


class PackingItem(Schema):
    title: str = Field(min_length=1, max_length=24)
    reason: str = Field(min_length=1, max_length=80)

    def overlaps(self, other: str) -> bool:
        if self.title in other or other in self.title:
            return True
        return any(
            word in self.title and word in other for word in ("伞", "雨衣", "充电宝", "外套")
        )


class PackingList(Schema):
    items: list[PackingItem] = Field(max_length=6)


class PackingReview(PackingList):
    source: Literal["agent", "rules", "fallback"]


class PreparationSuggestion(Schema):
    id: Identifier
    title: Name
    source: Name
    reason: str
    day: int | None = None
    action: Literal["schedule", "reservations", "budget"] | None = None


class WorkspaceBudget(Schema):
    cap_cents: Cents | None
    paid_cents: int
    unpaid_cents: int
    unrecorded_cents: int
    projected_cents: int
    unknown_stops: int


class PreparationReview(Schema):
    suggestions: list[PreparationSuggestion]
    trace: list[ToolCall]
    budget: WorkspaceBudget | None = None


class WorkspaceImportRequest(Schema):
    text: Annotated[str, StringConstraints(min_length=1, max_length=3000)]


class WorkspaceImport(Schema):
    entries: list[WorkspaceEntry] = Field(default_factory=list, max_length=20)
    missing: list[Name] = Field(default_factory=list, max_length=10)


class WorkspaceChanges(Changes):
    draft_id: Identifier | None = None


class RouteOrder(Schema):
    activity_ids: list[Identifier]
    original_meters: int
    suggested_meters: int


@runtime_checkable
class DayApprovalStore(Protocol):
    def day_approvals(self, trip_id: str) -> list[DayApproval]: ...

    def approve_day(self, trip_id: str, draft_id: str, snapshot: Snapshot) -> DayApproval: ...


@runtime_checkable
class WorkspaceStore(Protocol):
    def workspace(self, trip_id: str) -> TripWorkspace: ...

    def save_workspace(self, trip_id: str, workspace: TripWorkspace) -> TripWorkspace: ...


class TripStore(Protocol):
    def initialize(self) -> None: ...

    def close(self) -> None: ...

    def list_trips(self) -> list[TripSummary]: ...

    def delete_trip(self, trip_id: str) -> None: ...

    def current(self, trip_id: str) -> tuple[int, Snapshot | None]: ...

    def versions(self, trip_id: str) -> list[int]: ...

    def version(self, trip_id: str, number: int) -> Snapshot: ...

    def save_draft(
        self, trip_id: str | None, base: int, result: PlanningResult, trace: list[ToolCall]
    ) -> Draft: ...

    def drafts(self, trip_id: str) -> list[Draft]: ...

    def draft(self, trip_id: str, draft_id: str) -> Draft: ...

    def confirm(self, trip_id: str, draft_id: str) -> Draft: ...

    def discard(self, trip_id: str, draft_id: str) -> None: ...

    def save_clarification(
        self, trip_id: str, base: int, messages: list[dict], trace: list[ToolCall]
    ) -> str: ...

    def clarification(
        self, trip_id: str, base: int, identifier: str
    ) -> tuple[list[dict], list[ToolCall]]: ...

    def save_creation_clarification(
        self,
        city: str,
        messages: list[dict],
        trace: list[ToolCall],
        *,
        previous_id: str | None = None,
    ) -> str: ...

    def creation_clarification(
        self, city: str, identifier: str
    ) -> tuple[list[dict], list[ToolCall]]: ...

    def clear_planning_conversations(self) -> None: ...
