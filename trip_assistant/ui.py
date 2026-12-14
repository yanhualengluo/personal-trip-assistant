from base64 import b64encode
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import streamlit as st

from trip_assistant import APP_TITLE, optional_module
from trip_assistant.domain import (
    DayApproval,
    DayApprovalStatus,
    Draft,
    HealthStatus,
    Snapshot,
    TripState,
    TripSummary,
    TripWorkspace,
)
from trip_assistant.maps import AMAP_RATE_LIMIT_MESSAGE, same_city
from trip_assistant.scheduling import describe_changes
from trip_assistant.ui_views import (
    LONG_OPERATION_TIMEOUT,
    ApiError,
    chat_form,
    day_view,
    draft_change_path,
    endpoint_buttons,
    planning_conversation_controls,
    request,
    select_draft,
    show_api_error,
    show_city_suggestions,
    show_schedule,
    start_new_trip,
)

DRAFT_STATES = {
    "pending": "待确认",
    "blocked": "待补全",
}


def page_styles(*, itinerary=False):
    assets = Path(__file__).with_name("assets")
    css = (assets / "interface.css").read_text(encoding="utf-8")
    name, mime = ("lakeside.webp", "webp") if itinerary else ("journey.svg", "svg+xml")
    cover = assets / name
    if cover.is_file():
        image = b64encode(cover.read_bytes()).decode("ascii")
        css = f':root {{ --trip-cover: url("data:image/{mime};base64,{image}"); }}\n{css}'
    return f"<style>{css}</style>"


def place_name(place):
    return f"{place['name']} · {place['address']}" if place.get("address") else place["name"]


def itinerary_day(trip, trip_id, *, pending_days=()):
    days = [trip, *trip.get("additional_days", [])]
    focus = st.session_state.pop(f"focus-schedule-day:{trip_id}", None)
    if len(days) == 1:
        return 1
    cities = [day.get("city") or trip["city"] for day in days]
    cross_city = not all(same_city(city, trip["city"]) for city in cities)
    key = f"itinerary-day:{trip_id}:{len(days)}"
    start = 1
    if not isinstance(focus, int) or not 1 <= focus <= len(days):
        focus = None
    if len(days) > 7:
        if focus:
            st.session_state[f"{key}:range"] = (focus - 1) // 7 * 7 + 1
        start = st.selectbox(
            "日期范围",
            range(1, len(days) + 1, 7),
            format_func=lambda first: f"第 {first}–{min(first + 6, len(days))} 天",
            key=f"{key}:range",
        )

    def label(day):
        city = f" · {cities[day - 1]}" if cross_city else ""
        status = " · 待处理" if day in pending_days else ""
        return f"第 {day} 天 · {days[day - 1]['date'][5:]}{city}{status}"

    control_key = key if len(days) <= 7 else f"{key}:{start}"
    if focus:
        st.session_state[control_key] = focus
    return (
        st.segmented_control(
            "行程日期",
            list(range(start, min(start + 7, len(days) + 1))),
            default=None if focus else start,
            format_func=label,
            key=control_key,
        )
        or start
    )


def show_day_confirmation(trip_id, draft, day, days, caption, action):
    base = f"/trips/{trip_id}/drafts/{draft['id']}/days"
    selected = days[day - 1]
    count = sum(item["confirmed"] for item in days)
    state = "已确认" if selected["confirmed"] else "待确认" if selected["ready"] else "待补全"
    caption.caption(f"第 {day} 天{state} · 已确认 {count}/{len(days)} 天")
    if selected["changed_since_confirmation"]:
        caption.caption("当天安排已有调整，可以重新确认保存这一版。")
    if action.button(
        "确认当天",
        disabled=not selected["ready"] or selected["confirmed"],
        key=f"day-confirm:{draft['id']}:{day}",
        width="stretch",
    ):
        request("POST", f"{base}/{day}/confirm", contract=DayApproval)
        st.session_state[f"day-confirmed:{trip_id}"] = day
        st.rerun()
    if confirmed := st.session_state.pop(f"day-confirmed:{trip_id}", None):
        st.toast(f"第 {confirmed} 天已确认")
    return count > 0


