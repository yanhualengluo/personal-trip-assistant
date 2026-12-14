"""Shared UI components for conversation, itinerary details, and backend access."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from functools import lru_cache
from html import escape
from time import monotonic
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import streamlit as st
from pydantic import TypeAdapter

from .attractions import admission_policy, attraction_label, is_attraction, rank_attractions
from .config import runtime_settings
from .constraints import constraint_labels
from .demo import (
    ADJUST_EXAMPLE,
    CREATE_EXAMPLE,
    REVISION_EXAMPLE,
    SECOND_EXAMPLE,
)
from .domain import (
    AMAP_SOURCE,
    RAIL_MODES,
    ChatResult,
    DayConstraints,
    Draft,
    Forecast,
    Place,
    StopReference,
    TripWorkspace,
    conversation_travel_mode,
)
from .domain import MODE_LABELS as MODES
from .maps import leg_mode, same_city

# HTTP access and response contracts


response_adapter = lru_cache(maxsize=16)(TypeAdapter)
LONG_OPERATION_TIMEOUT = httpx.Timeout(connect=5, write=15, pool=5, read=None)


class ApiError(Exception):
    def __init__(self, message, *, request_id=None, code=None):
        super().__init__(message)
        self.request_id = request_id
        self.code = code


def request(method, path, *, timeout=120, contract=None, binary=False, **kwargs):
    try:
        response = httpx.request(
            method,
            f"{runtime_settings().api_url.rstrip('/')}{path}",
            timeout=timeout,
            trust_env=False,
            **kwargs,
        )
    except httpx.TimeoutException as error:
        raise ApiError("行程服务响应超时，请刷新并检查是否已有新草稿。") from error
    except httpx.RequestError as error:
        raise ApiError("无法连接行程服务，请检查 FastAPI 是否已启动。") from error
    if response.is_error:
        try:
            detail = response.json().get("detail", {})
        except (ValueError, AttributeError):
            detail = {}
        if isinstance(detail, list):
            detail = "；".join(
                f"{'.'.join(map(str, error['loc'][1:]))} {error['msg']}" for error in detail
            )
        elif isinstance(detail, dict):
            raise ApiError(
                detail.get("message") or f"服务返回 {response.status_code}",
                request_id=detail.get("request_id"),
                code=detail.get("code"),
            )
        raise ApiError(detail, request_id=response.headers.get("X-Request-ID"))
    if binary:
        return response.content
    try:
        data = response.json() if response.content else None
        if contract is not None:
            response_adapter(contract).validate_python(data)
    except ValueError as error:
        raise ApiError(
            "行程服务返回的数据格式异常。", request_id=response.headers.get("X-Request-ID")
        ) from error
    return data


# Shared navigation and errors


def show_api_error(error: ApiError):
    st.error(str(error))
    if error.request_id:
        st.caption(f"请求编号 {error.request_id}")


def select_draft(draft, *, revised=True):
    # Only a new edit may show a change summary. Opening a saved draft is navigation.
    st.session_state["revision-draft"] = draft["id"] if revised else None
    changed_days = {diff.get("day") for diff in draft["result"]["differences"] if diff.get("day")}
    if len(changed_days) == 1:
        st.session_state[f"focus-schedule-day:{draft['trip_id']}"] = changed_days.pop()
    st.query_params["trip"] = draft["trip_id"]
    st.query_params["draft"] = draft["id"]
    st.rerun()


def draft_change_path(trip_id, draft_id=None):
    path = f"/trips/{trip_id}/drafts"
    return f"{path}/{draft_id}/changes" if draft_id else path


def request_draft_change(path, operations, *, day, version):
    return request(
        "POST",
        path,
        contract=Draft,
        timeout=LONG_OPERATION_TIMEOUT,
        json={"operations": operations, "day": day, "base_version": version},
    )


ENDPOINT_LABELS = {"origin": "起点", "destination": "终点"}


@st.dialog("选择地点")
def pick_endpoint(kind, key, current, *, path=None, day=1, version=None):
    label = ENDPOINT_LABELS[kind]
    st.write(f"选择{label}")
    with st.form(f"{key}:search"):
        query = st.text_input("地点名称或地址", placeholder="输入车站、酒店、景点或详细地址")
        search = st.form_submit_button("搜索")
    state_key = f"{key}:results"
    if search and query.strip():
        try:
            st.session_state[state_key] = request(
                "GET", "/places", params={"query": query.strip()}, contract=list[Place]
            )
        except ApiError as error:
            st.session_state.pop(state_key, None)
            show_api_error(error)
    places = st.session_state.get(state_key)
    if places == []:
        st.info("没有找到匹配的地点，可以加上城市或更完整的地址。")
    for place in places or ():
        location = f"{place['city']} · {place['address']}" if place["address"] else place["city"]
        if not st.button(
            f"{place['name']} · {location}", key=f"{key}:place:{place['id']}", width="stretch"
        ):
            continue
        if path and (not current or current["id"] != place["id"]):
            operation = {
                "type": f"set_{kind}",
                "place_id": place["id"],
                "city": place["city"],
            }
            try:
                revised = request_draft_change(path, [operation], day=day, version=version)
            except ApiError as error:
                show_api_error(error)
                return
            st.session_state.pop(state_key, None)
            select_draft(revised)
        if not path:
            st.session_state[key] = place
        st.session_state.pop(state_key, None)
        st.rerun()
    if not path and current and st.button(f"清除{label}", type="tertiary"):
        st.session_state.pop(key, None)
        st.session_state.pop(state_key, None)
        st.rerun()


def endpoint_buttons(
    *, trip_id=None, draft_id=None, trip=None, version=None, day=1, disabled=False
):
    path = draft_change_path(trip_id, draft_id) if trip_id else None
    endpoints = (
        {"origin": trip["origin"], "destination": trip["activities"][-1]["place"]} if trip else {}
    )
    for (kind, label), column in zip(ENDPOINT_LABELS.items(), st.columns(2), strict=True):
        key = f"endpoint:{kind}" if not path else f"endpoint:{trip_id}:{draft_id}:{day}:{kind}"
        current = endpoints.get(kind) if path else st.session_state.get(key)
        text = f"{label} · {current['name']}" if current else f"选择{label}"
        icon = ":material/trip_origin:" if kind == "origin" else ":material/location_on:"
        if column.button(
            text, icon=icon, key=key + ":pick", disabled=disabled, width="stretch", wrap=True
        ):
            pick_endpoint(kind, key, current, path=path, day=day, version=version)


# Weather, recommendations, and schedules


def amap_route_url(origin, destination, mode):
    if origin["id"] == destination["id"] or any(
        place.get("source") != AMAP_SOURCE or place.get(axis) is None
        for place in (origin, destination)
        for axis in ("longitude", "latitude")
    ):
        return None
    modes = {
        "walking": "walk",
        "cycling": "ride",
        "transit": "bus",
        "driving": "car",
        "rail": "bus",
        "high_speed_rail": "bus",
    }
    params = {"mode": modes[mode], "callnative": "1", "src": "personal-trip-assistant"}
    for key, place in (("from", origin), ("to", destination)):
        params[key] = f"{place['longitude']},{place['latitude']},{place['name']}"
    return f"https://uri.amap.com/navigation?{urlencode(params)}"


def amap_detail_url(place):
    query = urlencode({"poiid": place.id, "callnative": "1", "src": "personal-trip-assistant"})
    return f"https://uri.amap.com/poidetail?{query}"


def trip_visits(trip):
    visits = {}
    for activity in trip["activities"]:
        place = Place.model_validate(activity["place"])
        policy = admission_policy(place)
        if policy or is_attraction(place):
            visits[place.id] = (place, policy)
    return visits


def visit_status(policy):
    if policy is None:
        return "预约待核实"
    return "需预约" if policy.requires_reservation else "无需预约"


def visit_table_fields(visits, place_id, bookings, arrival):
    if bookings:
        deadline = min((booking.time for booking in bookings if booking.time), default=None)
        status = "已登记预约"
        if deadline:
            status += f" · {deadline:%H:%M}"
            if arrival and arrival[:5] > deadline.strftime("%H:%M"):
                status += " · 到场较晚"
        policy = visits[place_id][1] if place_id in visits else None
        url = next((str(booking.url) for booking in bookings if booking.url), None)
        return {"预约提醒": status, "预约入口": url or (policy.booking_url if policy else None)}
    if not visits:
        return {}
    match = visits.get(place_id)
    policy = match[1] if match else None
    return {
        "预约提醒": visit_status(policy) if match else None,
        "预约入口": policy.booking_url if policy else None,
    }


def booking_link_column(rows):
    if any(row.get("预约入口") for row in rows):
        return st.column_config.LinkColumn(display_text="查看预约")
    return None


def show_selected_visit(item, origin, activity, schedule):
    place = item.place
    policy = admission_policy(place)
    details = place
    if place.source == AMAP_SOURCE:
        cache_key = f"visit-details-v2:{place.city}:{place.id}"
        if not st.session_state.get(cache_key):
            try:
                with st.spinner("正在查询景点详情…"):
                    st.session_state[cache_key] = Place.model_validate(
                        request(
                            "GET",
                            f"/places/{place.id}",
                            params={"city": place.city, "business": "true"},
                            timeout=12,
                        )
                    )
            except ApiError:
                st.caption("高德详情暂时不可用，已显示现有信息。")
        details = st.session_state.get(cache_key) or place

    st.write(place.name)
    summary = [attraction_label(place), visit_status(policy)]
    if item.official_guide:
        summary.append("5A景区")
    rating = details.rating or place.rating
    if rating:
        summary.append(f"高德 {rating:g} 分")
    st.caption(" · ".join(summary))
    if activity:
        slot = next(
            (
                slot
                for slot in (schedule or {}).get("items", [])
                if slot["activity_id"] == activity["id"]
            ),
            None,
        )
        when = f"{slot['start'][:5]}–{slot['end'][:5]}" if slot else "时间待核验"
        duration = slot["duration_minutes"] if slot else activity["duration_minutes"]
        st.write(f"{when} · {activity['title']} · 停留 {duration} 分钟")
    elif item.indoor_for_weather:
        st.caption("室内备选 · 当前预报下可优先考虑")
    if address := details.address or place.address:
        st.write(f"地址 · {address}")
    if item.distance_m is not None:
        st.caption(f"距{origin.name}直线约 {item.distance_m / 1000:.1f} 公里")
    hours = details.hours_note or place.hours_note
    phone = details.phone or place.phone
    if hours:
        st.write(f"开放时间 · {hours}")
    if phone:
        numbers = [part.strip() for part in re.split(r"[;；、,，|/\n]", phone)]
        dialable = [
            number
            for number in numbers
            if re.fullmatch(r"\+?[0-9()\- ]{5,25}", number) and any(c.isdigit() for c in number)
        ]
        if dialable:
            links = [f"[{number}](tel:{re.sub(r'[^+0-9]', '', number)})" for number in dialable]
            st.markdown("电话 · " + "、".join(links))
        else:
            st.text(f"电话 · {phone}")
    if policy:
        st.caption(policy.note)
    if place.source == AMAP_SOURCE and not (hours and phone):
        st.caption("未提供的开放时间或电话，可到高德详情页核对。")
    with st.container(horizontal=True, gap="small"):
        if policy:
            if policy.booking_url:
                st.link_button("去官方预约", policy.booking_url, type="primary")
            label = (
                "查看官方预约指引"
                if policy.requires_reservation and not policy.booking_url
                else "查看官方须知"
            )
            st.link_button(label, policy.source_url)
        if item.official_guide and not policy:
            st.link_button("查看官方介绍", item.official_guide)
        if place.source == AMAP_SOURCE:
            st.link_button("在高德查看景点详情", amap_detail_url(place))


def day_city_place(trip):
    city = trip["city"]
    if same_city(trip.get("origin_city") or city, city):
        return trip["origin"]
    return next(
        (
            activity["place"]
            for activity in trip["activities"]
            if same_city(activity.get("city") or city, city)
        ),
        None,
    )


def show_trip_weather(trip, slot):
    city = trip["city"]
    place = day_city_place(trip)
    if place is None:
        slot.caption("行程天气 · 当天暂无目的地预报。")
        return None
    adcode = place.get("adcode")
    cache_key = f"trip-forecast:{city}:{adcode or place['id']}:{trip['date']}"
    expires, weather, notice = st.session_state.get(cache_key, (0, None, None))
    if monotonic() >= expires:
        params = {"city": city, "day": trip["date"], "origin_id": place["id"]}
        if adcode:
            params["adcode"] = adcode
        try:
            with slot.container():
                with st.spinner("正在获取行程天气…"):
                    forecast = request("GET", "/weather", params=params, timeout=12)
        except ApiError:
            notice = "天气暂未更新，已显示最近一次预报。" if weather else "天气暂时不可用。"
            ttl = 300
        else:
            weather = Forecast.model_validate(forecast) if forecast is not None else None
            notice = None if weather else "行程当天暂无预报。"
            ttl = 1800 if weather else 600
        st.session_state[cache_key] = (monotonic() + ttl, weather, notice)
    with slot.container():
        if weather is None:
            st.caption(f"行程天气 · {notice}")
        else:
            show_weather_summary(weather, notice)
    return weather


def show_weather_summary(weather, notice):
    periods = []
    for label, condition, temperature in (
        ("白天", weather.day_weather, weather.day_temperature),
        ("夜间", weather.night_weather, weather.night_temperature),
    ):
        if condition or temperature is not None:
            periods.append(
                f"{label} {condition or ''} {f'{temperature}°C' if temperature is not None else ''}".strip()
            )
    with st.container(key="trip-weather"):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown(":material/partly_cloudy_day: **行程天气**", width="content")
            st.write(" · ".join(periods))
        details = [weather.area, weather.source]
        if weather.reported_at:
            details.append(f"更新于 {weather.reported_at}")
        st.caption(" · ".join(details))
        if notice:
            st.caption(notice)
        if reminders := weather.reminders():
            st.warning(" ".join(reminders))


def show_city_suggestions(
    key,
    trip=None,
    *,
    city=None,
    weather=None,
    entries=None,
    edit_path=None,
    day=1,
    version=None,
    schedule=None,
):
    city = trip["city"] if trip else city
    if not city:
        return
    label = "景点指南" if trip else "查看景点推荐"
    if st.button(label, key=f"sightseeing:{key}", type="tertiary", icon=":material/explore:"):
        sightseeing_dialog(city, trip, weather, entries, edit_path, day, version, schedule)


def nearby_candidates(city, trip, entries):
    cache_key = f"sightseeing-results:{city.removesuffix('市')}"
    if entries is None:
        if cache_key not in st.session_state:
            with st.spinner("正在查找景点…"):
                st.session_state[cache_key] = request(
                    "GET",
                    "/places/recommendations",
                    params={"city": city, "category": "all", "limit": 16},
                    timeout=12,
                    contract=list[Place],
                )
        entries = st.session_state[cache_key]
    planned = (
        {
            activity["place"]["id"]
            for activity in [*trip["activities"], *trip.get("completed_activities", [])]
        }
        if trip
        else set()
    )
    return [Place.model_validate(entry) for entry in entries if entry["id"] not in planned]


@st.dialog("景点指南", width=930, icon=":material/explore:")
def sightseeing_dialog(city, trip, weather, entries, edit_path, day, version, schedule):
    visits = trip_visits(trip) if trip else {}
    planned = False
    if visits:
        planned = (
            st.segmented_control(
                "景点范围",
                ["附近推荐", "当天已排"],
                default="附近推荐",
                required=True,
                label_visibility="collapsed",
            )
            == "当天已排"
        )
    if planned:
        places = [place for place, _ in visits.values()]
    else:
        try:
            places = nearby_candidates(city, trip, entries)
        except ApiError as error:
            show_api_error(error)
            st.button("重新查询景点")
            return
    if not places:
        st.info(f"{city}暂时没有其他可用的景点推荐。")
        return
    reference = day_city_place(trip) if trip else None
    origin = Place.model_validate(reference) if reference else None
    ranked = {item.place.id: item for item in rank_attractions(places, [], origin, weather)}
    choices = [p.id for p in places] if planned else list(ranked)
    left, right = st.columns([2, 3], gap="medium")
    with left:
        if len(choices) > 4:
            query = (
                st.text_input(
                    "筛选景点", placeholder="输入名称、类型或地址", label_visibility="collapsed"
                )
                .strip()
                .casefold()
            )
            if query:
                choices = [
                    pid
                    for pid in choices
                    if query
                    in " ".join(
                        (
                            ranked[pid].place.name,
                            attraction_label(ranked[pid].place),
                            ranked[pid].place.address,
                        )
                    ).casefold()
                ]
        if not choices:
            st.caption("没有匹配的景点，请换个关键词。")
            return
        hint = " · 上下滚动可查看更多" if len(choices) > 3 else ""
        st.caption(f"{city} · {len(choices)} 个景点{hint}")
        with st.container(key="guide-list"):
            selected = st.radio(
                "选择景点",
                choices,
                format_func=lambda pid: ranked[pid].place.name,
                width="stretch",
                label_visibility="collapsed",
            )
    item = ranked[selected]
    place = item.place
    activity = (
        next((a for a in trip["activities"] if a["place"]["id"] == selected), None)
        if planned
        else None
    )
    with right:
        with st.container(key=f"attraction-card-{place.id}"):
            show_selected_visit(item, origin, activity, schedule)
        if not planned and edit_path:
            duration = st.number_input(
                "预计停留（分钟）", min_value=5, max_value=720, value=60, step=5
            )
            if st.button(
                "加入当天草稿", key=f"add-sightseeing:{place.id}", type="primary", width="stretch"
            ):
                operation = {
                    "type": "add",
                    "activity": {
                        "id": uuid4().hex,
                        "place_id": place.id,
                        "city": place.city,
                        "title": place.name,
                        "duration_minutes": duration,
                    },
                }
                try:
                    with st.spinner("正在核验新增景点的路线和时间…"):
                        revised = request_draft_change(
                            edit_path, [operation], day=day, version=version
                        )
                except ApiError as error:
                    show_api_error(error)
                    return
                st.session_state[f"focus-schedule-day:{revised['trip_id']}"] = day
                select_draft(revised)


def day_view(trip, schedule, day):
    if day == 1:
        return trip, schedule
    daily = trip["additional_days"][day - 2]
    return (
        {**trip, **daily, "city": daily.get("city") or trip["city"]},
        schedule["additional_days"][day - 2] if schedule else None,
    )


def schedule_timeline(rows):
    """Render the same schedule rows as a compact list when the table won't fit."""
    items = []
    for row in rows:
        details = []
        if row["地点"] not in (row["活动"], "—"):
            details.append(row["地点"])
        if row["途中"] != "—":
            details.append(row["途中"])
        if status := row.get("预约提醒"):
            details.append(status)
        links = []
        for field, label in (("高德路线", "高德路线"), ("预约入口", "查看预约")):
            url = row.get(field)
            if url and url.startswith(("https://", "http://")):
                links.append(
                    f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{label}</a>'
                )
        items.append(
            f"<li><b>{escape(row['时间'])}</b><strong>{escape(row['活动'])}</strong>"
            + "".join(f"<span>{escape(detail)}</span>" for detail in details)
            + (f"<div>{''.join(links)}</div>" if links else "")
            + "</li>"
        )
    return '<ol class="trip-timeline">' + "".join(items) + "</ol>"


