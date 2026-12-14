"""Read-only MCP stdio bridge to the running travel service."""

import logging
from datetime import date

import httpx
from mcp.server.fastmcp import FastMCP, Image

from .config import runtime_settings
from .domain import Adcode, Identifier, Mode, Name, RoutePreference
from .maps import MapScene


def server(client: httpx.Client):
    mcp = FastMCP("TravelAgent")

    def fetch(path, **params):
        try:
            response = client.get(path, params={k: v for k, v in params.items() if v is not None})
            return response.raise_for_status().json()
        except httpx.HTTPStatusError as exc:
            raise ValueError(f"查询未完成，行程服务返回 {exc.response.status_code}") from None
        except httpx.HTTPError:
            raise ValueError("行程服务暂时不可用，请检查本机服务。") from None

    @mcp.tool()
    def search_places(query: Name, city: Name):
        """在指定城市按名称搜索地点，返回可用于路线查询的 ID。"""
        return fetch("/places", query=query, city=city)

    @mcp.tool()
    def place_details(place_id: Identifier, city: Name):
        """核对地点所在城市并查询营业信息。"""
        return fetch(f"/places/{place_id}", city=city, business=True)

    @mcp.tool()
    def weather(city: Name, day: date, origin_id: Identifier, adcode: Adcode | None = None):
        """按出行日期查询天气。"""
        return fetch("/weather", city=city, day=day.isoformat(), origin_id=origin_id, adcode=adcode)

    @mcp.tool()
    def route(
        origin_id: Identifier,
        destination_id: Identifier,
        city: Name,
        mode: Mode,
        day: date | None = None,
        origin_city: Name | None = None,
        destination_city: Name | None = None,
        preference: RoutePreference | None = None,
    ):
        """查询指定交通方式的路线，跨城时补充城市与日期。"""
        return fetch(
            "/routes",
            origin_id=origin_id,
            destination_id=destination_id,
            city=city,
            mode=mode,
            day=day.isoformat() if day else None,
            origin_city=origin_city,
            destination_city=destination_city,
            preference=preference,
        )

    @mcp.tool()
    def static_map(scene: MapScene) -> Image:
        """通过行程服务生成点位与线路的静态地图，需要地图服务支持。"""
        response = client.post("/map/static", json=scene.model_dump(mode="json"))
        mime = response.headers.get("content-type", "").split(";")[0]
        if not response.is_success or mime not in {"image/png", "image/jpeg", "image/webp"}:
            raise ValueError("地图暂不可用，请检查地图配置。")
        return Image(data=response.content, format=mime.split("/")[1])

    return mcp


def main():
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with httpx.Client(base_url=runtime_settings().api_url, timeout=20, trust_env=False) as client:
        server(client).run(transport="stdio")


if __name__ == "__main__":
    main()