def schedule_heading(title):
    with st.container(
        horizontal=True, vertical_alignment="center", key="schedule-heading", gap="xsmall"
    ):
        st.subheader(title, anchor=False)
        return st.container(width="content"), st.container(width="content")


def show_draft(health, trip_id, drafts, *, workspace_data=None, records=None, can_export=False):
    identifiers = {draft["id"]: draft for draft in drafts}
    selected = st.query_params.get("draft")
    draft_id = selected if selected in identifiers else drafts[0]["id"]
    if len(drafts) > 1:
        draft_id = st.selectbox(
            "待处理的草稿",
            list(identifiers),
            index=list(identifiers).index(draft_id),
            format_func=lambda identifier: (
                f"{DRAFT_STATES[identifiers[identifier]['status']]} · {identifier[:8]}"
            ),
        )
    if draft_id != selected:
        st.query_params["draft"] = draft_id
    draft = identifiers[draft_id]
    result = draft["result"]
    blocked = draft["status"] == "blocked"
    if message := st.session_state.pop(f"route-refresh:{draft_id}", None):
        st.info(message)
    sightseeing, downloads = schedule_heading("行程草稿 · 待补全" if blocked else "待确认的行程")
    pending_days = {issue.get("day") or 1 for issue in result["conflicts"]}
    day = itinerary_day(result["trip"], trip_id, pending_days=pending_days)
    trip, schedule = day_view(result["trip"], result["schedule"], day)
    endpoint_buttons(
        trip_id=trip_id, draft_id=draft_id, trip=trip, version=draft["base_version"], day=day
    )
    issues = [issue for issue in result["conflicts"] if issue.get("day") in (None, day)]
    preview = result["day_previews"].get(str(day)) if blocked else None
    weather = show_schedule(
        trip,
        schedule or preview,
        f"{draft_id}:{day}",
        include_weather=not blocked,
        preview=blocked,
        conflicts=issues,
        route_hint=True,
        workspace=workspace_data,
    )
    with sightseeing:
        show_city_suggestions(
            f"{draft_id}:{day}",
            trip,
            weather=weather,
            schedule=schedule or preview,
            edit_path=draft_change_path(trip_id, draft_id),
            day=day,
            version=draft["base_version"],
        )
    for issue in issues:
        prefix = f"第 {issue['day']} 天 · " if issue.get("day") else ""
        message = issue["message"].replace(
            "高德地图拒绝查询（10021），请检查密钥权限、配额或参数", AMAP_RATE_LIMIT_MESSAGE
        )
        st.error(prefix + message)
        if issue["suggestion"]:
            st.caption(
                issue["suggestion"].replace(
                    "为这段选择另一种交通方式", "在「对话调整」里说明这段要换成哪种交通方式"
                )
            )
    if any(warning["code"] == "opening_hours_unknown" for warning in result["warnings"]):
        st.caption("部分地点的开放时间待核实。")
    for warning in result["warnings"]:
        if warning["code"] in {"budget_unknown", "dining_menu_unverified"} and warning.get(
            "day"
        ) in (None, day):
            st.caption(warning["message"])
    days = []
    if health.get("day_approval_enabled"):
        days = request(
            "GET", f"/trips/{trip_id}/drafts/{draft_id}/days", contract=list[DayApprovalStatus]
        )
    if st.session_state.get("revision-draft") != draft_id:
        st.session_state.pop("revision-draft", None)
    elif not days or not days[day - 1]["confirmed"]:
        show_draft_changes(result["differences"], day, trip)
    can_refresh = any(issue["code"] == "route_missing" for issue in result["conflicts"])
    with st.container(key="draft-actions"):
        if days:
            status = st.container()
            confirm_day, discard, confirm_all = st.columns(3)
            has_confirmed_days = show_day_confirmation(
                trip_id, draft, day, days, status, confirm_day
            )
            can_export = can_export or has_confirmed_days
        else:
            discard, confirm_all = st.columns(2)
    if discard.button("放弃草稿", width="stretch"):
        request("POST", f"/trips/{trip_id}/drafts/{draft_id}/discard")
        st.query_params.pop("draft", None)
        st.session_state[f"draft-dismissed:{trip_id}"] = True
        st.session_state["draft-discarded"] = True
        st.rerun()
    if confirm_all.button(
        "确认全部日程" if days else "确认草稿",
        disabled=blocked,
        type="primary",
        width="stretch",
    ):
        request("POST", f"/trips/{trip_id}/drafts/{draft_id}/confirm")
        st.session_state.pop(f"chat:{trip_id}", None)
        st.query_params.pop("draft", None)
        st.rerun()
    with st.container(horizontal=True, horizontal_alignment="right"):
        if can_refresh and st.button(
            "刷新路线", icon=":material/refresh:", type="primary", key=f"refresh-routes:{draft_id}"
        ):
            recalculate_draft(trip_id, draft_id)
        if st.button(
            "重新安排行程",
            icon=":material/autorenew:",
            key=f"recalculate:{draft_id}:{day}",
            help="重算当天。保留必去景点和返程期限，自动出行时可以比较驾车耗时。",
        ):
            recalculate_draft(trip_id, draft_id, day=day)
    show_draft_conversation(health, draft, day=day)
    if records is not None and workspace_data is not None:
        records(
            trip_id,
            result["trip"],
            workspace_data,
            day=day,
            version=draft["base_version"],
            draft_id=draft_id,
            downloads=downloads,
            can_export=can_export,
            weather=weather,
        )
    return day