def show_schedule(
    trip,
    schedule,
    key,
    *,
    include_weather=True,
    preview=False,
    conflicts=(),
    route_hint=False,
    workspace: TripWorkspace | None = None,
):
    st.caption(f"{trip['date']} · {trip['origin']['name']} {trip['departure'][:5]} 出发")
    constraints = trip.get("constraints")
    labels = constraint_labels(
        DayConstraints.model_validate(constraints) if constraints else None,
        trip.get("total_budget_cents"),
    )
    if labels:
        st.caption(" · ".join(f"{name} {value}" for name, value in labels.items()))
    weather_slot = st.empty() if include_weather else None
    visits = trip_visits(trip)
    travel_date = date.fromisoformat(trip["date"])
    origin = trip["origin"]
    places = {
        origin["id"]: origin,
        **{activity["place_id"]: activity["place"] for activity in trip["activities"]},
    }
    slots = (
        {
            item["activity_id"]: (item, leg["route"])
            for item, leg in zip(schedule["items"], schedule["legs"], strict=True)
        }
        if schedule
        else {}
    )
    issues = {issue["activity_id"]: issue for issue in conflicts if issue.get("activity_id")}
    rail = False
    rows = []
    for activity in trip["activities"]:
        destination = activity["place"]
        start = origin
        arrival = None
        cross_city = not same_city(start["city"], destination["city"])
        if slot := slots.get(activity["id"]):
            item, route = slot
            arrival = item["arrival"]
            rows.extend(
                {
                    "时间": f"{pause['start'][:5]}–{pause['end'][:5]}",
                    "活动": "预留休息",
                    "地点": "—",
                    "途中": "—",
                    "高德路线": None,
                }
                for pause in item.get("breaks_before", [])
            )
            start = places[route["origin_id"]]
            cross_city = not same_city(start["city"], destination["city"])
            services = route.get("rail_services", [])
            mode = route["mode"]
            rail |= bool(services) or mode in RAIL_MODES
            mode_label = "跨城公共交通" if cross_city and mode == "transit" else MODES[mode]
            travel = f"{mode_label} {route['minutes']} 分钟"
            if services:
                travel += f"（{'、'.join(services)}）"
            if start["id"] == destination["id"]:
                travel = "同一地点"
            time_label = f"{item['start'][:5]}–{item['end'][:5]}"
        else:
            mode = leg_mode(
                start["city"], destination["city"], trip["mode"], activity.get("travel_mode")
            )
            issue = issues.get(activity["id"])
            if issue:
                time_label = "待核验"
                travel = "路线待核验" if issue["code"] == "route_missing" else "安排有冲突"
            else:
                time_label = "待安排" if conflicts or not slots else "未排入"
                travel = "—"
        location = (
            f"{destination['city']} · {destination['name']}" if cross_city else destination["name"]
        )
        if (destination.get("type_code") or "").startswith("05") and destination.get("rating"):
            location += f" · 高德 {destination['rating']:g} 分"
        bookings = (
            workspace.bookings_for(travel_date, activity["id"], destination["id"])
            if workspace
            else []
        )
        visit = visit_table_fields(visits, destination["id"], bookings, arrival)
        if (
            workspace
            and visit.get("预约提醒") == "预约待核实"
            and workspace.admission_checked(
                travel_date, StopReference(activity_id=activity["id"], place_id=destination["id"])
            )
        ):
            visit["预约提醒"] = "已核实预约要求"
        rows.append(
            {
                "时间": time_label,
                "活动": activity["title"],
                "地点": location,
                "途中": travel,
                "高德路线": amap_route_url(start, destination, mode),
                **visit,
            }
        )
        origin = destination
    booking_column = booking_link_column(rows)
    if route_hint and any(row["高德路线"] for row in rows):
        st.caption("打开高德路线可以切换出行方式。")
    with st.container(key=f"route-plan:{key}", gap=None):
        st.html(schedule_timeline(rows))
        st.dataframe(
            rows,
            hide_index=True,
            row_height=45,
            placeholder="—",
            column_order=[
                "时间",
                "活动",
                "地点",
                *(["预约提醒"] if any(row.get("预约提醒") for row in rows) else []),
                *(["预约入口"] if booking_column else []),
                "途中",
                "高德路线",
            ],
            column_config={
                "高德路线": st.column_config.LinkColumn(display_text="在高德查看"),
                "预约入口": booking_column,
            },
        )
    if preview:
        st.caption("已排出的时间可以先查看，处理标记的问题后即可确认草稿。")
    if rail:
        st.caption("铁路耗时为估算，车次与余票以购票页为准。")
    if completed := trip.get("completed_activities"):
        st.caption("已完成 · " + "、".join(stop["title"] for stop in completed))
    if visits and not route_hint:
        show_city_suggestions(key, trip, schedule=schedule)
    return show_trip_weather(trip, weather_slot) if weather_slot is not None else None


