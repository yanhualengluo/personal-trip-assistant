"""Attraction classification, admission policies, and recommendations."""

from dataclasses import dataclass
from math import asin, cos, inf, radians, sin, sqrt

from .domain import Forecast, Place

# Admission and attraction names


@dataclass(frozen=True)
class AdmissionPolicy:
    requires_reservation: bool
    note: str
    source_url: str
    booking_url: str | None = None


# Pair exact POI names with their cities so similarly named places do not share a policy.
ADMISSION_POLICIES = {
    ("北京", "故宫博物院"): AdmissionPolicy(
        True,
        "需实名提前订票。参观前第 7 天 20:00 开售，个人可在官方订票页扫码，参观从午门入院。",
        "https://www.dpm.org.cn/subject_booking/index.html",
        "https://ticket.dpm.org.cn/",
    ),
    ("北京", "中国国家博物馆"): AdmissionPolicy(
        True,
        "免费参观，需实名预约。最多提前 7 天预约，每天 17:00 放票，个人可在官方预约页扫码。",
        "https://www.chnmuseum.cn/zx/gbxw/202609/t20260923_282658.shtml",
        "https://pcticket.chnmuseum.cn/",
    ),
    ("北京", "天安门广场"): AdmissionPolicy(
        True,
        "免费参观，通常须提前 1–7 天通过官方平台实名预约。",
        "https://tamgw.beijing.gov.cn/zhengwugongkai/tzgg/202609/t20260924_4880476.html",
        "https://yuyue2026.tamgw.beijing.gov.cn/web/index.html#/index",
    ),
    ("北京", "北京奥林匹克公园"): AdmissionPolicy(
        False,
        "公园公共区域免费开放。园内单独运营的场馆请查看各馆须知。",
        "https://www.beijing.gov.cn/fuwu/bmfw/sy/jrts/202512/t20251202_4315958.html",
    ),
    ("上海", "上海博物馆东馆"): AdmissionPolicy(
        False,
        "普通散客参观可凭有效证件入馆。数字馆、古代文明探索宫等专项参观请按馆方指引预约。",
        "https://reservation.shanghaimuseum.net/",
    ),
    ("杭州", "灵隐飞来峰景区"): AdmissionPolicy(
        True,
        "请通过微信或支付宝搜索「杭州灵隐飞来峰」官方小程序，按公布的时段预约入园。",
        "https://credit.hangzhou.gov.cn/col/col1229634862/art/2026/art_06ae9a789be74a728c4d3ab85495d57d.html",
    ),
    ("西安", "秦始皇帝陵博物院"): AdmissionPolicy(
        True,
        "实行实名分时预约购票，请按所选时段入园，并携带预订时使用的有效证件。",
        "https://www.bmy.com.cn/guide/",
        "https://bmy.albatrip.cn/pc/index.html?orgId=382e8c2221654eaa965cafaaabe3cd88",
    ),
    ("成都", "成都大熊猫繁育研究基地"): AdmissionPolicy(
        True,
        "通常需要实名预约。可通过基地官方微信公众号或小程序购票，免预约人群请看票务须知。",
        "https://www.panda.org.cn/cn/service/ticket/",
    ),
    ("苏州", "拙政园"): AdmissionPolicy(
        True,
        "实行实名分时预约购票，可在「苏州园林旅游」官方渠道选择参观时段。",
        "https://www.suzhou.gov.cn/szsrmzf/zfzb/202602/0922ee651b354608b175f451211683d2.shtml",
    ),
    ("南京", "中山陵"): AdmissionPolicy(
        True,
        "参观中山陵需预约。官方导览页提供钟山风景区小程序入口。",
        "https://zschina.nanjing.gov.cn/lyzx/202506/t20250623_5591074.html",
        "https://zschina.nanjing.gov.cn/zszx/dtxx/202506/t20250626_5593899.html",
    ),
}
ATTRACTION_ALIASES = {
    "北京": {
        "故宫": "故宫博物院",
        "奥林匹克公园": "北京奥林匹克公园",
        "北京奥林匹克公园景区": "北京奥林匹克公园",
        "天坛公园景区": "天坛公园",
        "恭王府景区": "恭王府",
        "圆明园遗址公园景区": "圆明园遗址公园",
        "颐和园景区": "颐和园",
        "慕田峪长城景区": "慕田峪长城",
        "八达岭长城景区": "八达岭长城",
    },
    "上海": {
        "上海博物馆(东馆)": "上海博物馆东馆",
        "上海博物馆（东馆）": "上海博物馆东馆",
        "东方明珠电视塔": "东方明珠广播电视塔",
    },
    "杭州": {
        "灵隐飞来峰": "灵隐飞来峰景区",
        "杭州西湖风景名胜区": "西湖风景名胜区",
        "杭州西湖景区": "西湖风景名胜区",
        "西溪国家湿地公园": "西溪湿地旅游区",
        "西溪湿地公园景区": "西溪湿地旅游区",
        "千岛湖风景区": "千岛湖景区",
    },
    "西安": {
        "兵马俑": "秦始皇帝陵博物院",
        "秦始皇兵马俑博物馆": "秦始皇帝陵博物院",
        "秦始皇帝陵博物院(兵马俑)": "秦始皇帝陵博物院",
        "秦始皇帝陵博物院（兵马俑）": "秦始皇帝陵博物院",
        "华清宫景区": "陕西华清宫文化旅游景区",
    },
    "成都": {
        "大熊猫繁育研究基地": "成都大熊猫繁育研究基地",
        "青城山-都江堰旅游景区": "青城山—都江堰旅游景区",
        "青城山－都江堰旅游景区": "青城山—都江堰旅游景区",
    },
    "苏州": {
        "周庄古镇景区": "周庄古镇",
        "同里古镇景区": "同里古镇",
        "金鸡湖旅游区": "金鸡湖景区",
    },
    "南京": {"中山陵景区": "中山陵", "夫子庙-秦淮风光带": "夫子庙—秦淮风光带景区"},
    "广州": {"白云山景区": "白云山风景名胜区", "广州长隆旅游度假区": "长隆旅游度假区"},
}
ATTRACTION_TYPES = ("11", "1401", "1402", "1404", "1406", "1407")
ATTRACTION_NAME_ENDINGS = (
    "公园",
    "博物馆",
    "展览馆",
    "美术馆",
    "科技馆",
    "纪念馆",
    "动物园",
    "植物园",
    "景区",
)


