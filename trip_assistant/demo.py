import json
from datetime import date, timedelta

from .domain import (
    RAIL_MODES,
    TRAVEL_MODE_SELECTION,
    AttractionCategory,
    Forecast,
    Mode,
    Place,
    Route,
    RoutePreference,
    TripError,
    TripInput,
)
from .maps import same_city

CITY = "示例市"
NEIGHBOR_CITY = "邻城市"
DEMO_COORDINATES = {
    "station": (116.400, 39.900),
    "park": (116.409, 39.900),
    "museum": (116.430, 39.900),
}
DEMO_ATTRACTION_TYPES = {"museum": "140100", "park": "110101"}
PLACES = [
    Place(
        id=identifier,
        name=name,
        city=CITY,
        source="固定演示数据",
        longitude=DEMO_COORDINATES.get(identifier, (None, None))[0],
        latitude=DEMO_COORDINATES.get(identifier, (None, None))[1],
        type_code=DEMO_ATTRACTION_TYPES.get(identifier),
    )
    for identifier, name in {
        "station": "中心站",
        "museum": "城市博物馆",
        "cafe": "街角咖啡馆",
        "theatre": "中心剧场",
        "park": "河边公园",
        "remote": "远郊场馆",
    }.items()
]
PLACES.append(
    Place(
        id="neighbor-gallery",
        name="邻城美术馆",
        city=NEIGHBOR_CITY,
        source="固定演示数据",
        type_code="140100",
    )
)
POSITIONS = {
    "station": 0,
    "museum": 20,
    "cafe": 30,
    "theatre": 55,
    "park": 45,
    "neighbor-gallery": 240,
}
DEMO_CITY_ATTRACTIONS = {
    "上海": (
        ("shanghai-museum-east", "上海博物馆东馆", "140100"),
        ("shanghai-pearl", "东方明珠广播电视塔", "110202"),
    ),
    "杭州": (
        ("hangzhou-west-lake", "西湖风景名胜区", "110201"),
        ("hangzhou-lingyin", "灵隐飞来峰景区", "110202"),
    ),
    "西安": (("xian-warriors", "秦始皇兵马俑博物馆", "110202"),),
    "成都": (("chengdu-panda", "成都大熊猫繁育研究基地", "110102"),),
    "苏州": (("suzhou-garden", "拙政园", "110202"),),
    "南京": (("nanjing-mausoleum", "中山陵景区", "110202"),),
    "广州": (("guangzhou-mountain", "白云山景区", "110202"),),
}


class DemoMap:
    name = "固定演示数据"

    def matches_city(self, place: Place, city: str) -> bool:
        return same_city(place.city, city)

    def search(self, query: str, city: str) -> list[Place]:
        return [
            place
            for place in PLACES
            if (not city or same_city(city, place.city)) and query in place.name
        ]

    def place(self, place_id: str) -> Place:
        for place in PLACES:
            if place.id == place_id:
                return place
        raise TripError("place_not_found", f"演示数据中找不到地点 {place_id}", 404)

    def recommendations(self, city: str, category: AttractionCategory) -> list[Place]:
        if same_city(city, CITY):
            ids = {"all": {"museum", "park"}, "indoor": {"museum"}, "parks": {"park"}}
            return [place for place in PLACES if place.id in ids[category]]
        types = {"all": ("11", "14"), "indoor": ("14",), "parks": ("11",)}
        if same_city(city, NEIGHBOR_CITY):
            return [
                place
                for place in PLACES
                if same_city(city, place.city)
                and (place.type_code or "").startswith(types[category])
            ]
        return [
            Place(id=identifier, name=name, city=city, source=self.name, type_code=type_code)
            for identifier, name, type_code in DEMO_CITY_ATTRACTIONS.get(
                city.removesuffix("市"), ()
            )
            if type_code.startswith(types[category])
        ]

    def forecast(
        self, city: str, day: date, origin_id: str, adcode: str | None = None
    ) -> Forecast | None:
        origin = self.place(origin_id)
        if not same_city(origin.city, city):
            return None
        return Forecast(
            date=day,
            area=origin.city,
            day_weather="小雨",
            night_weather="雨夹雪",
            day_temperature=6,
            night_temperature=0,
            source="模拟天气",
        )

    def route(
        self,
        origin: Place,
        destination: Place,
        mode: Mode,
        preference: RoutePreference | None = None,
        *,
        day: date | None = None,
    ) -> Route:
        if origin.id not in POSITIONS or destination.id not in POSITIONS:
            raise TripError("route_missing", "演示地图未提供这段路线")
        walking = abs(POSITIONS[origin.id] - POSITIONS[destination.id])
        estimate = {
            "walking": walking,
            "cycling": (walking + 2) // 3,
            "driving": (walking + 1) // 2,
            "transit": (walking + 1) // 2 + 5,
            "rail": 145,
            "high_speed_rail": 95,
        }[mode]
        return Route(
            origin_id=origin.id,
            destination_id=destination.id,
            mode=mode,
            minutes=estimate,
            distance_m=walking * 80,
            steps=[f"从{origin.name}前往{destination.name}（演示路段）"],
            source=self.name,
            rail_services=["G101"] if mode in RAIL_MODES else [],
        )