# Conversation


CREATION_CHAT_KEY = "chat-create"
CREATION_HISTORY_KEY = "chat-history:new"


@st.cache_resource(show_spinner=False)
def chat_workers():
    return ThreadPoolExecutor(max_workers=4, thread_name_prefix="trip-chat")


def run_chat_request(path, payload):
    try:
        result = request(
            "POST", path, json=payload, contract=ChatResult, timeout=LONG_OPERATION_TIMEOUT
        )
        if result["status"] == "editable_form":
            raise ApiError("行程服务返回了旧版表单，请重试生成行程草稿。")
    except ApiError as error:
        return None, error
    return result, None


def submit_chat(key, input_key, path, payload, *, mode_key=None, example=None):
    job_key = f"chat-job:{key}"
    if job_key in st.session_state:
        return
    if key == CREATION_CHAT_KEY:
        payload = {
            **payload,
            **{
                kind: {"place_id": place["id"], "city": place["city"]}
                for kind in ENDPOINT_LABELS
                if (place := st.session_state.get(f"endpoint:{kind}"))
            },
        }
    user_text = example or st.session_state[input_key].strip()
    if not user_text:
        if not payload.get("origin") or not payload.get("destination"):
            st.session_state[f"chat-empty:{key}"] = True
            return
        user_text = "请安排从选定起点到终点的行程"
    if mode_key:
        payload = {**payload, "travel_mode": st.session_state.get(mode_key)}
    future = chat_workers().submit(run_chat_request, path, {**payload, "request": user_text})
    st.session_state[job_key] = (future, user_text)


