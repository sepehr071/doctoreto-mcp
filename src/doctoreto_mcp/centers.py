"""Medical centers: hospitals, clinics, infirmaries, laboratories, imaging centers, pharmacies. Search, map and detail."""

from __future__ import annotations

import asyncio
import math
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .doctor import service
from .http import API, ApiError, fetch
from .registry import tool
from .search import (
    PLACE_TYPES,
    FullText,
    Lat,
    Lon,
    Page,
    Slug,
    areas,
    clip,
    doctor_card,
    fa,
    html_text,
    num,
    page_url,
    pages,
    ref,
)

CenterType = Literal["hospital", "clinic", "infirmary", "laboratory", "imaging", "pharmacy"]
CenterRef = Annotated[
    str,
    Field(
        min_length=6,
        max_length=300,
        description="Center hash id ('YNrrOb') or page URL.",
    ),
]


@tool("Search centers")
async def dt_search_centers(
    type: Annotated[CenterType | None, Field(description="Kind of center, e.g. 'laboratory'.")] = None,
    city: Annotated[Slug | None, Field(description="City slug from dt_cities, e.g. 'tehran'.")] = None,
    neighborhood: Annotated[
        Slug | None, Field(description="Slug from dt_neighborhoods (needs city), e.g. 'pasdaran'.")
    ] = None,
    speciality: Annotated[
        Slug | None, Field(description="Department slug from dt_specialities, e.g. 'ophthalmologist'.")
    ] = None,
    service_tag: Annotated[Slug | None, Field(description="Tag slug from dt_suggest, e.g. 'mri'.")] = None,
    name: Annotated[
        str | None, Field(min_length=2, max_length=80, description="Part of Persian name, e.g. 'قلب'.")
    ] = None,
    open_24h: Annotated[bool, Field(description="Only centers open 24 hours.")] = False,
    ownership: Annotated[Literal["state", "private"] | None, Field(description="State (public) or private.")] = None,
    online_lab_admission: Annotated[bool, Field(description="Only labs with online admission.")] = False,
    near_lat: Lat = None,
    near_lon: Lon = None,
    radius_km: Annotated[float, Field(ge=0.3, le=20, description="With near_*: half-width of the square, km.")] = 2,
    page: Page = 1,
    limit: Annotated[int, Field(ge=1, le=20, description="Centers per page.")] = 10,
) -> dict[str, Any]:
    """Find hospitals, clinics, infirmaries, laboratories, imaging centers and pharmacies with filters.

    Cards have the hash `id` for dt_center. With near_lat/near_lon: sort the first 100 matches in a square by
    distance, with additional matches counted in `more_in_area`. Otherwise `limit` cuts the upstream page
    (`on_page`). Next: dt_center, dt_reviews(of='center').
    """
    if neighborhood and not city:
        raise ToolError("neighborhood needs city too, e.g. city='tehran', neighborhood='pasdaran'.")
    if (near_lat is None) != (near_lon is None):
        raise ToolError("Give both near_lat and near_lon, or neither.")
    params: dict[str, Any] = {
        "type": type,
        "city_slug": city,
        "neighborhood_slug": neighborhood,
        "speciality_slug": speciality,
        "service_tag_slug": service_tag,
        "query": fa(name) if name else None,
        "is_open_24_hours": 1 if open_24h else None,
        "ownership_type": {"state": 1, "private": 2}.get(ownership or ""),
        "active_laboratories": "true" if online_lab_admission else None,
    }
    if near_lat is None or near_lon is None:
        data = await fetch(f"{API}/places", {**params, "page": page}) or {}
        rows = data.get("data") or []
        return {**pages(data), "on_page": len(rows), "centers": [center_card(c) for c in rows[:limit]]}

    dlat = radius_km / 111.0
    dlon = radius_km / (111.0 * math.cos(math.radians(near_lat)))
    min_lat, max_lat = round(near_lat - dlat, 6), round(near_lat + dlat, 6)
    min_lon, max_lon = round(near_lon - dlon, 6), round(near_lon + dlon, 6)
    box = {
        "min_latitude": min_lat,
        "max_latitude": max_lat,
        "min_longitude": min_lon,
        "max_longitude": max_lon,
    }
    # shortcut: sort a single page of candidates, fetch further pages if exhaustive nearest results are needed.
    data = await fetch(f"{API}/places", {**params, **box, "per_page": 100}) or {}
    rows = data.get("data") or []
    cards = []
    for row in rows:
        card = center_card(row)
        lat, lon = card["lat"], card["lon"]
        if lat is not None and lon is not None and min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
            card["distance_km"] = _km(near_lat, near_lon, lat, lon)
            cards.append(card)
    cards.sort(key=lambda c: c["distance_km"])
    more = max(0, (data.get("total") or 0) - len(rows)) + max(0, len(cards) - limit)
    return {"centers": cards[:limit], "more_in_area": more}


