"""Day-scoped reservation and expense actions for the optional workspace."""

from dataclasses import dataclass
from decimal import Decimal, DecimalException
from functools import partial
from hashlib import sha256
from uuid import uuid4

import streamlit as st
from pydantic import ValidationError

from trip_assistant.attractions import admission_policy, is_attraction
from trip_assistant.constraints import money_text
from trip_assistant.domain import (
    DOCX_MIME,
    ChecklistItem,
    Expense,
    PackingRequest,
    PackingReview,
    Reservation,
    StopReference,
    Trip,
    TripWorkspace,
    record_label,
)
from trip_assistant.ui_views import (
    ApiError,
    amap_detail_url,
    draft_change_path,
    request,
    request_draft_change,
    select_draft,
    show_api_error,
)


@dataclass(frozen=True)
class WorkspaceDay:
    trip_id: str
    workspace: TripWorkspace
    plan: Trip
    day: int
    version: int
    draft_id: str | None

    @property
    def trip(self) -> Trip:
        return self.plan.for_day(self.day)


def parse_cents(text: str) -> int:
    try:
        cents = Decimal(text.strip()) * 100
        if cents.is_finite() and cents == cents.to_integral_value() and 0 < cents <= 100_000_000:
            return int(cents)
    except DecimalException:
        pass
    raise ValueError("请输入大于零的金额，最多保留两位小数。")


def update_record(view, entry, *, delete=False, rerun=True):
    entries = [item for item in view.workspace.entries if item.id != entry.id]
    if not delete:
        entries.append(entry)
    workspace = view.workspace.model_copy(update={"entries": entries})
    request(
        "PUT",
        f"/trips/{view.trip_id}/workspace",
        contract=TripWorkspace,
        json=workspace.model_dump(mode="json"),
    )
    if rerun:
        st.rerun()


def record_dialog(view, kind, entry=None):
    title = ("编辑" if entry else "记录") + kind
    st.dialog(title)(record_form)(view, kind, entry)


def record_form(view, kind, entry):
    trip = view.trip
    booking = kind == "预约"
    st.caption(f"{trip.date:%m月%d日} · {trip.city}")
    activities = {
        (activity.id, activity.place.id): activity.title
        for activity in (*trip.activities, *trip.completed_activities)
    }
    existing = (entry.stop.activity_id, entry.stop.place_id) if entry and entry.stop else None
    if existing and existing not in activities:
        activities[existing] = "原地点已变更，保留旧记录"
    options = [*activities, None]
    with st.form(
        f"day-record:{view.trip_id}:{view.day}:{entry.id if entry else kind}", border=False
    ):
        selected = st.selectbox(
            "对应的行程地点",
            options,
            index=None if booking and not entry else options.index(existing),
            placeholder="选择当天的地点",
            format_func=lambda key: activities[key] if key else "不关联地点，仅作记录",
        )
        if booking:
            confirmed = st.checkbox("我已在官方渠道预约", entry.confirmed if entry else False)
            at = st.text_input(
                "最晚到场时间（可选）",
                entry.time.strftime("%H:%M") if entry and entry.time else "",
                placeholder="例如 13:30",
                help="按预约要求填写。已预约且选好地点后，可以用这个时间调整当天行程。",
            )
            url = st.text_input("预约链接（可选）", str(entry.url) if entry and entry.url else "")
        else:
            amount = st.text_input(
                "金额（元）",
                f"{entry.amount_cents // 100}.{entry.amount_cents % 100:02d}" if entry else "",
                placeholder="例如 38.50",
            )
            paid = st.checkbox("已支付", entry.paid if entry else False)
        title = st.text_input(
            "备注（未关联地点时必填）",
            entry.title if entry else "",
            max_chars=80,
            placeholder="例如 下午场门票" if booking else "例如 午餐、打车费",
        )
        if st.form_submit_button("保存" + kind, type="primary", width="stretch"):
            if not selected and not title.strip():
                st.error(
                    "请选择行程地点，或填写备注说明这笔费用。"
                    if not booking
                    else "请选择行程地点，或填写预约名称。"
                )
                return
            record = {
                "id": entry.id if entry else uuid4().hex,
                "title": title.strip() or activities[selected],
                "category": entry.category if entry else "other",
                "date": trip.date,
                "stop": StopReference(activity_id=selected[0], place_id=selected[1])
                if selected
                else None,
            }
            try:
                updated = (
                    Reservation(
                        **record,
                        time=at.replace("：", ":").strip() or None,
                        confirmed=confirmed,
                        url=url.strip() or None,
                    )
                    if booking
                    else Expense(**record, amount_cents=parse_cents(amount), paid=paid)
                )
                update_record(view, updated)
            except ApiError as error:
                show_api_error(error)
            except ValidationError as error:
                field = error.errors()[0]["loc"][0]
                st.error(
                    {
                        "time": "请按 24 小时制填写最晚到场时间，例如 13:30。",
                        "url": "请填写以 https:// 或 http:// 开头的预约链接，也可以留空。",
                    }.get(field, "请核对记录后再保存。")
                )
            except ValueError as error:
                st.error(str(error))
    if entry and entry in view.workspace.entries:
        with st.popover("删除这条记录"):
            st.caption("只删除记录，已生成的行程保持不变。")
            if st.button("确认删除记录"):
                try:
                    update_record(view, entry, delete=True)
                except ApiError as error:
                    show_api_error(error)


