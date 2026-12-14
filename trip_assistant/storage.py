from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    JSON,
    ForeignKey,
    String,
    create_engine,
    delete,
    event,
    literal,
    select,
    update,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

from .domain import (
    DayApproval,
    Draft,
    PlanningResult,
    Snapshot,
    ToolCall,
    TripError,
    TripSummary,
    TripWorkspace,
)
from .harness import draft_key


class Base(DeclarativeBase):
    pass


class TripRow(Base):
    __tablename__ = "trip"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str]
    current_version: Mapped[int] = mapped_column(default=0)


class VersionRow(Base):
    __tablename__ = "trip_version"
    trip_id: Mapped[str] = mapped_column(ForeignKey("trip.id"), primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)
    snapshot: Mapped[dict] = mapped_column(JSON)


class DraftRow(Base):
    __tablename__ = "trip_draft"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    trip_id: Mapped[str] = mapped_column(ForeignKey("trip.id"), index=True)
    base_version: Mapped[int]
    status: Mapped[str]
    result: Mapped[dict] = mapped_column(JSON)
    trace: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[str]
    confirmed_version: Mapped[int | None]


class ClarificationRow(Base):
    __tablename__ = "clarification"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    trip_id: Mapped[str] = mapped_column(ForeignKey("trip.id"), index=True)
    base_version: Mapped[int]
    messages: Mapped[list] = mapped_column(JSON)
    trace: Mapped[list] = mapped_column(JSON)


class CreationClarificationRow(Base):
    __tablename__ = "creation_clarification"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    city: Mapped[str]
    messages: Mapped[list] = mapped_column(JSON)
    trace: Mapped[list] = mapped_column(JSON)


class DayApprovalRow(Base):
    __tablename__ = "trip_day_approval"
    trip_id: Mapped[str] = mapped_column(ForeignKey("trip.id"), primary_key=True)
    day_date: Mapped[str] = mapped_column(primary_key=True)
    draft_id: Mapped[str] = mapped_column(ForeignKey("trip_draft.id"))
    confirmed_at: Mapped[str]
    snapshot: Mapped[dict] = mapped_column(JSON)


class WorkspaceRow(Base):
    __tablename__ = "trip_workspace"
    trip_id: Mapped[str] = mapped_column(ForeignKey("trip.id"), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)


