import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import date
from importlib.metadata import version as distribution_version
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import APP_TITLE, optional_module
from .agent import ChatModel, TripAgent, configured_model
from .config import Settings, runtime_settings
from .demo import DemoChat, DemoMap, sample_trip
from .domain import (
    Adcode,
    Adjustment,
    AttractionCategory,
    Changes,
    ChatResult,
    Creation,
    DayApproval,
    DayApprovalStatus,
    DayApprovalStore,
    Draft,
    DraftRefresh,
    Forecast,
    HealthStatus,
    Identifier,
    Mode,
    Name,
    Place,
    PositionUpdate,
    Route,
    RouteModeUpdate,
    RoutePreference,
    Snapshot,
    TripError,
    TripInput,
    TripState,
    TripStore,
    TripSummary,
    WorkspaceStore,
)
from .harness import tracer
from .maps import (
    Amap,
    AttractionProvider,
    MapProvider,
    MapScene,
    PlaceBusinessProvider,
    StaticMapProvider,
    TravelData,
    WeatherProvider,
    static_map_params,
)
from .planning import TripService
from .scheduling import Scheduler, plan
from .storage import Repository
from .tasks import router as task_routes


def log_planning(request: Request, result: Draft | ChatResult) -> Draft | ChatResult:
    draft = result if isinstance(result, Draft) else result.draft
    outcome = "draft" if isinstance(result, Draft) else result.status
    conflicts = sorted({issue.code for issue in draft.result.conflicts}) if draft else []
    failures = Counter(
        f"{call.name}:{call.result.get('code', 'failed')}"
        for call in result.trace
        if not call.ok and isinstance(call.result, dict)
    )
    request.app.state.local_log.log(
        logging.WARNING if conflicts else logging.INFO,
        "%s planning_result=%s draft_status=%s trip_id=%s draft_id=%s days=%s conflicts=%s trace_failures=%s",
        request.state.request_id,
        outcome,
        draft.status if draft else "-",
        draft.trip_id if draft else "-",
        draft.id if draft else "-",
        draft.result.trip.day_count if draft else "-",
        ",".join(conflicts) or "-",
        ",".join(f"{failure}:{count}" for failure, count in sorted(failures.items())) or "-",
    )
    if isinstance(result, ChatResult) and result.context is not None:
        context = result.context
        request.app.state.local_log.info(
            "%s context_messages=%d/%d context_characters=%d",
            request.state.request_id,
            context.included_messages,
            context.history_messages,
            context.included_characters,
        )
    return result