def record_changes(trip: Trip, workspace: TripWorkspace, expenses: list[Expense]) -> list[dict]:
    operations = []
    for activity in trip.activities:
        bookings = workspace.bookings_for(trip.date, activity.id, activity.place_id)
        booked = min((entry.time for entry in bookings if entry.time), default=None)
        existing = min(
            (value for value in (activity.fixed_start, activity.latest_arrival) if value),
            default=None,
        )
        if booked and (existing is None or booked < existing):
            operations.append(
                {
                    "type": "set_arrival_deadline",
                    "activity_id": activity.id,
                    "latest_arrival": booked.strftime("%H:%M"),
                }
            )
        cost = sum(
            entry.amount_cents for entry in expenses if entry.stop and entry.stop.matches(activity)
        )
        if cost and cost != activity.estimated_cost_cents:
            operations.append(
                {
                    "type": "set_activity_cost",
                    "activity_id": activity.id,
                    "estimated_cost_cents": cost,
                }
            )
    return operations


def day_tasks(trip, workspace):
    """Derive suggestions without saving anything until the user acts."""
    saved = {e.id: e for e in workspace.entries if getattr(e, "date", None) == trip.date}
    records = [e for e in saved.values() if isinstance(e, (Reservation, Expense))]
    tasks = [
        (e, None)
        for e in saved.values()
        if isinstance(e, ChecklistItem) and not e.id.startswith("auto-")
    ]
    for activity in trip.activities:
        place = activity.place
        stop = StopReference(activity_id=activity.id, place_id=place.id)
        token = stop.day_key(trip.date)
        linked = [item for item in records if item.stop == stop]
        policy = admission_policy(place)
        if not any(isinstance(e, Reservation) for e in linked):
            if policy and policy.requires_reservation:
                tasks.append(
                    (
                        Reservation(
                            id=f"booking-{token}",
                            date=trip.date,
                            title=place.name,
                            category="tickets",
                            stop=stop,
                            url=policy.booking_url,
                        ),
                        policy.booking_url or policy.source_url,
                    )
                )
            elif not policy and is_attraction(place):
                key = f"auto-check-{token}"
                item = saved.get(key) or ChecklistItem(
                    id=key, date=trip.date, title=f"核实{place.name[:65]}是否需要预约"
                )
                tasks.append((item, amap_detail_url(place)))
        if activity.estimated_cost_cents and not any(isinstance(e, Expense) for e in linked):
            tasks.append(
                (
                    Expense(
                        id=f"cost-{token}",
                        date=trip.date,
                        title=activity.title,
                        category="other",
                        stop=stop,
                        amount_cents=activity.estimated_cost_cents,
                    ),
                    None,
                )
            )
    for entry in records:
        url = None
        if isinstance(entry, Reservation):
            url = str(entry.url) if entry.url else None
            if entry.stop and not url:
                activity = next((a for a in trip.activities if entry.stop.matches(a)), None)
                policy = admission_policy(activity.place) if activity else None
                if policy:
                    url = policy.booking_url or policy.source_url
        tasks.append((entry, url))
    return tasks


STATUS_FIELDS = {"reservation": "confirmed", "expense": "paid", "checklist": "completed"}


def is_done(entry):
    return getattr(entry, STATUS_FIELDS[entry.kind])


def toggle_task(view, entry, key):
    updated = entry.model_copy(update={STATUS_FIELDS[entry.kind]: st.session_state[key]})
    try:
        update_record(view, updated, rerun=False)
    except ApiError as error:
        st.session_state["day-task-error"] = error
        st.session_state.pop(key, None)


