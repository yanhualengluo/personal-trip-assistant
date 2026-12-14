"""Map and weather providers, request-scoped lookups, and Amap integration."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from math import ceil
from threading import Lock
from time import monotonic, sleep
from typing import Annotated, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field, ValidationError

from .domain import (
    AMAP_SOURCE,
    RAIL_MODES,
    AttractionCategory,
    AttractionSuggestions,
    Coordinate,
    DaySchedule,
    Forecast,
    Mode,
    Name,
    Place,
    Route,
    RoutePreference,
    Schema,
    Snapshot,
    ToolCall,
    Trip,
    TripError,
)

# Provider contracts and request-scoped lookups


def same_city(left: str, right: str) -> bool:
    return left.removesuffix("市") == right.removesuffix("市")


def leg_mode(
    origin_city: str, destination_city: str, default: Mode, preferred: Mode | None
) -> Mode:
    if preferred is not None:
        return preferred
    if same_city(origin_city, destination_city):
        return "walking" if default in RAIL_MODES else default
    return "transit" if default in {"walking", "cycling"} else default


def transit_date(origin: Place, destination: Place, mode: Mode, day: date | None) -> date | None:
    if mode in RAIL_MODES or (mode == "transit" and not same_city(origin.city, destination.city)):
        return day
    return None


class PlaceRoutes(Protocol):
    name: str

    def search(self, query: str, city: str) -> list[Place]: ...

    def place(self, place_id: str) -> Place: ...

    def matches_city(self, place: Place, city: str) -> bool: ...

    def route(
        self,
        origin: Place,
        destination: Place,
        mode: Mode,
        preference: RoutePreference | None = None,
        *,
        day: date | None = None,
    ) -> Route: ...


class AttractionProvider(Protocol):
    def recommendations(self, city: str, category: AttractionCategory) -> list[Place]: ...


class WeatherProvider(Protocol):
    def forecast(
        self, city: str, day: date, origin_id: str, adcode: str | None = None
    ) -> Forecast | None: ...


class MapProvider(PlaceRoutes, AttractionProvider, WeatherProvider, Protocol):
    pass


@runtime_checkable
class PlaceBusinessProvider(Protocol):
    def place_with_business(self, place_id: str) -> Place: ...


@runtime_checkable
class DiningProvider(Protocol):
    def nearby_restaurants(self, anchor: Place) -> list[Place]: ...


@runtime_checkable
class StaticMapProvider(Protocol):
    def static_map(self, params: dict[str, str]) -> tuple[bytes, str]: ...


class TravelData:
    def __init__(
        self,
        provider: MapProvider,
        *,
        attractions: AttractionProvider | None = None,
        weather: WeatherProvider | None = None,
    ):
        self.provider = provider
        self.attractions = attractions if attractions is not None else provider
        self.weather = weather if weather is not None else provider

    def session(self, city: str, places: Iterable[Place] = ()) -> "MapSession":
        return MapSession(self.provider, city, places, attractions=self.attractions)

    def for_trip(self, trip: Trip) -> "MapSession":
        places = [
            place
            for day in (trip, *trip.additional_days)
            for place in (day.origin, *(activity.place for activity in day.activities))
        ]
        return self.session(trip.city, places)


class MapSession:
    """Caches provider facts and records calls within one planning or chat request."""

    def __init__(
        self,
        provider: MapProvider,
        city: str,
        places: Iterable[Place] = (),
        *,
        attractions: AttractionProvider | None = None,
    ):
        self.provider = provider
        self.attractions = attractions if attractions is not None else provider
        self.city = city
        self.places = {place.id: place for place in places}
        self.searched_cities: dict[str, str] = {}
        self.routes: dict[
            tuple[str, str, Mode, RoutePreference | None, date | None], Route | TripError
        ] = {}
        self.restaurant_results: dict[str, list[Place]] = {}
        self.trace: list[ToolCall] = []

    def seed_routes(self, snapshot: Snapshot) -> None:
        for day in range(1, snapshot.trip.day_count + 1):
            daily = snapshot.for_day(day)
            self.seed_day_routes(daily.trip, daily.schedule)

    def seed_day_routes(self, trip: Trip, schedule: DaySchedule) -> None:
        for leg in schedule.legs:
            route = leg.route
            origin = self.places.get(route.origin_id)
            destination = self.places.get(route.destination_id)
            if origin is not None and destination is not None:
                key = self.route_key(
                    origin, destination, route.mode, trip.route_preference, trip.date
                )
                self.routes.setdefault(key, route)

    def seed_route_trace(self, trace: list[ToolCall]) -> list[ToolCall]:
        verified = []
        for call in trace:
            if call.name != "lookup_route" or not call.ok:
                continue
            try:
                route = Route.model_validate(call.result)
                raw_date = call.arguments.get("date")
                day = date.fromisoformat(raw_date) if raw_date else None
            except (ValidationError, ValueError, TypeError):
                continue
            preference = call.arguments.get("preference")
            if preference is not None and preference not in ("shortest", "fastest"):
                continue
            key = (route.origin_id, route.destination_id, route.mode, preference, day)
            if key not in self.routes:
                self.routes[key] = route
                verified.append(call)
        return verified

    def select_city(self, city: str | None = None) -> str:
        selected = city or self.city
        if not selected:
            raise TripError("city_required", "请先确定行程城市")
        self.city = self.city or selected
        return selected

    def search(self, query: str, *, city: str | None = None) -> list[Place]:
        city = self.select_city(city)
        arguments = {"query": query, "city": city}
        try:
            result = self.provider.search(query, city)
        except TripError as error:
            self.failure("search_places", arguments, error)
            raise
        return self.record_search(arguments, result)

    def record_search(self, arguments, result):
        self.searched_cities.update({place.id: place.city for place in result})
        self.trace.append(
            ToolCall(
                name="search_places",
                arguments=arguments,
                result=[place.model_dump(mode="json") for place in result],
            )
        )
        return result

    def recent_suggestions(
        self, category: AttractionCategory | None = None, *, city: str | None = None
    ) -> AttractionSuggestions | None:
        for call in reversed(self.trace):
            if call.name != "recommend_attractions" or not call.ok:
                continue
            result = AttractionSuggestions.model_validate(call.result)
            if (city is None or same_city(result.city, city)) and (
                category is None or result.category == category
            ):
                return result
        return None

    def recommendations(
        self, category: AttractionCategory, *, limit: int = 8, city: str | None = None
    ) -> AttractionSuggestions:
        city = self.select_city(city)
        if result := self.recent_suggestions(category, city=city):
            self.places.update({place.id: place for place in result.places})
            return result
        places = self.attractions.recommendations(city, category)[:limit]
        self.places.update({place.id: place for place in places})
        result = AttractionSuggestions(city=city, category=category, places=places)
        self.trace.append(
            ToolCall(
                name="recommend_attractions",
                arguments={"city": city, "category": category},
                result=result.model_dump(mode="json"),
            )
        )
        return result

    def failure(self, name: str, arguments: dict, error: TripError) -> None:
        self.trace.append(
            ToolCall(
                name=name,
                arguments=arguments,
                ok=False,
                result={"code": error.code, "message": str(error)},
            )
        )
        error.trace = self.trace.copy()

    def nearby_restaurants(self, anchor: Place) -> list[Place]:
        if not isinstance(self.provider, DiningProvider):
            return []
        if anchor.id not in self.restaurant_results:
            arguments = {"place_id": anchor.id, "city": anchor.city}
            try:
                places = self.provider.nearby_restaurants(anchor)
            except TripError as error:
                self.failure("search_restaurants", arguments, error)
                places = []
            else:
                self.trace.append(
                    ToolCall(
                        name="search_restaurants",
                        arguments=arguments,
                        result=[place.model_dump(mode="json") for place in places],
                    )
                )
            self.places.update({place.id: place for place in places})
            self.restaurant_results[anchor.id] = places
        return self.restaurant_results[anchor.id]

    def place(self, place_id: str, *, city: str | None = None) -> Place:
        known = self.places.get(place_id)
        selected = self.select_city(
            city or (known.city if known else self.searched_cities.get(place_id))
        )
        if known is None and (suggestions := self.recent_suggestions(city=selected)):
            self.places.update({place.id: place for place in suggestions.places})
            known = self.places.get(place_id)
        arguments = {"place_id": place_id, "city": selected}
        try:
            place = known if known is not None else self.provider.place(place_id)
            if not self.provider.matches_city(place, selected):
                raise TripError(
                    "outside_city", f"{place.name} 位于 {place.city}，与指定城市 {selected} 不一致"
                )
        except TripError as error:
            self.failure("get_place_details", arguments, error)
            raise
        self.places[place_id] = place
        if known is None:
            self.trace.append(
                ToolCall(
                    name="get_place_details",
                    arguments=arguments,
                    result=place.model_dump(mode="json"),
                )
            )
        return place

    def route(
        self,
        origin: Place,
        destination: Place,
        mode: Mode,
        preference: RoutePreference | None = None,
        *,
        day: date | None = None,
    ) -> Route:
        key = self.route_key(origin, destination, mode, preference, day)
        day = key[-1]
        if key not in self.routes:
            arguments = {"origin_id": origin.id, "destination_id": destination.id, "mode": mode}
            context = {**arguments, "preference": preference}
            if day is not None:
                context["date"] = day.isoformat()
            try:
                if origin.id == destination.id:
                    route = Route(**arguments, minutes=0, distance_m=0, source="同一地点")
                elif day is not None:
                    route = self.provider.route(origin, destination, mode, preference, day=day)
                elif preference:
                    route = self.provider.route(origin, destination, mode, preference)
                else:
                    route = self.provider.route(origin, destination, mode)
            except TripError as error:
                self.routes[key] = error
                self.failure("lookup_route", context, error)
                raise
            self.routes[key] = route
            self.trace.append(
                ToolCall(
                    name="lookup_route",
                    arguments=context,
                    result=route.model_dump(mode="json"),
                )
            )
        result = self.routes[key]
        if isinstance(result, TripError):
            raise result
        return result

    def itinerary_route(
        self,
        origin: Place,
        destination: Place,
        mode: Mode,
        preference: RoutePreference | None,
        *,
        day: date,
        compare: bool = False,
        cached: bool = False,
        walk_limit: int | None = None,
    ) -> Route | None:
        query = self.cached_route if cached else self.route
        if (
            not compare
            or mode != "walking"
            or (preference == "shortest" and walk_limit is None)
            or not same_city(origin.city, destination.city)
        ):
            return query(origin, destination, mode, preference, day=day)
        try:
            walking = query(origin, destination, "walking", preference, day=day)
        except TripError:
            walking = None
        threshold = 25 if walk_limit is None else min(25, walk_limit)
        if walking is not None and (
            walking.minutes <= threshold
            or preference == "shortest"
            and walk_limit is not None
            and walking.minutes <= walk_limit
        ):
            return walking
        try:
            transit = query(origin, destination, "transit", preference, day=day)
        except TripError:
            if walking is None:
                raise
            return walking
        if transit is not None and (
            walking is None
            or transit.minutes < walking.minutes
            or walk_limit is not None
            and walking.minutes > walk_limit
        ):
            return transit
        return walking

    @staticmethod
    def route_key(
        origin: Place,
        destination: Place,
        mode: Mode,
        preference: RoutePreference | None,
        day: date | None,
    ) -> tuple[str, str, Mode, RoutePreference | None, date | None]:
        return (
            origin.id,
            destination.id,
            mode,
            preference,
            transit_date(origin, destination, mode, day),
        )

    def cached_route(
        self,
        origin: Place,
        destination: Place,
        mode: Mode,
        preference: RoutePreference | None,
        *,
        day: date,
    ) -> Route | None:
        route = self.routes.get(self.route_key(origin, destination, mode, preference, day))
        return route if isinstance(route, Route) else None


# Amap adapter


AMAP_RATE_LIMIT_MESSAGE = "高德地图请求过于频繁（10021），请稍后重试"
AMAP_REQUEST_INTERVAL = 1.1


def optional_text(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


HIGH_SPEED_CODES = {"2011", "2012", "2013"}
TRAIN_NUMBER = re.compile(r"(?<![A-Z0-9])(?:[GDCKTZLYS]\d{1,5}|\d{4})(?![A-Z0-9])", re.I)


def railway_segments(option: dict) -> list[dict]:
    segments = option.get("segments")
    if not isinstance(segments, list):
        return []
    trains = []
    for segment in segments:
        railway = segment.get("railway") if isinstance(segment, dict) else None
        if isinstance(railway, dict) and any(
            railway.get(field) for field in ("id", "trip", "name", "departure_stop", "arrival_stop")
        ):
            trains.append(railway)
    return trains


def train_number(train: dict) -> str:
    label = f"{optional_text(train.get('trip')) or ''} {optional_text(train.get('name')) or ''}"
    match = TRAIN_NUMBER.search(label)
    return match[0].upper() if match else ""


def city_code(value: object) -> str | None:
    code = optional_text(value)
    return code if code and code.isascii() and code.isdecimal() else None


@dataclass(frozen=True)
class AdministrativeArea:
    name: str
    adcode: str
    level: str
    city_code: str | None = None

    @classmethod
    def from_record(cls, row: object) -> "AdministrativeArea | None":
        if not isinstance(row, dict):
            return None
        name, adcode, level = (optional_text(row.get(key)) for key in ("name", "adcode", "level"))
        if (
            not name
            or not adcode
            or len(adcode) != 6
            or not (adcode.isascii() and adcode.isdigit())
        ):
            return None
        municipality = level == "province" and name.endswith(("市", "特别行政区"))
        if level not in {"city", "district"} and not municipality:
            return None
        return cls(name, adcode, level, city_code(row.get("citycode")))

    def contains(self, place: Place) -> bool:
        if not place.adcode:
            return same_city(place.city, self.name) and self.level != "district"
        if self.level == "district":
            return place.adcode == self.adcode
        digits = 2 if self.level == "province" else 4
        return place.adcode[:digits] == self.adcode[:digits]


def nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def route_paths(option: dict) -> list[list[Coordinate]]:
    groups = option.get("steps") or []
    if not isinstance(groups, list):
        groups = []
    groups = list(groups)
    segments = option.get("segments")
    for segment in segments if isinstance(segments, list) else []:
        if not isinstance(segment, dict):
            continue
        for part, field in (("walking", "steps"), ("bus", "buslines")):
            section = segment.get(part)
            rows = section.get(field) if isinstance(section, dict) else None
            if isinstance(rows, list):
                groups.extend(rows[:1] if part == "bus" else rows)
    paths: list[list[Coordinate]] = []
    for row in groups:
        raw = row.get("polyline") if isinstance(row, dict) else None
        if not isinstance(raw, str):
            continue
        points = []
        for pair in raw.split(";"):
            try:
                longitude, latitude = map(float, pair.split(","))
            except ValueError:
                continue
            if -180 <= longitude <= 180 and -90 <= latitude <= 90:
                points.append((longitude, latitude))
        if len(points) < 2:
            continue
        if paths and paths[-1][-1] == points[0]:
            paths[-1].extend(points[1:])
        else:
            paths.append(points)
    return paths


class Amap:
    name = AMAP_SOURCE

    def __init__(self, key: str, client: httpx.Client):
        self.key = key
        self.client = client
        self.areas: dict[str, AdministrativeArea] = {}
        self._search_cities: dict[str, AdministrativeArea] | None = None
        self._search_cities_lock = Lock()
        self._request_locks: dict[str, Lock] = {}
        self._next_request: dict[str, float] = {}

    def _fetch(self, path: str, **params: str) -> dict:
        try:
            response = self.client.get(
                f"https://restapi.amap.com{path}", params={**params, "key": self.key}
            )
            response.raise_for_status()
            data = response.json()
        except httpx.TimeoutException as error:
            raise TripError("map_timeout", "高德地图查询超时，请重试", 502) from error
        except (ValueError, httpx.HTTPError) as error:
            raise TripError("map_unavailable", "高德地图暂时无法返回有效数据", 502) from error
        if not isinstance(data, dict) or data.get("status") != "1":
            code = data.get("infocode") if isinstance(data, dict) else None
            if str(code) == "10021":
                raise TripError("map_rate_limited", AMAP_RATE_LIMIT_MESSAGE, 429)
            detail = f"（{code}）" if isinstance(code, str) and code.isdecimal() else ""
            raise TripError(
                "map_rejected", f"高德地图拒绝查询{detail}，请检查密钥权限、配额或参数", 502
            )
        return data

    def _get(self, path: str, **params: str) -> dict:
        # Both driving API versions use one quota. Other endpoints are paced independently.
        service = "driving" if path.endswith("/driving") else path
        with self._request_locks.setdefault(service, Lock()):
            for attempt in range(2):
                wait = self._next_request.get(service, 0) - monotonic()
                if wait > 0:
                    sleep(wait)
                if "/direction/" in path:
                    self._next_request[service] = monotonic() + AMAP_REQUEST_INTERVAL
                try:
                    return self._fetch(path, **params)
                except TripError as error:
                    if error.code not in ("map_rate_limited", "map_timeout"):
                        raise
                    self._next_request[service] = monotonic() + AMAP_REQUEST_INTERVAL
                    if attempt:
                        raise

    def _place(self, raw: dict) -> Place:
        longitude, latitude = map(float, raw["location"].split(","))
        city = raw.get("cityname")
        adcode = optional_text(raw.get("adcode"))
        business = raw.get("business", raw.get("biz_ext"))
        business = business if isinstance(business, dict) else {}
        raw_rating = str(business.get("rating", ""))
        rating = float(raw_rating) if re.fullmatch(r"[0-5](?:\.\d+)?", raw_rating) else None
        return Place(
            id=raw["id"],
            name=raw["name"],
            city=city if isinstance(city, str) and city else raw["pname"],
            city_code=city_code(raw.get("citycode")),
            adcode=adcode
            if adcode and len(adcode) == 6 and adcode.isascii() and adcode.isdigit()
            else None,
            address=raw["address"] if isinstance(raw.get("address"), str) else "",
            longitude=longitude,
            latitude=latitude,
            source=self.name,
            type_code=optional_text(raw.get("typecode")),
            rating=rating if rating is not None and rating <= 5 else None,
            type_name=optional_text(raw.get("type")),
            hours_note=optional_text(business.get("opentime_week"))
            or (
                f"今日 {today}"
                if (today := optional_text(business.get("opentime_today")))
                else None
            )
            or optional_text(business.get("opentime")),
            phone=optional_text(business.get("tel")) or optional_text(raw.get("tel")),
        )

    def _places(self, data: dict) -> list[Place]:
        places = []
        rows = data.get("pois")
        if not isinstance(rows, list):
            raise TripError("map_invalid", "高德地图缺少地点列表", 502)
        for raw in rows:
            try:
                places.append(self._place(raw))
            except (KeyError, AttributeError, TypeError, ValidationError, ValueError):
                continue
        if rows and not places:
            raise TripError("map_invalid", "高德返回的地点缺少有效坐标或城市信息", 502)
        return places

    def _resolve_area(self, city: str) -> AdministrativeArea | None:
        if city in self.areas:
            return self.areas[city]
        data = self._get("/v3/config/district", keywords=city, subdistrict="0", extensions="base")
        rows = data.get("districts")
        if not isinstance(rows, list):
            raise TripError("map_invalid", "高德返回的行政区域数据格式异常", 502)
        exact = {}
        partial = {}
        for row in rows:
            if (area := AdministrativeArea.from_record(row)) is None:
                continue
            if same_city(city, area.name) or city == area.adcode:
                exact[area.adcode] = area
            elif len(city) >= 2 and area.name.startswith(city):
                partial[area.adcode] = area
        choices = exact or partial
        if len(choices) != 1:
            return None
        area = next(iter(choices.values()))
        self.areas[city] = area
        return area

    def _transit_city_code(self, place: Place) -> str:
        if place.city_code:
            return place.city_code
        for keyword in (place.city, place.adcode):
            if keyword:
                area = self._resolve_area(keyword)
                if area and area.city_code and area.contains(place):
                    return area.city_code
        raise TripError("route_missing", f"高德未能核验{place.city}的公交城市编码")

    def matches_city(self, place: Place, city: str) -> bool:
        if same_city(place.city, city):
            return True
        if not place.adcode:
            return False
        area = self._resolve_area(city)
        return area is not None and area.contains(place)

    def _search_in_city(self, city: str, **parameters: str) -> list[Place]:
        area = self.areas.get(city)
        scope = area.adcode if area else city
        data = self._get("/v3/place/text", city=scope, citylimit="true", **parameters)
        places = self._places(data)
        direct = [place for place in places if same_city(place.city, city)] if not area else []
        if direct:
            return direct
        area = area or self._resolve_area(city)
        if area is None:
            return []
        matches = [place for place in places if area.contains(place)]
        if matches or area.adcode == scope:
            return matches
        data = self._get("/v3/place/text", city=area.adcode, citylimit="true", **parameters)
        return [place for place in self._places(data) if area.contains(place)]

    def _city_from_query(self, query: str) -> AdministrativeArea | None:
        compact = re.sub(r"[\s,，·]+", "", query).removeprefix("中国")
        if not re.match(r"[\u3400-\u9fff]", compact):
            return None

        def children(row: dict) -> list[dict]:
            rows = row.get("districts")
            return (
                [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []
            )

        with self._search_cities_lock:
            if self._search_cities is None:
                data = self._get(
                    "/v3/config/district", keywords="中国", subdistrict="2", extensions="base"
                )
                cities = {}
                for country in children(data):
                    for province in children(country):
                        province_name = optional_text(province.get("name")) or ""
                        for row in (province, *children(province)):
                            area = AdministrativeArea.from_record(row)
                            if area and area.name not in {"市辖区", "县"}:
                                aliases = {area.name, area.name.removesuffix("市")}
                                for alias in aliases:
                                    if len(alias) >= 2:
                                        cities[alias] = area
                                        if province_name != area.name:
                                            cities[province_name + alias] = area
                                            cities[province_name.removesuffix("省") + alias] = area
                if not cities:
                    raise TripError("map_invalid", "高德未返回城市范围，请重试地点搜索", 502)
                self._search_cities = cities
            cities = self._search_cities
        prefix = max((name for name in cities if compact.startswith(name)), key=len, default="")
        return cities.get(prefix)

    def search(self, query: str, city: str) -> list[Place]:
        if not city:
            area = self._city_from_query(query)
            if area is None:
                return self._places(self._get("/v3/place/text", keywords=query, offset="8"))
            city = area.name
            self.areas.setdefault(city, area)
        return self._search_in_city(city, keywords=query, offset="8")

    def recommendations(self, city: str, category: AttractionCategory) -> list[Place]:
        indoor = "140100|140200|140400|140600|140700"
        parks = "110100|110200"
        types = {"all": f"{parks}|{indoor}", "indoor": indoor, "parks": parks}
        selected = types[category]
        prefixes = tuple(code[:4] for code in selected.split("|"))
        results = {}
        for place in self._search_in_city(city, types=selected, offset="16"):
            codes = (place.type_code or "").split("|")
            if any(code.startswith(prefixes) and code != "110106" for code in codes):
                results.setdefault(place.name, place)
        return list(results.values())

    def nearby_restaurants(self, anchor: Place) -> list[Place]:
        if anchor.longitude is None or anchor.latitude is None:
            return []
        data = self._get(
            "/v3/place/around",
            location=f"{anchor.longitude:.6f},{anchor.latitude:.6f}",
            types="050100",
            radius="650",
            sortrule="weight",
            offset="5",
            extensions="all",
        )
        results = {}
        for place in self._places(data):
            if same_city(anchor.city, place.city) and (place.type_code or "").startswith("05"):
                results.setdefault(place.name, place)
        return sorted(results.values(), key=lambda place: place.rating or 0, reverse=True)

    def forecast(
        self, city: str, day: date, origin_id: str, adcode: str | None = None
    ) -> Forecast | None:
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        if not 0 <= (day - today).days <= 2:
            return None
        if adcode is None:
            origin = self.place(origin_id)
            if not self.matches_city(origin, city):
                raise TripError("outside_city", f"{origin.name} 不在行程城市 {city}")
            adcode = origin.adcode
        if not adcode:
            raise TripError("weather_area_missing", "暂未查到出发地对应的天气区域")
        data = self._get("/v3/weather/weatherInfo", city=adcode, extensions="all")
        forecasts = data.get("forecasts")
        if not isinstance(forecasts, list):
            raise TripError("weather_invalid", "高德返回的天气预报格式异常", 502)
        for forecast in forecasts:
            if not isinstance(forecast, dict) or forecast.get("adcode") != adcode:
                continue
            casts = forecast.get("casts")
            if not isinstance(casts, list):
                continue
            for cast in casts:
                if not isinstance(cast, dict) or cast.get("date") != day.isoformat():
                    continue
                day_weather = optional_text(cast.get("dayweather"))
                night_weather = optional_text(cast.get("nightweather"))
                if not (day_weather or night_weather):
                    continue
                day_temp = cast.get("daytemp")
                night_temp = cast.get("nighttemp")
                try:
                    return Forecast(
                        date=day,
                        area=optional_text(forecast.get("city")) or city,
                        day_weather=day_weather,
                        night_weather=night_weather,
                        day_temperature=day_temp
                        if isinstance(day_temp, int)
                        else optional_text(day_temp),
                        night_temperature=night_temp
                        if isinstance(night_temp, int)
                        else optional_text(night_temp),
                        reported_at=optional_text(forecast.get("reporttime")),
                        source=self.name,
                    )
                except ValidationError as error:
                    raise TripError("weather_invalid", "高德返回的天气预报格式异常", 502) from error
        return None

    def place(self, place_id: str) -> Place:
        return self._place_detail("/v3/place/detail", place_id, extensions="all")

    def place_with_business(self, place_id: str) -> Place:
        return self._place_detail("/v5/place/detail", place_id, show_fields="business")

    def _place_detail(self, path: str, place_id: str, **params: str) -> Place:
        places = self._places(self._get(path, id=place_id, **params))
        for place in places:
            if place.id == place_id:
                return place
        raise TripError("place_not_found", f"未找到地点 {place_id}", 404)

    def route(
        self,
        origin: Place,
        destination: Place,
        mode: Mode,
        preference: RoutePreference | None = None,
        *,
        day: date | None = None,
    ) -> Route:
        if None in (origin.longitude, origin.latitude, destination.longitude, destination.latitude):
            raise TripError("route_missing", "地点缺少坐标，无法查询路线")
        endpoints = {
            "origin": f"{origin.longitude:.6f},{origin.latitude:.6f}",
            "destination": f"{destination.longitude:.6f},{destination.latitude:.6f}",
        }
        path = f"/v5/direction/{'bicycling' if mode == 'cycling' else mode}"
        params = {**endpoints, "show_fields": "cost,polyline"}
        variants_key = "paths"
        if mode == "transit" or mode in RAIL_MODES:
            path = "/v5/direction/transit/integrated"
            variants_key = "transits"
            params.update(
                city1=self._transit_city_code(origin), city2=self._transit_city_code(destination)
            )
            if preference == "fastest":
                params["strategy"] = "8"
            if day is not None:
                params["date"] = day.isoformat()
            if mode in RAIL_MODES:
                params["AlternativeRoute"] = "10"
        elif mode == "walking" and preference:
            params["alternative_route"] = "3"
        elif mode == "driving" and preference == "shortest":
            # Driving v3 strategy 11 includes a distance-first candidate.
            path = "/v3/direction/driving"
            params = {**endpoints, "strategy": "11", "extensions": "all"}
        elif mode == "driving" and preference == "fastest":
            params["strategy"] = "38"
        data = self._get(path, **params)
        route = data.get("route")
        variants = route.get(variants_key) if isinstance(route, dict) else None
        candidates = []
        for option in variants if isinstance(variants, list) else []:
            if not isinstance(option, dict):
                continue
            if mode in RAIL_MODES:
                trains = railway_segments(option)
                if not trains or (
                    mode == "high_speed_rail"
                    and not all(
                        str(train.get("type")) in HIGH_SPEED_CODES
                        or train_number(train).startswith(("G", "D", "C"))
                        for train in trains
                    )
                ):
                    continue
            costs = option.get("cost")
            seconds = nonnegative_int(costs.get("duration")) if isinstance(costs, dict) else None
            seconds = seconds or nonnegative_int(option.get("duration"))
            if seconds:
                candidates.append((seconds, nonnegative_int(option.get("distance")), option))
        if not candidates:
            if mode in RAIL_MODES:
                label = "高铁或动车" if mode == "high_speed_rail" else "火车"
                raise TripError("route_missing", f"高德未返回包含{label}且有有效耗时的方案")
            raise TripError("route_missing", "高德地图未返回有效的路线耗时")
        if preference == "shortest":
            with_distance = [
                (distance, seconds, option)
                for seconds, distance, option in candidates
                if distance is not None
            ]
            if not with_distance:
                raise TripError(
                    "route_distance_missing", "高德未返回路线里程，可以改按预计耗时查询"
                )
            distance, seconds, option = min(with_distance, key=lambda item: (item[0], item[1]))
            candidate_count = len(with_distance)
        else:
            seconds, distance, option = min(candidates, key=lambda item: item[0])
            candidate_count = len(candidates)
        instructions = option.get("steps")
        steps = (
            [
                s["instruction"].strip()
                for s in instructions
                if isinstance(s, dict)
                and isinstance(s.get("instruction"), str)
                and s["instruction"].strip()
            ]
            if isinstance(instructions, list)
            else []
        )
        return Route(
            origin_id=origin.id,
            destination_id=destination.id,
            mode=mode,
            minutes=ceil(seconds / 60),
            source=self.name,
            distance_m=distance,
            steps=steps,
            paths=route_paths(option),
            candidate_count=candidate_count,
            rail_services=list(
                dict.fromkeys(filter(None, map(train_number, railway_segments(option))))
            ),
        )

    def static_map(self, params: dict[str, str]) -> tuple[bytes, str]:
        try:
            response = self.client.get(
                "https://restapi.amap.com/v3/staticmap", params={**params, "key": self.key}
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            raise TripError("map_image_unavailable", "暂时无法加载高德地图预览", 502) from error
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if (
            media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif"}
            or not response.content
        ):
            raise TripError(
                "map_image_unavailable", "高德未返回地图图片，请检查静态地图权限或配额", 502
            )
        return response.content, media_type


# Static map previews


class MapMarker(Schema):
    name: Name
    position: Coordinate


class MapScene(Schema):
    markers: list[MapMarker] = Field(min_length=1, max_length=9)
    paths: list[Annotated[list[Coordinate], Field(min_length=2, max_length=5000)]] = Field(
        default_factory=list, max_length=300
    )
    traffic: bool = False


def static_map_params(scene: MapScene) -> dict[str, str]:
    def point_text(point: Coordinate) -> str:
        return f"{point[0]:.6f},{point[1]:.6f}"

    params = {
        "size": "750*440",
        "traffic": "1" if scene.traffic else "0",
        "markers": "|".join(
            f"mid,0x126d8a,{index}:{point_text(marker.position)}"
            for index, marker in enumerate(scene.markers, start=1)
        ),
    }
    # The raster endpoint supports up to four lines and has a limited request URL length.
    if selected := scene.paths[:4]:
        lines = []
        for path in selected:
            positions = (
                range(len(path))
                if len(path) <= 35
                else (round(i * (len(path) - 1) / 34) for i in range(35))
            )
            lines.append(";".join(point_text(path[i]) for i in positions))
        # Amap allows four paths in a static image, including the white casing.
        casing = [f"14,0xFFFFFF,1,,:{line}" for line in lines[: 4 - len(lines)]]
        highlights = [f"9,0x008A4B,1,,:{line}" for line in lines]
        params["paths"] = "|".join([*casing, *highlights])
    return params