class Repository:
    def __init__(self, database_url: str):
        options = (
            {"poolclass": StaticPool} if database_url in {"sqlite://", "sqlite:///:memory:"} else {}
        )
        self.engine = create_engine(
            database_url, connect_args={"check_same_thread": False}, **options
        )

        @event.listens_for(self.engine, "connect")
        def configure(connection, _):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def initialize(self) -> None:
        Base.metadata.create_all(self.engine)

    def close(self) -> None:
        self.engine.dispose()

    def list_trips(self) -> list[TripSummary]:
        with self.sessions() as session:
            return [
                TripSummary(id=row.id, title=row.title, current_version=row.current_version)
                for row in session.scalars(select(TripRow).order_by(TripRow.title, TripRow.id))
            ]

    def delete_trip(self, trip_id: str) -> None:
        with self.sessions.begin() as session:
            draft_scopes = select(literal("draft:") + DraftRow.id).where(
                DraftRow.trip_id == trip_id
            )
            session.execute(
                delete(CreationClarificationRow).where(
                    CreationClarificationRow.city.in_(draft_scopes)
                )
            )
            for row in (DayApprovalRow, WorkspaceRow, ClarificationRow, VersionRow, DraftRow):
                session.execute(delete(row).where(row.trip_id == trip_id))
            session.execute(delete(TripRow).where(TripRow.id == trip_id))

    @staticmethod
    def _require_trip_for_write(session: Session, trip_id: str) -> None:
        # Acquire the SQLite write lock before checking for a concurrent deletion.
        existing = session.execute(
            update(TripRow)
            .where(TripRow.id == trip_id)
            .values(current_version=TripRow.current_version)
        )
        if not existing.rowcount:
            raise TripError("trip_not_found", "找不到行程", 404)

    def current(self, trip_id: str) -> tuple[int, Snapshot | None]:
        with self.sessions() as session:
            trip = session.get(TripRow, trip_id)
            if trip is None:
                raise TripError("trip_not_found", "找不到行程", 404)
            version = (
                session.get(VersionRow, (trip_id, trip.current_version))
                if trip.current_version
                else None
            )
            return trip.current_version, Snapshot.model_validate(
                version.snapshot
            ) if version else None

    def versions(self, trip_id: str) -> list[int]:
        self.current(trip_id)
        with self.sessions() as session:
            query = select(VersionRow.number).where(VersionRow.trip_id == trip_id)
            return list(session.scalars(query.order_by(VersionRow.number.desc())))

    def version(self, trip_id: str, number: int) -> Snapshot:
        with self.sessions() as session:
            row = session.get(VersionRow, (trip_id, number))
            if row is None:
                raise TripError("version_not_found", "找不到该历史版本", 404)
            return Snapshot.model_validate(row.snapshot)

    def draft_for_task(self, key: str) -> Draft | None:
        with self.sessions() as session:
            row = session.get(DraftRow, key)
            return self._view(row) if row else None

    def save_draft(
        self, trip_id: str | None, base: int, result: PlanningResult, trace: list[ToolCall]
    ) -> Draft:
        with self.sessions.begin() as session:
            key = draft_key.get()
            if key and (existing := session.get(DraftRow, key)):
                return self._view(existing)
            if trip_id is None:
                trip_id = uuid4().hex
                session.add(TripRow(id=trip_id, title=result.trip.title, current_version=0))
                session.flush()
            else:
                self._require_trip_for_write(session, trip_id)
            row = DraftRow(
                id=key or uuid4().hex,
                trip_id=trip_id,
                base_version=base,
                status="pending" if result.schedule else "blocked",
                result=result.model_dump(mode="json"),
                trace=[call.model_dump(mode="json") for call in trace],
                created_at=datetime.now(UTC).isoformat(),
            )
            session.add(row)
            view = self._view(row)
        return view

    def drafts(self, trip_id: str) -> list[Draft]:
        self.current(trip_id)
        with self.sessions() as session:
            query = (
                select(DraftRow)
                .where(DraftRow.trip_id == trip_id)
                .order_by(DraftRow.created_at.desc())
            )
            return [self._view(row) for row in session.scalars(query)]

    def draft(self, trip_id: str, draft_id: str) -> Draft:
        with self.sessions() as session:
            row = session.get(DraftRow, draft_id)
            if row is None or row.trip_id != trip_id:
                raise TripError("draft_not_found", "找不到草稿", 404)
            return self._view(row)

    @staticmethod
    def _view(row: DraftRow) -> Draft:
        return Draft(
            id=row.id,
            trip_id=row.trip_id,
            base_version=row.base_version,
            status=row.status,
            result=PlanningResult.model_validate(row.result),
            trace=row.trace,
            confirmed_version=row.confirmed_version,
            created_at=row.created_at,
        )

    def confirm(self, trip_id: str, draft_id: str) -> Draft:
        with self.sessions.begin() as session:
            row = session.get(DraftRow, draft_id)
            if row is None or row.trip_id != trip_id:
                raise TripError("draft_not_found", "找不到草稿", 404)
            result = PlanningResult.model_validate(row.result)
            if row.status == "confirmed":
                return self._view(row)
            if row.status != "pending" or result.schedule is None:
                raise TripError("draft_not_confirmable", "草稿当前无法确认", 409)
            version = row.base_version + 1
            claimed = session.execute(
                update(DraftRow)
                .where(DraftRow.id == draft_id, DraftRow.status == "pending")
                .values(status="confirmed", confirmed_version=version)
            )
            if not claimed.rowcount:
                row = session.get(DraftRow, draft_id, populate_existing=True)
                if row is None:
                    raise TripError("draft_not_found", "找不到草稿", 404)
                if row.status == "confirmed":
                    return self._view(row)
                raise TripError("draft_not_confirmable", "草稿当前无法确认", 409)
            changed = session.execute(
                update(TripRow)
                .where(TripRow.id == trip_id, TripRow.current_version == row.base_version)
                .values(current_version=version, title=result.trip.title)
            )
            if not changed.rowcount:
                raise TripError("stale_draft", "行程版本已更新，请从当前版本重新生成草稿", 409)
            snapshot = Snapshot(
                trip=result.trip,
                schedule=result.schedule,
                confirmed_at=datetime.now(UTC).isoformat(),
            )
            session.add(
                VersionRow(
                    trip_id=trip_id, number=version, snapshot=snapshot.model_dump(mode="json")
                )
            )
            session.execute(delete(DayApprovalRow).where(DayApprovalRow.trip_id == trip_id))
            return self._view(row)

    def discard(self, trip_id: str, draft_id: str) -> None:
        with self.sessions.begin() as session:
            row = session.get(DraftRow, draft_id)
            if row is None or row.trip_id != trip_id:
                raise TripError("draft_not_found", "找不到草稿", 404)
            if row.status == "discarded":
                return
            changed = session.execute(
                update(DraftRow)
                .where(DraftRow.id == draft_id, DraftRow.status.in_(("pending", "blocked")))
                .values(status="discarded")
            )
            if not changed.rowcount:
                row = session.get(DraftRow, draft_id, populate_existing=True)
                if row is None:
                    raise TripError("draft_not_found", "找不到草稿", 404)
                if row.status != "discarded":
                    raise TripError("draft_not_discardable", "草稿已经确认", 409)

    def day_approvals(self, trip_id: str) -> list[DayApproval]:
        self.current(trip_id)
        with self.sessions() as session:
            rows = session.scalars(
                select(DayApprovalRow)
                .where(DayApprovalRow.trip_id == trip_id)
                .order_by(DayApprovalRow.day_date)
            )
            return [
                DayApproval(
                    snapshot=row.snapshot, draft_id=row.draft_id, confirmed_at=row.confirmed_at
                )
                for row in rows
            ]

    def approve_day(self, trip_id: str, draft_id: str, snapshot: Snapshot) -> DayApproval:
        with self.sessions.begin() as session:
            self._require_trip_for_write(session, trip_id)
            trip = session.get(TripRow, trip_id)
            draft = session.get(DraftRow, draft_id)
            if draft is None or draft.trip_id != trip_id:
                raise TripError("draft_not_found", "找不到草稿", 404)
            if (
                draft.status not in {"pending", "blocked"}
                or draft.base_version != trip.current_version
            ):
                raise TripError("stale_draft", "请从当前草稿确认当天安排", 409)
            day = snapshot.trip.date.isoformat()
            row = session.get(DayApprovalRow, (trip_id, day))
            data = snapshot.model_dump(mode="json")
            if row is None or row.snapshot != data:
                row = session.merge(
                    DayApprovalRow(
                        trip_id=trip_id,
                        day_date=day,
                        draft_id=draft_id,
                        confirmed_at=datetime.now(UTC).isoformat(),
                        snapshot=data,
                    )
                )
            return DayApproval(
                snapshot=snapshot, draft_id=row.draft_id, confirmed_at=row.confirmed_at
            )

    def workspace(self, trip_id: str) -> TripWorkspace:
        self.current(trip_id)
        with self.sessions() as session:
            row = session.get(WorkspaceRow, trip_id)
            return TripWorkspace.model_validate(row.data) if row else TripWorkspace()

    def save_workspace(self, trip_id: str, workspace: TripWorkspace) -> TripWorkspace:
        with self.sessions.begin() as session:
            self._require_trip_for_write(session, trip_id)
            row = session.get(WorkspaceRow, trip_id)
            revision = row.data["revision"] if row else 0
            if workspace.revision != revision:
                raise TripError("workspace_changed", "工作台已更新，请刷新页面后重试", 409)
            updated = workspace.model_copy(update={"revision": revision + 1})
            session.merge(WorkspaceRow(trip_id=trip_id, data=updated.model_dump(mode="json")))
            return updated

    def save_clarification(
        self, trip_id: str, base: int, messages: list[dict], trace: list[ToolCall]
    ) -> str:
        identifier = uuid4().hex
        with self.sessions.begin() as session:
            self._require_trip_for_write(session, trip_id)
            session.add(
                ClarificationRow(
                    id=identifier,
                    trip_id=trip_id,
                    base_version=base,
                    messages=messages,
                    trace=[call.model_dump(mode="json") for call in trace],
                )
            )
        return identifier

    def clarification(
        self, trip_id: str, base: int, identifier: str
    ) -> tuple[list[dict], list[ToolCall]]:
        with self.sessions() as session:
            row = session.get(ClarificationRow, identifier)
            if row is None or row.trip_id != trip_id:
                raise TripError("clarification_not_found", "找不到上一轮追问", 404)
            if row.base_version != base:
                raise TripError(
                    "stale_clarification", "行程版本已更新，请重新说明要调整的内容", 409
                )
            return row.messages, [ToolCall.model_validate(call) for call in row.trace]

    def save_creation_clarification(
        self,
        city: str,
        messages: list[dict],
        trace: list[ToolCall],
        *,
        previous_id: str | None = None,
    ) -> str:
        identifier = uuid4().hex
        with self.sessions.begin() as session:
            if previous_id is not None:
                # Serialize a continuation with deletion before writing a new snapshot.
                previous = session.execute(
                    update(CreationClarificationRow)
                    .where(
                        CreationClarificationRow.id == previous_id,
                        CreationClarificationRow.city == city,
                    )
                    .values(city=city)
                )
                if not previous.rowcount:
                    raise TripError("clarification_not_found", "找不到当前城市的上一轮追问", 404)
            if city.startswith("draft:"):
                existing = session.execute(
                    update(DraftRow)
                    .where(DraftRow.id == city.removeprefix("draft:"))
                    .values(status=DraftRow.status)
                )
                if not existing.rowcount:
                    raise TripError("draft_not_found", "找不到草稿", 404)
            session.add(
                CreationClarificationRow(
                    id=identifier,
                    city=city,
                    messages=messages,
                    trace=[call.model_dump(mode="json") for call in trace],
                )
            )
        return identifier

    def creation_clarification(
        self, city: str, identifier: str
    ) -> tuple[list[dict], list[ToolCall]]:
        with self.sessions() as session:
            row = session.get(CreationClarificationRow, identifier)
            if row is None or row.city != city:
                raise TripError("clarification_not_found", "找不到当前城市的上一轮追问", 404)
            return row.messages, [ToolCall.model_validate(call) for call in row.trace]

    def clear_planning_conversations(self) -> None:
        with self.sessions.begin() as session:
            session.execute(
                delete(CreationClarificationRow).where(CreationClarificationRow.city == "")
            )