def recalculate_draft(trip_id, draft_id, *, day=None):
    with st.spinner("正在重新安排当天行程…" if day else "正在补查待核验的路线…"):
        revised = request(
            "POST",
            f"/trips/{trip_id}/drafts/{draft_id}/refresh-routes",
            contract=Draft,
            timeout=LONG_OPERATION_TIMEOUT,
            **({"json": {"replan_day": day}} if day else {}),
        )
    if revised["status"] == "blocked":
        message = "已重新查询。请根据标记的冲突，在「对话调整」里修改安排。"
    elif revised["id"] == draft_id:
        message = "已重新核验，当前安排仍可使用。"
    else:
        message = "新安排可以查看和确认。"
    st.session_state[f"route-refresh:{revised['id']}"] = message
    select_draft(revised, revised=revised["id"] != draft_id)


def show_draft_conversation(health, draft, *, day=1):
    if not health["agent_enabled"]:
        return
    if (
        draft["base_version"]
        and not draft["result"]["schedule"]
        and not draft["result"]["trip"].get("additional_days")
    ):
        st.caption("助手会沿用这份草稿的安排，重新核验你要调整的时间。")
    with st.expander("对话调整", icon=":material/forum:"):
        chat_form(health, draft=draft, day=day)


def draft_change_rows(differences, day, trip):
    activities = {activity["id"]: activity for activity in trip["activities"]}
    groups = {}
    for diff in differences:
        before, after, reason = diff["before"], diff["after"], diff["reason"]
        prefix, separator, label = diff["label"].partition(" 天 · ")
        # Saved multi-day drafts used only the label to identify the day.
        numbered = separator and prefix.startswith("第 ") and prefix[2:].isdigit()
        changed_day = diff.get("day") or (int(prefix[2:]) if numbered else 1)
        if changed_day != day or before == after:
            continue
        label = label if numbered else diff["label"]
        activity_id = diff.get("activity_id")
        activity = activities.get(activity_id)
        if activity and before and after:
            suffix = f" · {activity['place']['name']}"
            if before.endswith(suffix) and after.endswith(suffix):
                before, after = before.removesuffix(suffix), after.removesuffix(suffix)
        key = (activity_id, None if activity_id else label)
        groups.setdefault(key, []).append(
            (
                label,
                before or ("未安排" if reason == "加入行程" else "未设置"),
                after or ("已取消" if reason == "按用户请求调整" else reason),
            )
        )

    rows = []
    for (activity_id, _), parts in groups.items():
        label, before, after = parts[0]
        if len(parts) > 1 and activity_id in activities:
            label = activities[activity_id]["title"]
            parts.sort(key=lambda part: part[0] != label)
            old, new = [], []
            for field, original, revised in parts:
                name = field.rsplit(" · ", 1)[-1]
                prefix = "" if field == label or name in {"停留时长", "出行方式"} else f"{name} "
                old.append(prefix + original)
                new.append(prefix + revised)
            before, after = " · ".join(old), " · ".join(new)
        rows.append({"调整项": label, "原安排": before, "新安排": after})
    return rows