def sample_trip(day: date | None = None) -> TripInput:
    """Reproduce the museum example with the offline planner.

    >>> from .maps import MapSession
    >>> from .scheduling import hydrate, plan
    >>> maps = MapSession(DemoMap(), CITY)
    >>> trip = hydrate(sample_trip(), maps)
    >>> plan(trip, maps).schedule.items[-1].arrival.isoformat(timespec="minutes")
    '14:45'
    >>> trip.departure = trip.departure.replace(hour=13)
    >>> plan(trip, maps).conflicts[0].code
    'late_arrival'
    """
    return TripInput.model_validate(
        {
            "title": "博物馆和下午演出",
            "date": day or date(2026, 12, 12),
            "city": CITY,
            "origin_id": "station",
            "departure": "12:00",
            "end_by": "18:00",
            "activities": [
                {
                    "id": "museum_visit",
                    "place_id": "museum",
                    "title": "参观博物馆",
                    "duration_minutes": 90,
                    "opening_hours": [{"opens": "10:00", "closes": "16:00"}],
                    "hours_source": "固定演示数据",
                },
                {
                    "id": "coffee",
                    "place_id": "cafe",
                    "title": "喝咖啡",
                    "duration_minutes": 20,
                    "minimum_minutes": 20,
                    "optional": True,
                },
                {
                    "id": "show",
                    "place_id": "theatre",
                    "title": "下午演出",
                    "duration_minutes": 60,
                    "fixed_start": "15:30",
                    "latest_arrival": "15:10",
                },
            ],
        }
    )


CREATE_EXAMPLE = "按演示行程创建：12月12日中午从中心站出发，去博物馆、咖啡馆和剧场。"
MULTIDAY_EXAMPLE = "按演示行程创建：从12月12日开始，安排一个示例市三日游。"
CROSS_CITY_EXAMPLE = "按演示行程创建：示例市玩两天，再坐高铁去邻城市玩一天。"
MULTIDAY_REVISION_EXAMPLE = "第二天改成上午10点出发。"
RECOMMEND_EXAMPLE = "想去西安玩一天，帮我推荐景点。"
REVISION_EXAMPLE = "改成上午11点半出发，其他安排保留。"
ADJUST_EXAMPLE = "晚出门半小时，博物馆可以缩短，演出保留。"
SECOND_EXAMPLE = "取消咖啡，保留演出。"
WORKSPACE_IMPORT_EXAMPLE = "已预约2026年12月13日参观城市博物馆，门票已支付88元。"