def show_task(view, trip, entry, url, *, reason=None):
    done = is_done(entry)
    title = entry.title
    if isinstance(entry, (Reservation, Expense)) and entry.stop:
        station = next(
            (a for a in (*trip.activities, *trip.completed_activities) if entry.stop.matches(a)),
            None,
        )
        if not station:
            title += " · 原地点已变更"
        elif title not in (station.title, station.place.name):
            title += f" · {station.place.name}"
    if isinstance(entry, Reservation):
        title = ("已预约" if done else "完成预约") + f" · {title}"
        if entry.time:
            title += f" · 最晚 {entry.time:%H:%M} 到场"
    elif isinstance(entry, Expense):
        title = ("已支付" if done else "支付") + f" · {title} · {money_text(entry.amount_cents)}"
    category = record_label(entry)
    color = {"预约": "violet", "携带": "green", "提醒": "blue", "费用": "orange"}[category]
    label = f":{color}-badge[{category}] " + (f"**{title}** · {reason}" if reason else title)
    key = f"check:{view.trip_id}:{entry.id}:{view.workspace.revision}"
    with st.container(horizontal=True, vertical_alignment="center"):
        st.checkbox(
            label,
            value=done,
            key=key,
            on_change=toggle_task,
            args=(view, entry, key),
            width="stretch",
            wrap=True,
        )
        if url:
            link = (
                "查看详情"
                if isinstance(entry, ChecklistItem)
                else ("查看预约" if done else "去预约")
            )
            st.link_button(link, url, key=f"task-link:{entry.id}", type="tertiary")
        if isinstance(entry, ChecklistItem):
            if not entry.id.startswith("auto-") and st.button(
                "移除", key=f"task-delete:{entry.id}", type="tertiary"
            ):
                update_record(view, entry, delete=True)
        elif st.button(
            "编辑" if entry in view.workspace.entries else "补充详情",
            key=f"day-record-edit:{entry.id}",
            type="tertiary",
        ):
            record_dialog(view, "预约" if isinstance(entry, Reservation) else "费用", entry)


def add_task(view, trip):
    with st.expander("添加事项", icon=":material/add:", key="add-task"):
        with st.form(f"new-task:{view.trip_id}:{trip.date}", clear_on_submit=True, border=False):
            title = st.text_input("提醒自己", placeholder="例如 带上身份证", max_chars=80)
            if st.form_submit_button(
                "添加提醒", type="primary", icon=":material/notifications:", width="stretch"
            ):
                if title.strip():
                    update_record(
                        view, ChecklistItem(id=uuid4().hex, title=title.strip(), date=trip.date)
                    )
                else:
                    st.error("请先填写提醒内容。")
        with st.container(horizontal=True, wrap=False, gap="small"):
            if st.button("记录预约", icon=":material/confirmation_number:", width="stretch"):
                record_dialog(view, "预约")
            if st.button("记一笔费用", icon=":material/payments:", width="stretch"):
                record_dialog(view, "费用")


def show_record_changes(view, trip, operations):
    activities = {activity.id: activity for activity in trip.activities}
    changes = {}
    for operation in operations:
        activity = activities[operation["activity_id"]]
        if "latest_arrival" in operation:
            effect = f"最晚 {operation['latest_arrival']} 到场"
        else:
            estimate = activity.estimated_cost_cents
            old = money_text(estimate) if estimate is not None else "未填写"
            effect = f"预计费用 {old} → {money_text(operation['estimated_cost_cents'])}"
        changes.setdefault(activity.id, [activity.title]).append(effect)
    st.markdown("**新草稿将采用以下安排**")
    st.text("\n".join(" · ".join(parts) for parts in changes.values()))
    st.caption("保存记录不会改动行程，生成草稿后仍需确认。")
    if st.button("用以上记录生成当天草稿", key=f"day-record-apply:{view.trip_id}:{view.day}"):
        with st.spinner("正在核验当天安排…"):
            draft = request_draft_change(
                draft_change_path(view.trip_id, view.draft_id),
                operations,
                day=view.day,
                version=view.version,
            )
        st.session_state[f"focus-schedule-day:{view.trip_id}"] = view.day
        select_draft(draft)


@st.cache_data(ttl=1800, max_entries=128, show_spinner="正在结合行程和天气检查随身物品…")
def check_packing(trip_id, payload):
    result = request(
        "POST", f"/trips/{trip_id}/workspace/packing", json=payload, contract=PackingReview
    )
    return PackingReview.model_validate(result)