def show_draft_changes(differences, day, trip):
    if rows := draft_change_rows(differences, day, trip):
        with st.expander(f"本次调整 · {len(rows)} 项", expanded=True):
            st.table(rows)


def update_position_form(trip_id, version, trip, *, day=1):
    key = f"position:{trip_id}:{version}:{day}"
    with st.expander("从当前位置继续", icon=":material/my_location:"):
        city = trip["city"]
        cities = {}
        for place in (trip["origin"], *(activity["place"] for activity in trip["activities"])):
            cities.setdefault(place["city"].removesuffix("市"), place["city"])
        cross_city = len(cities) > 1
        if cross_city:
            city = st.selectbox("当前位置所在城市", list(cities.values()), key=f"{key}:city")
        with st.form(f"{key}:search"):
            keyword = st.text_input("你现在在哪里？", placeholder="输入地标或详细地址")
            search = st.form_submit_button("搜索当前位置")
        results_key = f"{key}:results:{city}"
        if search:
            st.session_state[results_key] = []
            if keyword.strip():
                st.session_state[results_key] = request(
                    "GET", "/places", params={"query": keyword, "city": city}
                )
            if not st.session_state[results_key]:
                st.info(f"请试试更具体的{city}地标或地址。")
        matches = {place["id"]: place for place in st.session_state.get(results_key, [])}
        if not matches:
            return
        position = st.selectbox(
            "当前位置",
            list(matches),
            index=None,
            format_func=lambda identifier: place_name(matches[identifier]),
        )
        stops = {activity["id"]: activity["title"] for activity in trip["activities"]}
        next_stop = st.selectbox("下一站", list(stops), key=f"{key}:next", format_func=stops.get)
        if next_stop != next(iter(stops)):
            completed = list(stops.values())[: list(stops).index(next_stop)]
            st.caption(f"以下活动将标记为已完成 · {'、'.join(completed)}")
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        default_time = (
            now.time().replace(second=0, microsecond=0)
            if trip["date"] == now.date().isoformat()
            else time.fromisoformat(trip["departure"])
        )
        departure = st.time_input(
            "从这里出发的时间", value=default_time, step=60, key=f"{key}:time"
        )
        if st.button("重新安排行程", disabled=position is None, type="primary"):
            select_draft(
                request(
                    "POST",
                    f"/trips/{trip_id}/replan",
                    contract=Draft,
                    json={
                        "base_version": version,
                        "place_id": position,
                        "departure": departure.strftime("%H:%M"),
                        "next_activity_id": next_stop,
                        "day": day,
                        **({"city": city} if cross_city else {}),
                    },
                )
            )


@st.dialog("删除行程")
def confirm_trip_deletion(trip_id, title):
    st.write(f"删除「{title}」会一并清除草稿和历史版本，且无法恢复。")
    if st.button("确认删除", type="primary"):
        try:
            request("DELETE", f"/trips/{trip_id}")
        except ApiError as error:
            show_api_error(error)
        else:
            if st.query_params.get("trip") == trip_id:
                st.query_params.pop("trip", None)
                st.query_params.pop("draft", None)
            st.session_state["trip-deleted"] = True
            st.rerun()


def show_trip_sidebar(trips, active):
    with st.sidebar:
        st.html('<div class="trip-brand">我的旅程</div>')
        st.button(
            "新建行程",
            type="primary",
            icon=":material/add:",
            width="stretch",
            on_click=start_new_trip,
        )
        record, action = st.columns([4, 1], gap="small", vertical_alignment="center")
        if record.button("对话记录", icon=":material/forum:", width="stretch", disabled=not active):
            st.query_params.pop("trip", None)
            st.query_params.pop("draft", None)
            st.rerun()
        with action:
            planning_conversation_controls()
        st.toggle(
            "多智能体协作",
            key="use-team",
            help="先由研究助手核查资料，再交给规划助手排程。真实模式可能额外调用一次模型。",
        )
        if st.session_state.get("use-team") and (report := st.session_state.get("team-report")):
            st.caption(report)
        if trips:
            st.caption("行程记录")
        for trip_id, trip in trips.items():
            record, action = st.columns([4, 1], gap="small", vertical_alignment="center")
            title = trip["title"]
            if record.button(
                f"{title} · {'已确认' if trip['current_version'] else '草稿'}",
                key=f"open-trip:{trip_id}",
                help=title,
                wrap=True,
                icon=":material/map:" if trip["current_version"] else ":material/edit_note:",
                width="stretch",
                disabled=trip_id == active,
            ):
                st.query_params["trip"] = trip_id
                st.query_params.pop("draft", None)
                st.rerun()
            if action.button(
                "删除", key=f"delete-trip:{trip_id}", help=f"删除行程「{title}」", type="tertiary"
            ):
                confirm_trip_deletion(trip_id, title)