def create_app(
    settings: Settings | None = None,
    provider: MapProvider | None = None,
    model: ChatModel | None = None,
    *,
    attraction_provider: AttractionProvider | None = None,
    weather_provider: WeatherProvider | None = None,
    scheduler: Scheduler = plan,
    repository_factory: Callable[[str], TripStore] = Repository,
) -> FastAPI:
    config = settings or runtime_settings()
    workspace = optional_module("workspace") if config.workspace_enabled else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config.log_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        log = logging.Logger("trip_assistant.api", logging.INFO)
        handler = RotatingFileHandler(
            config.log_file, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        app.state.local_log = log
        tracing = tracer(config)
        repository: TripStore | None = None
        try:
            repository = repository_factory(config.database_url)
            repository.initialize()
            with (
                httpx.Client(timeout=httpx.Timeout(5, connect=3)) as map_client,
                httpx.Client(
                    timeout=httpx.Timeout(40, connect=5),
                    trust_env=config.llm_provider != "qwen" or config.qwen_trust_env,
                ) as model_client,
            ):
                maps = (
                    provider
                    if provider is not None
                    else (
                        Amap(config.amap_api_key.get_secret_value(), map_client)
                        if config.map_provider == "amap"
                        else DemoMap()
                    )
                )
                demo = isinstance(maps, DemoMap)
                chat_model = model if model is not None else configured_model(config, model_client)
                if chat_model is None and demo:
                    chat_model = DemoChat()
                app.state.agent_mode = (
                    "demo"
                    if isinstance(chat_model, DemoChat)
                    else ("model" if chat_model else "disabled")
                )
                app.state.service = TripService(
                    repository,
                    TravelData(maps, attractions=attraction_provider, weather=weather_provider),
                    TripAgent(
                        chat_model,
                        scheduler,
                        token_budget=config.token_budget,
                        tracer=tracing,
                        settings=config,
                    )
                    if chat_model is not None
                    else None,
                    scheduler=scheduler,
                )
                app.state.demo = demo
                app.state.settings = config
                app.state.map_client = map_client
                log.info("startup map=%s agent=%s", maps.name, app.state.agent_mode)
                yield
        finally:
            if repository is not None:
                repository.close()
            if tracing:
                tracing.flush()
            log.removeHandler(handler)
            handler.close()

    app = FastAPI(
        title=APP_TITLE, version=distribution_version("personal-trip-assistant"), lifespan=lifespan
    )

    def service(request: Request) -> TripService:
        return request.app.state.service

    app.include_router(task_routes)
    if workspace is not None:
        app.include_router(workspace.workspace_routes(service, log_planning))

    @app.middleware("http")
    async def log_request(request: Request, call_next):
        request.state.request_id = uuid4().hex[:12]
        started = monotonic()
        log = request.app.state.local_log
        try:
            response = await call_next(request)
        except Exception:
            log.exception("%s %s %s", request.state.request_id, request.method, request.url.path)
            raise
        log.info(
            "%s %s %s %s %.0fms",
            request.state.request_id,
            request.method,
            request.url.path,
            response.status_code,
            (monotonic() - started) * 1000,
        )
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    @app.exception_handler(TripError)
    async def trip_error(request: Request, error: TripError):
        request_id = request.state.request_id
        trace = [call.model_dump(mode="json") for call in error.trace]
        tools = ",".join(f"{call.name}:{'ok' if call.ok else 'error'}" for call in error.trace)
        request.app.state.local_log.warning(
            "%s code=%s message=%r tools=%s", request_id, error.code, str(error), tools
        )
        detail = {"code": error.code, "message": str(error), "request_id": request_id}
        if trace:
            detail["trace"] = trace
        return JSONResponse(status_code=error.status, content={"detail": detail})

    @app.get("/health", response_model=HealthStatus)
    def health(request: Request, svc: TripService = Depends(service)):
        return {
            "status": "ok",
            "map_provider": svc.travel_data.provider.name,
            "demo": request.app.state.demo,
            "agent_enabled": svc.agent is not None,
            "agent_mode": request.app.state.agent_mode,
            "day_approval_enabled": isinstance(svc.repository, DayApprovalStore),
            "workspace_enabled": workspace is not None
            and isinstance(svc.repository, WorkspaceStore),
            "interactive_map": bool(
                request.app.state.settings.amap_js_key
                and request.app.state.settings.amap_js_security_code
            ),
        }

    @app.get("/map/view", response_class=HTMLResponse, include_in_schema=False)
    def map_view(request: Request):
        config = request.app.state.settings
        key = (
            config.amap_js_key.get_secret_value()
            if config.amap_js_key and config.amap_js_security_code
            else ""
        )
        template = Path(__file__).with_name("map_view.html").read_text(encoding="utf-8")
        return HTMLResponse(
            template.replace("__AMAP_JS_KEY__", json.dumps(key).replace("<", "\\u003c"))
        )

    @app.post("/map/static", response_class=Response)
    def map_static(scene: MapScene, svc: TripService = Depends(service)):
        maps = svc.travel_data.provider
        if not isinstance(maps, StaticMapProvider):
            raise TripError("map_image_unconfigured", "高德地图预览需要 Web 服务 Key", 503)
        body, media_type = maps.static_map(static_map_params(scene))
        return Response(body, media_type=media_type, headers={"Cache-Control": "private, no-store"})

    @app.get("/_AMapService/{service_path:path}", include_in_schema=False)
    def amap_js_service(service_path: str, request: Request):
        config = request.app.state.settings
        if not config.amap_js_key or not config.amap_js_security_code:
            raise TripError(
                "map_js_unconfigured", "交互地图需要配置高德 Web 端 Key 和安全密钥", 503
            )
        if not re.fullmatch(r"v[3456]/[A-Za-z0-9_/-]+", service_path):
            raise TripError("map_js_invalid_path", "无效的地图服务路径", 404)
        host = "webapi.amap.com" if service_path == "v4/map/styles" else "restapi.amap.com"
        params = [
            (name, value)
            for name, value in request.query_params.multi_items()
            if name.lower() not in {"key", "jscode"}
        ]
        params.extend(
            (
                ("key", config.amap_js_key.get_secret_value()),
                ("jscode", config.amap_js_security_code.get_secret_value()),
            )
        )
        try:
            result = request.app.state.map_client.get(
                f"https://{host}/{service_path}", params=params
            )
        except httpx.HTTPError as error:
            raise TripError("map_js_unavailable", "高德交互地图服务暂时不可用", 502) from error
        if 300 <= result.status_code < 400:
            raise TripError("map_js_unavailable", "高德交互地图服务返回了重定向", 502)
        media_type = result.headers.get("content-type", "application/json")
        return Response(result.content, status_code=result.status_code, media_type=media_type)

    @app.get("/demo", response_model=TripInput)
    def example(request: Request):
        if not request.app.state.demo:
            raise TripError("demo_disabled", "当前配置使用真实地图，请创建实际城市行程", 404)
        return sample_trip()

    @app.get("/places", response_model=list[Place])
    def search(
        query: Name = Query(), city: Name | None = None, svc: TripService = Depends(service)
    ):
        if city:
            return svc.travel_data.session(city).search(query)
        return svc.travel_data.provider.search(query, "")

    @app.get("/places/recommendations", response_model=list[Place])
    def recommendations(
        city: Name = Query(),
        category: AttractionCategory = "all",
        limit: int = Query(default=6, ge=1, le=16),
        svc: TripService = Depends(service),
    ):
        return svc.travel_data.session(city).recommendations(category, limit=limit).places

    @app.get("/weather", response_model=Forecast | None)
    def weather(
        city: Name,
        day: date,
        origin_id: Identifier,
        adcode: Adcode | None = None,
        svc: TripService = Depends(service),
    ):
        return svc.travel_data.weather.forecast(city, day, origin_id, adcode)

    @app.get("/places/{place_id}", response_model=Place)
    def place(
        place_id: Identifier,
        request: Request,
        city: Name = Query(),
        business: bool = False,
        svc: TripService = Depends(service),
    ):
        maps = svc.travel_data.provider
        if business and isinstance(maps, PlaceBusinessProvider):
            try:
                details = maps.place_with_business(place_id)
            except TripError as error:
                request.app.state.local_log.info(
                    "%s place_business_fallback=%s", request.state.request_id, error.code
                )
            else:
                if not maps.matches_city(details, city):
                    raise TripError(
                        "outside_city", f"{details.name} 位于 {details.city}，超出当前行程城市"
                    )
                return details
        return svc.travel_data.session(city).place(place_id)

    @app.get("/routes", response_model=Route)
    def route(
        origin_id: Identifier = Query(),
        destination_id: Identifier = Query(),
        city: Name = Query(),
        mode: Mode = "walking",
        preference: RoutePreference | None = None,
        origin_city: Name | None = None,
        destination_city: Name | None = None,
        day: date | None = None,
        svc: TripService = Depends(service),
    ):
        maps = svc.travel_data.session(city)
        return maps.route(
            maps.place(origin_id, city=origin_city),
            maps.place(destination_id, city=destination_city),
            mode,
            preference,
            day=day,
        )

    @app.get("/trips", response_model=list[TripSummary])
    def list_trips(svc: TripService = Depends(service)):
        return svc.repository.list_trips()

    @app.post("/trips", response_model=Draft, status_code=201)
    def create(data: TripInput, request: Request, svc: TripService = Depends(service)):
        return log_planning(request, svc.create(data))

    @app.post("/trips/plan", response_model=ChatResult)
    def chat_create(data: Creation, request: Request, svc: TripService = Depends(service)):
        return log_planning(request, svc.create_in_chat(data))

    @app.get("/trips/plan/history/{clarification_id}", response_model=ChatResult)
    def creation_history(clarification_id: Identifier, svc: TripService = Depends(service)):
        return svc.creation_history(clarification_id)

    @app.delete("/trips/plan/history", status_code=204)
    def clear_planning_conversations(svc: TripService = Depends(service)):
        svc.repository.clear_planning_conversations()

    @app.put("/trips/{trip_id}/initial-draft", response_model=Draft, status_code=201)
    def revise_initial(
        trip_id: Identifier, data: TripInput, request: Request, svc: TripService = Depends(service)
    ):
        return log_planning(request, svc.create(data, trip_id))

    @app.get("/trips/{trip_id}", response_model=TripState)
    def current(trip_id: Identifier, svc: TripService = Depends(service)) -> TripState:
        version, snapshot = svc.repository.current(trip_id)
        return TripState(id=trip_id, version=version, snapshot=snapshot)

    @app.delete("/trips/{trip_id}", status_code=204)
    def delete_trip(trip_id: Identifier, svc: TripService = Depends(service)):
        svc.repository.delete_trip(trip_id)

    @app.get("/trips/{trip_id}/candidates")
    def candidates(
        trip_id: Identifier,
        day: int = 1,
        draft_id: Identifier | None = None,
        svc: TripService = Depends(service),
    ):
        return svc.candidates(trip_id, day, draft_id)

    @app.get("/trips/{trip_id}/drafts", response_model=list[Draft])
    def drafts(trip_id: Identifier, svc: TripService = Depends(service)):
        return svc.drafts(trip_id)

    @app.post("/trips/{trip_id}/drafts", response_model=Draft, status_code=201)
    def changes(
        trip_id: Identifier, data: Changes, request: Request, svc: TripService = Depends(service)
    ):
        return log_planning(request, svc.change(trip_id, data))

    @app.post("/trips/{trip_id}/drafts/{draft_id}/changes", response_model=Draft, status_code=201)
    def draft_changes(
        trip_id: Identifier,
        draft_id: Identifier,
        data: Changes,
        request: Request,
        svc: TripService = Depends(service),
    ):
        return log_planning(request, svc.change_draft(trip_id, draft_id, data))

    @app.post("/trips/{trip_id}/adjust", response_model=ChatResult)
    def adjust(
        trip_id: Identifier, data: Adjustment, request: Request, svc: TripService = Depends(service)
    ):
        return log_planning(request, svc.adjust(trip_id, data))

    @app.post("/trips/{trip_id}/drafts/{draft_id}/revise", response_model=ChatResult)
    def revise_draft(
        trip_id: Identifier,
        draft_id: Identifier,
        data: Adjustment,
        request: Request,
        svc: TripService = Depends(service),
    ):
        return log_planning(request, svc.revise_in_chat(trip_id, draft_id, data))

    @app.post("/trips/{trip_id}/replan", response_model=Draft, status_code=201)
    def replan(
        trip_id: Identifier,
        data: PositionUpdate,
        request: Request,
        svc: TripService = Depends(service),
    ):
        return log_planning(request, svc.replan(trip_id, data))

    @app.post("/trips/{trip_id}/route-mode", response_model=Draft, status_code=201)
    def change_route_mode(
        trip_id: Identifier,
        data: RouteModeUpdate,
        request: Request,
        svc: TripService = Depends(service),
    ):
        return log_planning(request, svc.change_route_mode(trip_id, data))

    @app.post("/trips/{trip_id}/drafts/{draft_id}/confirm", response_model=Draft)
    def confirm(trip_id: Identifier, draft_id: Identifier, svc: TripService = Depends(service)):
        return svc.repository.confirm(trip_id, draft_id)

    @app.get("/trips/{trip_id}/drafts/{draft_id}/days", response_model=list[DayApprovalStatus])
    def draft_days(trip_id: Identifier, draft_id: Identifier, svc: TripService = Depends(service)):
        return svc.day_status(trip_id, draft_id)

    @app.post("/trips/{trip_id}/drafts/{draft_id}/days/{day}/confirm", response_model=DayApproval)
    def confirm_day(
        trip_id: Identifier, draft_id: Identifier, day: int, svc: TripService = Depends(service)
    ):
        return svc.approve_day(trip_id, draft_id, day)

    @app.get("/trips/{trip_id}/confirmed-days", response_model=list[Snapshot])
    def saved_days(trip_id: Identifier, svc: TripService = Depends(service)):
        return svc.confirmed_days(trip_id)

    @app.post(
        "/trips/{trip_id}/drafts/{draft_id}/refresh-routes",
        response_model=Draft,
        status_code=201,
        responses={200: {"model": Draft, "description": "Route check completed with no changes"}},
    )
    def refresh_routes(
        trip_id: Identifier,
        draft_id: Identifier,
        request: Request,
        response: Response,
        svc: TripService = Depends(service),
        data: DraftRefresh | None = None,
    ):
        refreshed = svc.refresh_routes(trip_id, draft_id, data or DraftRefresh())
        if refreshed.id == draft_id:
            response.status_code = 200
        return log_planning(request, refreshed)

    @app.post("/trips/{trip_id}/drafts/{draft_id}/discard", status_code=204)
    def discard(trip_id: Identifier, draft_id: Identifier, svc: TripService = Depends(service)):
        svc.repository.discard(trip_id, draft_id)

    @app.get("/trips/{trip_id}/versions", response_model=list[int])
    def versions(trip_id: Identifier, svc: TripService = Depends(service)):
        return svc.repository.versions(trip_id)

    @app.get("/trips/{trip_id}/versions/{version}", response_model=Snapshot)
    def version_view(trip_id: Identifier, version: int, svc: TripService = Depends(service)):
        return svc.repository.version(trip_id, version)

    @app.post("/trips/{trip_id}/versions/{version}/restore", response_model=Draft, status_code=201)
    def restore(
        trip_id: Identifier, version: int, request: Request, svc: TripService = Depends(service)
    ):
        return log_planning(request, svc.restore(trip_id, version))

    return app


app = create_app()


def create_demo_app() -> FastAPI:
    settings = Settings(
        _env_file=None,
        map_provider="demo",
        database_url="sqlite://",
        log_file=Path("logs/demo-api.log"),
    )
    return create_app(settings, provider=DemoMap(), model=DemoChat())