def packing_tasks(view, trip, weather):
    payload = PackingRequest(
        day=view.day, version=view.version, draft_id=view.draft_id, weather=weather
    ).model_dump(mode="json", exclude={"weather": {"reported_at"}})
    try:
        review = check_packing(view.trip_id, payload)
    except ApiError:
        st.caption("随身物品暂时无法检查，其他事项仍可使用。")
        return []

    saved = {
        entry.id: entry
        for entry in view.workspace.entries
        if isinstance(entry, ChecklistItem) and entry.date == trip.date
    }
    suggestions = []
    for item in review.items:
        if any(
            item.overlaps(entry.title)
            for entry in saved.values()
            if not entry.id.startswith("auto-")
        ):
            continue
        token = sha256(f"{trip.date}:{item.title}".encode()).hexdigest()[:24]
        key = f"auto-pack-{token}"
        entry = saved.get(key) or ChecklistItem(id=key, title=item.title, date=trip.date)
        suggestions.append((entry, item.reason))
    if not weather:
        st.caption("当天暂无可用预报，出发前请再核对天气。")
    if review.source == "fallback":
        st.caption("助手暂未完成检查，目前只显示能直接判断的物品。")
        st.button("重新检查随身物品", on_click=check_packing.clear, args=(view.trip_id, payload))
    return suggestions


def show_downloads(trip_id, can_export, has_records):
    if not (can_export or has_records):
        return
    base = f"/trips/{trip_id}/workspace/export"
    with st.popover("下载", icon=":material/download:", key="trip-download"):
        if can_export:
            st.caption("行程单仅含已确认的日期，适合转发。")
            st.download_button(
                "行程单 · Word",
                partial(request, "GET", f"{base}/docx", binary=True),
                file_name="已确认行程.docx",
                mime=DOCX_MIME,
                type="primary",
                width="stretch",
                on_click="ignore",
            )
        if has_records:
            name = "行程与个人记录" if can_export else "个人记录"
            st.download_button(
                f"{name} · Word",
                partial(
                    request, "GET", f"{base}/docx", params={"include_records": True}, binary=True
                ),
                file_name=f"{name}.docx",
                mime=DOCX_MIME,
                width="stretch",
                on_click="ignore",
            )
            st.caption("个人记录包含已保存的事项、预约、费用和历史备注。")
        if can_export:
            st.download_button(
                "导出已确认日历",
                partial(request, "GET", f"{base}/ics", binary=True),
                file_name="行程日历.ics",
                mime="text/calendar",
                width="stretch",
                on_click="ignore",
            )


def show_day_records(
    trip_id,
    plan,
    workspace,
    *,
    day,
    version,
    downloads,
    draft_id=None,
    can_export=False,
    weather=None,
):
    with downloads:
        show_downloads(trip_id, can_export, bool(workspace.entries))
    view = WorkspaceDay(trip_id, workspace, Trip.model_validate(plan), day, version, draft_id)
    trip = view.trip
    with st.expander(
        "当天注意事项", key="day-records", icon=":material/checklist:", on_change="rerun"
    ) as panel:
        tasks = day_tasks(trip, workspace)
        reasons = {}
        if panel.open:
            for item, reason in packing_tasks(view, trip, weather):
                tasks.append((item, None))
                reasons[item.id] = reason
        tasks.sort(key=lambda pair: is_done(pair[0]))
        expenses = [e for e, _ in tasks if isinstance(e, Expense)]
        if tasks:
            completed = sum(is_done(e) for e, _ in tasks)
            st.progress(completed / len(tasks), text=f"已完成 {completed}/{len(tasks)}")
        if error := st.session_state.pop("day-task-error", None):
            show_api_error(error)
        if expenses:
            paid = sum(item.amount_cents for item in expenses if item.paid)
            total = sum(item.amount_cents for item in expenses)
            st.caption(
                f"共 {money_text(total)} · 已付 {money_text(paid)} · 预计还需 {money_text(total - paid)}"
            )
        if any(isinstance(e, (Reservation, Expense)) for e, _ in tasks):
            st.caption("办完后打勾。勾选仅更新清单，不会代你预约或付款。")
        if not tasks:
            st.caption("可以添加提醒、预约或费用。")
        for entry, url in tasks:
            show_task(view, trip, entry, url, reason=reasons.get(entry.id))
        add_task(view, trip)
        if operations := record_changes(trip, workspace, expenses):
            show_record_changes(view, trip, operations)