def main():
    st.set_page_config(page_title=APP_TITLE, page_icon=":material/explore:", layout="wide")
    requested = st.query_params.get("trip", "")
    st.html(page_styles(itinerary=bool(requested)))
    banner = st.container(key="trip-masthead" if requested else "trip-hero")
    with banner:
        st.title(APP_TITLE, anchor=False)
        if not requested:
            st.write("从一个想法出发，聊聊你想去的地方。")
    health = request("GET", "/health", contract=HealthStatus)
    if health["demo"] and health["agent_mode"] == "demo":
        st.info(
            "当前是离线演示，使用固定样例。关闭服务后示例行程会清空。"
        )
    trips = {trip["id"]: trip for trip in request("GET", "/trips", contract=list[TripSummary])}
    active = requested if requested in trips else ""
    if requested and not active:
        st.query_params.pop("trip", None)
        st.query_params.pop("draft", None)
        st.rerun()
    if st.session_state.pop("trip-deleted", False):
        st.toast("行程已删除")
    if st.session_state.pop("draft-discarded", False):
        st.toast("已放弃所选草稿")
    show_trip_sidebar(trips, active)
    if st.session_state.get("revision-draft") != st.query_params.get("draft"):
        st.session_state.pop("revision-draft", None)
    if not active:
        if health["agent_enabled"]:
            with st.container(key="trip-conversation"):
                chat_form(health)
        else:
            st.info("出行对话暂未启用，请检查千问配置。")
        return
    current = request("GET", f"/trips/{active}", contract=TripState)
    all_drafts = request("GET", f"/trips/{active}/drafts", contract=list[Draft])
    drafts = [
        draft
        for draft in all_drafts
        if draft["base_version"] == current["version"] and draft["status"] in DRAFT_STATES
    ]
    snapshot = current["snapshot"]
    banner.header(trips[active]["title"], anchor=False)
    selected_draft = next(
        (draft for draft in drafts if draft["id"] == st.query_params.get("draft")), None
    )
    dismissed = f"draft-dismissed:{active}"
    if selected_draft:
        st.session_state.pop(dismissed, None)
    elif drafts and snapshot is None and not st.session_state.get(dismissed):
        selected_draft = drafts[0]
    workspace = optional_module("ui_workspace") if health.get("workspace_enabled") else None
    workspace_data = None
    if workspace is not None and (selected_draft or snapshot):
        try:
            workspace_data = TripWorkspace.model_validate(
                request("GET", f"/trips/{active}/workspace", contract=TripWorkspace)
            )
        except ApiError:
            pass
    if selected_draft:
        day = show_draft(
            health,
            active,
            drafts,
            workspace_data=workspace_data,
            records=workspace.show_day_records if workspace else None,
            can_export=snapshot is not None,
        )
        if snapshot:
            with st.expander("当前已确认行程", icon=":material/event_available:"):
                current_day = min(day, 1 + len(snapshot["trip"].get("additional_days", [])))
                trip, schedule = day_view(snapshot["trip"], snapshot["schedule"], current_day)
                show_schedule(
                    trip,
                    schedule,
                    f"confirmed:{active}:{current_day}",
                    include_weather=False,
                    workspace=workspace_data,
                )
        return
    if snapshot is None:
        if drafts:
            if st.button("查看剩余草稿"):
                select_draft(drafts[0], revised=False)
        else:
            st.info("这个行程还没有确认，也没有待处理的草稿。")
        return
    day = itinerary_day(snapshot["trip"], active)
    trip, schedule = day_view(snapshot["trip"], snapshot["schedule"], day)
    sightseeing, downloads = schedule_heading(
        "剩余行程" if trip.get("completed_activities") else "行程安排"
    )
    endpoint_buttons(trip_id=active, trip=trip, version=current["version"], day=day)
    weather = show_schedule(
        trip, schedule, f"confirmed:{active}:{day}", route_hint=True, workspace=workspace_data
    )
    with sightseeing:
        show_city_suggestions(
            f"{active}:{day}",
            trip,
            weather=weather,
            schedule=schedule,
            edit_path=draft_change_path(active),
            day=day,
            version=current["version"],
        )
    if drafts and st.button("查看待处理的草稿"):
        select_draft(drafts[0], revised=False)
    update_position_form(active, current["version"], trip, day=day)
    if health["agent_enabled"]:
        with st.expander("对话调整", icon=":material/forum:"):
            chat_form(health, active, day=day)
    if workspace is not None and workspace_data is not None:
        workspace.show_day_records(
            active,
            snapshot["trip"],
            workspace_data,
            day=day,
            version=current["version"],
            downloads=downloads,
            can_export=True,
            weather=weather,
        )
    versions = request("GET", f"/trips/{active}/versions")
    historical = [version for version in versions if version != current["version"]]
    if historical:
        show_history(
            active, historical, all_drafts, snapshot, day, health.get("day_approval_enabled")
        )