def attraction_key(place: Place) -> tuple[str, str]:
    city = place.city.removesuffix("市")
    name = ATTRACTION_ALIASES.get(city, {}).get(place.name, place.name)
    return city, name


def admission_policy(place: Place) -> AdmissionPolicy | None:
    return ADMISSION_POLICIES.get(attraction_key(place))


def is_attraction(place: Place) -> bool:
    if place.type_code:
        return any(code.startswith(ATTRACTION_TYPES) for code in place.type_code.split("|"))
    return place.name.endswith(ATTRACTION_NAME_ENDINGS)


# City guide references


NATIONAL_GUIDE = "https://zwfw.mct.gov.cn/wycx/5ajlyjq/"


@dataclass(frozen=True)
class CityGuide:
    source_url: str
    scenic_interests: dict[str, str]
    indoor_sites: tuple[str, ...] = ()


CITY_GUIDES = {
    "北京": CityGuide(
        "https://whlyj.beijing.gov.cn/ggfw/ly/202511/t20251119_4287815.html",
        {
            "天坛公园": "历史人文",
            "故宫博物院": "历史人文",
            "恭王府": "历史人文",
            "北京奥林匹克公园": "自然户外",
            "圆明园遗址公园": "历史人文",
            "颐和园": "历史人文",
            "北京（通州）大运河文化旅游景区": "历史人文",
            "明十三陵景区": "历史人文",
            "慕田峪长城": "历史人文",
            "八达岭长城": "历史人文",
        },
    ),
    "上海": CityGuide(
        "https://whlyj.sh.gov.cn/5ajjq/20191008/0022-29706.html",
        {
            "东方明珠广播电视塔": "历史人文",
            "上海野生动物园": "自然户外",
            "上海科技馆": "科技科普",
            "中国共产党一大·二大·四大纪念馆": "历史人文",
            "上海市崇明区西沙明珠湖景区": "自然户外",
            "朱家角古镇": "历史人文",
        },
        indoor_sites=("上海科技馆", "中国共产党一大·二大·四大纪念馆"),
    ),
    "杭州": CityGuide(
        "https://wgly.hangzhou.gov.cn/module/download/downfile.jsp?classid=0&filename=81c643b0caac4710b38885e48ec92220.pdf#page=47",
        {"西湖风景名胜区": "自然户外", "西溪湿地旅游区": "自然户外", "千岛湖景区": "自然户外"},
    ),
    "西安": CityGuide(
        "https://www.xa.gov.cn/ztzl/ztzl/lzledc/ywdc/1824366329290301442.html",
        {
            "秦始皇帝陵博物院": "历史人文",
            "陕西华清宫文化旅游景区": "历史人文",
            "西安大雁塔·大唐芙蓉园景区": "历史人文",
            "西安城墙·碑林历史文化景区": "历史人文",
            "大明宫国家遗址公园": "历史人文",
        },
    ),
    "南京": CityGuide(
        "https://wlj.nanjing.gov.cn/zwfw/bszlxz/202601/t20260121_5773976.html",
        {"钟山风景名胜区-中山陵园风景区": "历史人文", "夫子庙—秦淮风光带景区": "历史人文"},
    ),
    "广州": CityGuide(
        "https://wglj.gz.gov.cn/ggfw/lyl/lydwcx/content/post_11108638.html",
        {"长隆旅游度假区": "自然户外", "白云山风景名胜区": "自然户外"},
    ),
    "苏州": CityGuide(
        "https://www.shenqiu.gov.cn/p_detail_15939.html",
        {"周庄古镇": "历史人文", "同里古镇": "历史人文", "金鸡湖景区": "自然户外"},
    ),
    "成都": CityGuide(
        "https://lyfw.mct.gov.cn/site/special/province?pkey=sichuan&type=0",
        {"青城山—都江堰旅游景区": "自然户外"},
    ),
}