def reset_chat(key, history_key):
    if job := st.session_state.pop(f"chat-job:{key}", None):
        job[0].cancel()
    for state_key in (
        key,
        history_key,
        f"chat-restore:{key}",
        f"chat-error:{key}",
        f"chat-empty:{key}",
        f"chat-mode:{key}",
    ):
        st.session_state.pop(state_key, None)
    revision_key = f"chat-input-version:{key}"
    st.session_state[revision_key] = st.session_state.get(revision_key, 0) + 1


def start_new_trip():
    reset_chat(CREATION_CHAT_KEY, CREATION_HISTORY_KEY)
    for kind in ENDPOINT_LABELS:
        st.session_state.pop(f"endpoint:{kind}", None)
        st.session_state.pop(f"endpoint:{kind}:results", None)
    for param in ("trip", "draft", "conversation"):
        st.query_params.pop(param, None)


@st.dialog("删除对话记录")
def confirm_conversation_deletion():
    st.write("这会清空所有首页的规划对话，且无法恢复。已生成的行程和草稿会保留。")
    if st.button("确认删除对话", type="primary"):
        try:
            request("DELETE", "/trips/plan/history")
        except ApiError as error:
            show_api_error(error)
        else:
            start_new_trip()
            st.session_state["planning-conversations-deleted"] = True
            st.rerun()