def local_stamp(value):
    return (
        datetime.fromisoformat(value)
        .astimezone(ZoneInfo("Asia/Shanghai"))
        .strftime("%m月%d日 %H:%M")
    )


def show_history(trip_id, versions, drafts, snapshot, day, day_approval):
    panel = st.expander(
        "历史版本", icon=":material/history:", key=f"history:{trip_id}", on_change="rerun"
    )
    if not panel.open:
        return
    saved = {d["confirmed_version"]: d for d in drafts if d["confirmed_version"]}

    def label(number):
        parts = ["首次确认" if number == 1 else f"第 {number} 次确认"]
        if draft := saved.get(number):
            trip = draft["result"]["trip"]
            if draft.get("created_at"):
                parts.append(f"{local_stamp(draft['created_at'])} 生成")
            parts.append(
                f"{trip['departure'][:5]} 出发，先去{trip['activities'][0]['place']['name']}"
            )
        return " · ".join(parts)

    with panel:
        target = st.selectbox("选择历史行程", versions, format_func=label)
        previous = Snapshot.model_validate(
            request("GET", f"/trips/{trip_id}/versions/{target}", contract=Snapshot)
        )
        current = Snapshot.model_validate(snapshot)
        old = previous.trip
        if previous.confirmed_at:
            st.caption(f"{local_stamp(previous.confirmed_at)} 确认保存")
        differences = describe_changes(old, old, previous.schedule, current)
        changes = [item.model_dump() for item in differences]
        changed = sorted({item.day or 1 for item in differences})
        selected = day if day in changed else next(iter(changed), min(day, old.day_count))
        if len(changed) > 1:
            selected = st.selectbox(
                "查看有变化的日期",
                changed,
                index=changed.index(selected),
                format_func=lambda value: f"第 {value} 天 · {old.for_day(value).date:%m月%d日}",
            )
        daily = old.for_day(selected)
        route = " → ".join([daily.origin.name, *(a.place.name for a in daily.activities)])
        st.text(f"{daily.date:%Y年%m月%d日} · {daily.departure:%H:%M} 出发\n{route}")
        rows = draft_change_rows(changes, selected, daily.model_dump())
        if rows:
            st.table(
                [
                    {"调整项": row["调整项"], "当前安排": row["原安排"], "历史安排": row["新安排"]}
                    for row in rows
                ]
            )
        else:
            st.caption("与当前行程相比，没有时间或地点等可显示的变化。")
        confirm = "确认全部日程" if day_approval else "确认草稿"
        st.caption(f"预览会生成一份完整行程草稿。点击「{confirm}」后，才会替换当前行程。")
        if st.button("预览恢复后的行程", icon=":material/restore:"):
            select_draft(
                request("POST", f"/trips/{trip_id}/versions/{target}/restore", contract=Draft)
            )


if __name__ == "__main__":
    try:
        main()
    except ApiError as error:
        show_api_error(error)