@tool("Center details")
async def dt_center(
    center: CenterRef,
    doctors: Annotated[int, Field(ge=0, le=30, description="Doctors to list (0 = none).")] = 10,
    full_text: FullText = False,
) -> dict[str, Any]:
    """A center's page: address, departments, services, insurances, hours, lab rules, bookable services with
    `consultation_id` (for dt_free_slots) and its doctors (hash ids, earliest free slot).

    Doctor private offices have no center page: use dt_doctor. Next: dt_free_slots, dt_doctor.
    """
    hid = ref(center, "center")
    detail, services, hours, configs, docs = await asyncio.gather(
        fetch(f"{API}/places/{hid}"),
        fetch(f"{API}/places/{hid}/consultation", {"per_page": 100}),
        _optional(fetch(f"{API}/places/{hid}/working-hours")),
        _optional(fetch(f"{API}/places/{hid}/configs")),
        _optional(fetch(f"{API}/doctors/places/{hid}", {"page": 1, "per_page": doctors})) if doctors else _none(),
    )
    if not isinstance(detail, dict) or not detail.get("id"):
        if isinstance(detail, dict) and detail.get("type") == 0:
            raise ToolError(f"{hid} is a doctor's private office, which has no center page. Use dt_doctor.")
        raise ToolError(f"Center {hid} not found.")
    out = center_card(detail, full_text)
    out.update(
        {
            "description": clip(html_text(detail.get("description")), 800, full_text),
            "departments": [s.get("name") for s in detail.get("specialities") or []],
            "services": [t.get("name") for t in detail.get("tags") or []][:30],
            "insurances": [i.get("name") for i in detail.get("insurances") or []],
            "attributes": [a.get("title") for a in detail.get("place_attributes") or []],
            "hours": [{"day": h.get("day"), "time": h.get("time")} for h in hours or []],
            "bookable": [service(c, full_text) for c in services or []],
        }
    )
    if detail.get("type") == 2 and isinstance(configs, dict):
        out["lab_rules"] = {
            "id_card_required": configs.get("id_card_required"),
            "prescription_file_allowed": configs.get("prescription_file_allowed"),
            "no_prescription_allowed": configs.get("no_prescription_allowed"),
        }
    if isinstance(docs, dict):
        out["doctors"] = {
            "total": docs.get("total", 0),
            "list": [
                {k: v for k, v in doctor_card(d).items() if k in ("id", "name", "title", "earliest_free", "url")}
                for d in docs.get("data") or []
            ],
        }
    return out


def center_card(c: dict[str, Any], full_text: bool = False) -> dict[str, Any]:
    loc = c.get("location") or {}
    rate = c.get("rate") or {}
    return {
        "id": c.get("id"),
        "name": c.get("name"),
        "type": PLACE_TYPES.get(c.get("type")),
        "ownership": {1: "state", 2: "private"}.get(c.get("ownership_type")),
        "open_24h": bool(c.get("is_open_24_hours")),
        "city": (c.get("city") or {}).get("name"),
        "areas": areas(c),
        "address": clip(c.get("full_address") or c.get("address"), 200, full_text),
        "lat": num(loc.get("lat")),
        "lon": num(loc.get("lon")),
        "reviews": rate.get("count"),
        "recommend_percent": rate.get("percent"),
        "doctors": c.get("doctor_count"),
        "online_booking": bool(
            c.get("has_active_consultations")
            or c.get("laboratory_has_active_consultations")
            or c.get("has_free_consultation_time")
        ),
        "url": page_url("center", c.get("slug"), c.get("id")),
    }


async def _optional(coro: Any) -> Any:
    """Side lists (hours, rules, doctors) must not sink the whole center page."""
    try:
        return await coro
    except ApiError:
        return None


async def _none() -> None:
    return None


def _km(lat: float, lon: float, lat2: float | None, lon2: float | None) -> float | None:
    """Great-circle distance in km, 0.1 km precision."""
    if lat2 is None or lon2 is None:
        return None
    p1, p2 = math.radians(lat), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon) / 2) ** 2
    return round(12742 * math.asin(math.sqrt(a)), 1)