def planning_conversation_controls():
    if st.session_state.pop("planning-conversations-deleted", False):
        st.toast("对话记录已删除")
    if st.button(
        "删除",
        key="delete-planning-conversations",
        help="删除对话记录",
        type="tertiary",
        disabled=f"chat-job:{CREATION_CHAT_KEY}" in st.session_state,
    ):
        confirm_conversation_deletion()


def restart_if_conversation_missing(error):
    if error.code == "clarification_not_found":
        start_new_trip()
        st.rerun()


def chat_form(health, trip_id=None, *, draft=None, day=1):
    demo = health["agent_mode"] == "demo"
    conversation_first = draft is None and trip_id is None
    payload = {"conversation_first": True} if conversation_first else {"day": day}
    payload["agent_strategy"] = "supervisor" if st.session_state.get("use-team") else "single"
    if draft:
        base_trip, draft_id = draft["trip_id"], draft["id"]
        key = f"revise-draft:{draft_id}"
        path = f"/trips/{base_trip}/drafts/{draft_id}/revise"
        label = "想怎么更正这份草稿？"
        example = REVISION_EXAMPLE if draft["base_version"] == 0 else ADJUST_EXAMPLE
    elif trip_id:
        key = f"chat:{trip_id}"
        path = f"/trips/{trip_id}/adjust"
        label = "想怎么调整这一版行程？"
        example = ADJUST_EXAMPLE if demo else "例如：改从酒店出发，出发晚半小时，午餐换一家。"
    else:
        key = CREATION_CHAT_KEY
        path = "/trips/plan"
        label = "想聊什么出行问题？"
        example = "例如：10:30 从车站出发，先去博物馆，下午去公园。"
    if not conversation_first and day != 1:
        key = f"{key}:day:{day}"
    history_key = (
        CREATION_HISTORY_KEY
        if conversation_first
        else f"chat-adjustment-history:{draft['trip_id'] if draft else trip_id}:{day}"
    )
    history = st.session_state.get(history_key, [])
    pending = st.session_state.get(key)
    restore_error = None
    if conversation_first:
        conversation_id = st.query_params.get("conversation")
        if not conversation_id:
            pending, history = None, []
        elif (
            not pending
            or pending["clarification_id"] != conversation_id
            or pending.get("messages") is None
        ):
            try:
                pending = request(
                    "GET", f"/trips/plan/history/{conversation_id}", contract=ChatResult
                )
            except ApiError as error:
                restart_if_conversation_missing(error)
                restore_error = error
            else:
                history = pending["messages"]
                st.session_state[key] = pending
                st.session_state[history_key] = history
    if restore_error:
        st.caption("暂时无法接续这段对话，刷新后可以重试。")
        show_api_error(restore_error)
    elif history:
        if pending:
            st.caption("正在继续当前对话")
        elif trip_id:
            st.caption("行程已确认，可以继续在对话里调整。")
        for entry in history:
            with st.chat_message(entry["role"]):
                st.markdown(entry["content"])
    elif pending:
        st.info(pending["question"])
    if pending and not trip_id and (suggestions := pending.get("suggestions")):
        current_city = draft["result"]["trip"]["city"] if draft else ""
        if suggestions["places"] and not same_city(suggestions["city"], current_city):
            show_city_suggestions(key, city=suggestions["city"], entries=suggestions["places"])
    if pending or restore_error:
        if not conversation_first:
            st.button(
                "重新开始对话", key=f"reset:{key}", on_click=reset_chat, args=(key, history_key)
            )
        if restore_error:
            return
    elif demo and not history and not draft and trip_id:
        st.caption(f"也可以输入「{SECOND_EXAMPLE}」")
    revision_key = f"chat-input-version:{key}"
    revision = st.session_state.get(revision_key, 0)
    prompt_key = pending["clarification_id"] if pending else str(revision)
    input_key = f"chat-input:{key}:{prompt_key}"
    job_key = f"chat-job:{key}"
    job = st.session_state.get(job_key)
    if conversation_first:
        endpoint_buttons(disabled=job is not None)
    if restored := st.session_state.pop(f"chat-restore:{key}", None):
        st.session_state[input_key] = restored
    placeholder = example
    if pending:
        placeholder = (
            "继续聊，想好了可以说「就按这个来」" if conversation_first else "补充助手追问的信息"
        )
    mode_key = f"chat-mode:{key}" if conversation_first else None
    submit_args = (
        key,
        input_key,
        path,
        {**payload, "clarification_id": pending["clarification_id"] if pending else None},
    )
    if demo and conversation_first and not pending and not history:
        st.button(
            "一键体验 · 博物馆与剧场一日游", icon=":material/explore:",
            on_click=submit_chat, args=submit_args, kwargs={"example": CREATE_EXAMPLE},
            disabled=job is not None,
        )
    with st.form(f"form:{key}", border=False):
        st.text_area(
            "回复助手" if pending else label,
            value=example if demo and not pending and trip_id else "",
            placeholder=placeholder,
            key=input_key,
            max_chars=1200,
            disabled=job is not None,
        )
        buttons = st
        if conversation_first:
            modes, buttons = st.columns([3, 1], vertical_alignment="bottom")
            options = [None, *MODES]
            modes.selectbox(
                "出行方式",
                options,
                index=options.index(conversation_travel_mode(history)),
                format_func=lambda mode: MODES.get(mode, "按对话"),
                key=mode_key,
                disabled=job is not None,
            )
        buttons.form_submit_button(
            "发送",
            icon=":material/arrow_upward:",
            width="stretch" if conversation_first else "content",
            type="primary",
            disabled=job is not None,
            on_click=submit_chat,
            args=submit_args,
            kwargs={"mode_key": mode_key},
        )
    if st.session_state.pop(f"chat-empty:{key}", False):
        st.info(
            "请先填写要补充的信息。"
            if pending
            else "请先输入你想调整的内容。"
            if trip_id or draft
            else "请先输入你想聊的出行问题。"
        )
    if error := st.session_state.pop(f"chat-error:{key}", None):
        show_api_error(error)
    if job is None:
        return
    with st.spinner(
        "正在调整行程…" if not conversation_first else "助手正在处理…",
        show_time=True,
    ):
        future, submitted_text = job
        result, error = future.result()
    st.session_state.pop(job_key, None)
    if error is not None:
        if conversation_first:
            restart_if_conversation_missing(error)
        st.session_state[f"chat-error:{key}"] = error
        st.session_state[f"chat-restore:{key}"] = submitted_text
        st.rerun()
    report = (result.get("context") or {}).get("execution") or {}
    if report.get("strategy") == "supervisor":
        outcome = report.get("research")
        summary = {
            "complete": "已找到相关资料",
            "empty": "未找到相关资料，已按现有信息规划",
            "fallback": "资料核查失败，已沿用可用资料",
            "budget": "预算留给规划",
        }.get(outcome, "直接规划")
        st.session_state["team-report"] = f"上次协作 · {summary} · 模型调用 {report['calls']} 次"
    history = result.get("messages") or [*history, {"role": "user", "content": submitted_text}]
    if new_draft := result["draft"]:
        st.session_state.pop(key, None)
        st.session_state[revision_key] = revision + 1
        message = (
            "已生成待确认的草稿。你可以继续告诉我想怎么改。"
            if new_draft["status"] == "pending"
            else "草稿有冲突，原因显示在行程里。你可以继续在这里调整。"
        )
        if conversation_first:
            st.session_state.pop(history_key, None)
            st.query_params.pop("conversation", None)
            for kind in ENDPOINT_LABELS:
                st.session_state.pop(f"endpoint:{kind}", None)
        else:
            st.session_state[history_key] = [*history, {"role": "assistant", "content": message}]
        select_draft(new_draft, revised=not conversation_first)
    else:
        st.session_state[history_key] = (
            history
            if result.get("messages")
            else [*history, {"role": "assistant", "content": result["question"]}]
        )
        st.session_state[key] = result
        if conversation_first:
            st.query_params["conversation"] = result["clarification_id"]
    st.rerun()