class DemoChat:
    """A scripted preview of the actual tool loop, using only the documented example turns."""

    def complete(
        self, messages: list[dict], tools: list[dict] | None = None, json_output: bool = False
    ) -> dict:
        if not tools or json_output:
            raise ValueError("演示助手只支持固定工具调用场景")
        available = {tool["function"]["name"] for tool in tools}
        if "research_trip" in available:
            query = json.loads(messages[-1]["content"])["request"]
            return self._calls(("research_trip", {"query": query[:120], "focus": "admission"}))
        if "propose_workspace_records" in available:
            if messages[-1]["content"].strip() == WORKSPACE_IMPORT_EXAMPLE:
                return self._calls(
                    (
                        "propose_workspace_records",
                        {
                            "entries": [
                                {
                                    "kind": "reservation",
                                    "id": "demo-reservation",
                                    "title": "城市博物馆",
                                    "category": "tickets",
                                    "date": "2026-12-13",
                                    "confirmed": True,
                                },
                                {
                                    "kind": "expense",
                                    "id": "demo-expense",
                                    "title": "城市博物馆门票",
                                    "category": "tickets",
                                    "amount_cents": 8800,
                                    "paid": True,
                                },
                            ]
                        },
                    )
                )
            return self._calls(
                ("propose_workspace_records", {"missing": ["可以试试页面中的固定演示文字"]})
            )
        latest = [
            entry["content"].partition(f"\n{TRAVEL_MODE_SELECTION}")[0].removesuffix("\n安排行程")
            for entry in messages
            if entry["role"] == "user"
        ]
        if latest[-1] == RECOMMEND_EXAMPLE:
            if messages[-1]["role"] == "tool":
                if "propose_trip" in available:
                    return self._calls(("ask_user", {"question": "你想从西安的哪个地点出发？"}))
                return {
                    "role": "assistant",
                    "content": "可以先看看兵马俑。",
                }
            return self._calls(("recommend_attractions", {"city": "西安"}))
        if not {"propose_trip", "propose_changes"} & available:
            return {
                "role": "assistant",
                "content": "可以先聊景点和交通，想好后告诉我帮你安排行程。",
            }
        if "propose_trip" in available:
            if latest[-1] in {MULTIDAY_EXAMPLE, CROSS_CITY_EXAMPLE}:
                cross_city = latest[-1] == CROSS_CITY_EXAMPLE
                if cross_city and messages[-1]["role"] != "tool":
                    return self._calls(
                        ("search_places", {"query": "美术馆", "city": NEIGHBOR_CITY})
                    )
                trip = sample_trip()
                itinerary = trip.model_dump(mode="json")
                itinerary["additional_days"] = [
                    {
                        "date": (trip.date + timedelta(days=day)).isoformat(),
                        "origin_id": "station",
                        "departure": "09:00",
                        "activities": [
                            {"id": place, "place_id": place, "title": title, "duration_minutes": 60}
                        ],
                    }
                    for day, place, title in ((1, "park", "河边公园"), (2, "cafe", "咖啡馆休息"))
                ]
                if cross_city:
                    last_day = itinerary["additional_days"][-1]
                    last_day.update(city=NEIGHBOR_CITY, origin_city=CITY)
                    last_day["activities"] = [
                        {
                            "id": "gallery",
                            "place_id": "neighbor-gallery",
                            "title": "参观邻城美术馆",
                            "travel_mode": "high_speed_rail",
                            "duration_minutes": 60,
                        }
                    ]
                return self._calls(("propose_trip", itinerary))
            if latest[-1] != CREATE_EXAMPLE:
                return self._calls(
                    (
                        "ask_user",
                        {
                            "question": f"本地演示可以输入「{CREATE_EXAMPLE}」或「{RECOMMEND_EXAMPLE}」"
                        },
                    )
                )
            if messages[-1]["role"] != "tool":
                return self._calls(
                    *[
                        ("search_places", {"query": place, "city": CITY})
                        for place in ("中心站", "博物馆", "咖啡馆", "剧场")
                    ]
                )
            return self._calls(("propose_trip", sample_trip().model_dump(mode="json")))
        if latest[-1] in {REVISION_EXAMPLE, MULTIDAY_REVISION_EXAMPLE}:
            departure = "11:30" if latest[-1] == REVISION_EXAMPLE else "10:00"
            return self._calls(
                (
                    "propose_changes",
                    {"operations": [{"type": "set_departure", "departure": departure}]},
                )
            )
        if latest[-1] == ADJUST_EXAMPLE:
            return self._calls(
                ("ask_user", {"question": "博物馆至少要停留多少分钟？例如回复“60分钟”。"})
            )
        if ADJUST_EXAMPLE in latest[:-1]:
            minimum = latest[-1].removesuffix("分钟").strip()
            if (
                minimum.isascii()
                and minimum.isdecimal()
                and len(minimum) <= 2
                and 1 <= int(minimum) <= 90
            ):
                return self._calls(
                    (
                        "propose_changes",
                        {
                            "operations": [
                                {"type": "depart_later", "minutes": 30},
                                {
                                    "type": "allow_shorten",
                                    "activity_id": "museum_visit",
                                    "minimum_minutes": int(minimum),
                                },
                                {"type": "keep", "activity_id": "show"},
                            ]
                        },
                    )
                )
            return self._calls(
                ("ask_user", {"question": "请输入 1 到 90 之间的停留分钟数，例如“60分钟”。"})
            )
        if latest[-1] == SECOND_EXAMPLE and messages[-1]["role"] == "user":
            return self._calls(
                (
                    "propose_changes",
                    {
                        "operations": [
                            {"type": "remove", "activity_id": "coffee"},
                            {"type": "keep", "activity_id": "show"},
                        ]
                    },
                )
            )
        return self._calls(
            ("ask_user", {"question": f"本地演示支持：{ADJUST_EXAMPLE}或{SECOND_EXAMPLE}"})
        )

    @staticmethod
    def _calls(*requests: tuple[str, dict]) -> dict:
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"example_{index}",
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    },
                }
                for index, (name, arguments) in enumerate(requests)
            ],
        }