# Ranking and interest filters


INTERESTS = {
    "历史人文": ("1401", "110204", "110205", "110206", "110207"),
    "艺术展览": ("1402", "1404"),
    "自然户外": ("110101", "110102", "110103", "110208", "110209"),
    "科技科普": ("1406", "1407", "110104"),
}
INDOOR_TYPES = ("1401", "1402", "1404", "1406", "1407", "110104")
ATTRACTION_LABELS = {
    "110101": "公园",
    "110102": "动物园",
    "110103": "植物园",
    "110104": "水族馆",
    "110105": "广场",
    "110204": "纪念馆",
    "110205": "寺庙道观",
    "1102": "景区",
    "1401": "博物馆",
    "1402": "展览馆",
    "1404": "美术馆",
    "1406": "科技馆",
    "1407": "天文馆",
}


def attraction_label(place: Place) -> str:
    if place.type_name:
        labels = [label.strip() for label in place.type_name.split(";") if label.strip()]
        if labels:
            return labels[-1]
    codes = (place.type_code or "").split("|")
    return next(
        (
            label
            for prefix, label in ATTRACTION_LABELS.items()
            if any(code.startswith(prefix) for code in codes)
        ),
        "景点",
    )


@dataclass(frozen=True)
class RankedAttraction:
    place: Place
    distance_m: int | None
    interests: tuple[str, ...]
    indoor_for_weather: bool
    official_guide: str | None


def straight_line_meters(origin: Place, place: Place) -> int | None:
    if None in (origin.latitude, origin.longitude, place.latitude, place.longitude):
        return None
    start_lat, start_lon, end_lat, end_lon = map(
        radians, (origin.latitude, origin.longitude, place.latitude, place.longitude)
    )
    chord = sin((end_lat - start_lat) / 2) ** 2
    chord += cos(start_lat) * cos(end_lat) * sin((end_lon - start_lon) / 2) ** 2
    return round(2 * 6_371_000 * asin(sqrt(min(1.0, chord))))


def rank_attractions(
    places: list[Place],
    interests: list[str],
    origin: Place | None = None,
    forecast: Forecast | None = None,
) -> list[RankedAttraction]:
    prefer_indoor = forecast is not None and forecast.favors_indoor()
    ranked = []
    for place in places:
        city, name = attraction_key(place)
        guide = CITY_GUIDES.get(city)
        listed_interest = guide.scenic_interests.get(name) if guide else None
        codes = (place.type_code or "").split("|")
        matched = tuple(
            interest
            for interest in interests
            if interest == listed_interest
            or any(code.startswith(INTERESTS[interest]) for code in codes)
        )
        indoor = (
            name in guide.indoor_sites
            if guide and listed_interest
            else any(code.startswith(INDOOR_TYPES) for code in codes)
        )
        ranked.append(
            RankedAttraction(
                place=place,
                distance_m=straight_line_meters(origin, place) if origin else None,
                interests=matched,
                indoor_for_weather=prefer_indoor and indoor,
                official_guide=guide.source_url if guide and listed_interest else None,
            )
        )
    return sorted(
        ranked,
        key=lambda item: (
            not item.indoor_for_weather,
            -len(item.interests),
            item.distance_m if item.distance_m is not None else inf,
            item.official_guide is None,
        ),
    )
