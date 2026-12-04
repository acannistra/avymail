"""Forecasts from the Colorado Avalanche Information Center (CAIC) for a point.

CAIC does not use fixed forecast zones. Each day, the forecasters put a set of
fixed base polygons into groups, and each group gets one forecast. The ID of a
group changes when its members change. Thus a CAIC subscription is a point
(latitude and longitude) with a label that the subscriber gives. Each run finds
the forecast area that contains the point.

The data comes from the AVID API that the CAIC website uses. The API is not
documented. This module converts a CAIC product into the shape of a National
Avalanche Center (NAC) forecast, so that send-avymail.py can use the same
transform and email template for all centers.
"""

import hashlib
import html
import json
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests
from cachetools import func
from dateutil import parser

CENTER_ID = "CAIC"
CENTER_NAME = "Colorado Avalanche Information Center"
CENTER_URL = "https://avalanche.state.co.us/"
AVID_BASE = "https://avalanche.state.co.us/avid"
USER_AGENT = "avymail (https://avy.email)"
REQUEST_TIMEOUT_SECONDS = 30

FORECAST_TYPE = "avalancheforecast"
DISCUSSION_TYPE = "regionaldiscussion"

# All runs in one process use the same data for this time.
CACHE_TTL_SECONDS = 60

DANGER_VALUES = {
    "low": 1,
    "moderate": 2,
    "considerable": 3,
    "high": 4,
    "extreme": 5,
}

PROBLEM_NAMES = {
    "dryLoose": "Dry Loose",
    "wetLoose": "Wet Loose",
    "stormSlab": "Storm Slab",
    "windSlab": "Wind Slab",
    "persistentSlab": "Persistent Slab",
    "deepPersistentSlab": "Deep Persistent Slab",
    "wetSlab": "Wet Slab",
    "cornice": "Cornice",
    "glide": "Glide Avalanche",
}

ASPECT_ORDER = ["n", "ne", "e", "se", "s", "sw", "w", "nw"]
ELEVATION_LABELS = [
    ("alp", "Above treeline"),
    ("tln", "Treeline"),
    ("btl", "Below treeline"),
]

THUMBNAIL_TRANSFORM = "c_limit,w_600,f_jpg"
LARGE_TRANSFORM = "c_limit,w_2000,f_jpg"
CLOUDINARY_UPLOAD = "/image/upload/"

# The elevation bands of a CAIC danger rating.
DANGER_BANDS = ("alp", "tln", "btl")

Point = Tuple[float, float]  # (longitude, latitude), as in GeoJSON


class CAICException(Exception):
    pass


def camel_to_words(value: str) -> str:
    """Return 'veryLikely' as 'very likely'."""
    return re.sub(r"(?<!^)(?=[A-Z])", " ", value).lower()


def parse_time(value: str) -> str:
    """Return an ISO 8601 time in one format.

    The API gives times as '...T23:30:00Z' and as '...T23:30:00.000Z'.
    """
    return parser.isoparse(value).isoformat()


def _ring_contains(ring: Sequence[Sequence[float]], point: Point) -> bool:
    """Return True if the point is inside the ring (ray casting)."""
    x, y = point
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def geometry_contains(geometry: dict, point: Point) -> bool:
    """Return True if a GeoJSON Polygon or MultiPolygon contains the point.

    A point in a hole of a polygon is not in the polygon.
    """
    if geometry["type"] == "Polygon":
        polygons = [geometry["coordinates"]]
    elif geometry["type"] == "MultiPolygon":
        polygons = geometry["coordinates"]
    else:
        return False

    for rings in polygons:
        if _ring_contains(rings[0], point) and not any(
            _ring_contains(hole, point) for hole in rings[1:]
        ):
            return True
    return False


def bbox_contains(bbox: Optional[Sequence[float]], point: Point) -> bool:
    if not bbox:
        return True
    x, y = point
    return bbox[0] <= x <= bbox[2] and bbox[1] <= y <= bbox[3]


def find_area_id(areas: dict, lat: float, lon: float) -> Optional[str]:
    """Return the ID of the area in a GeoJSON FeatureCollection that has the point."""
    point = (lon, lat)
    for feature in areas.get("features", []):
        if bbox_contains(feature.get("bbox"), point) and geometry_contains(
            feature["geometry"], point
        ):
            return feature["id"]
    return None


def image_url(url: str, transform: str) -> str:
    """Return a JPEG version of a Cloudinary image URL.

    CAIC images are WebP, and some mail clients do not show WebP.
    """
    url = url.replace("http://", "https://", 1)
    if CLOUDINARY_UPLOAD in url:
        return url.replace(CLOUDINARY_UPLOAD, f"{CLOUDINARY_UPLOAD}{transform}/", 1)
    return url


def convert_media(*products: Optional[dict]) -> List[dict]:
    """Return the images of the products in the NAC media shape."""
    media = []
    seen = set()
    for product in products:
        if not product:
            continue
        for image in (product.get("media") or {}).get("Images") or []:
            if image.get("isArchived") or not image.get("url"):
                continue
            if image.get("id") in seen:
                continue
            seen.add(image.get("id"))
            media.append(
                {
                    "url": {
                        "original": image_url(image["url"], LARGE_TRANSFORM),
                        "large": image_url(image["url"], LARGE_TRANSFORM),
                        "thumbnail": image_url(image["url"], THUMBNAIL_TRANSFORM),
                    },
                    "caption": image.get("caption") or "",
                }
            )
    return media


def convert_danger(product: dict) -> List[dict]:
    days = sorted(
        product.get("dangerRatings", {}).get("days", []),
        key=lambda d: d.get("position", 0),
    )
    valid_days = ["current", "tomorrow"]
    danger = []
    for idx, day in enumerate(days[: len(valid_days)]):
        danger.append(
            {
                "upper": DANGER_VALUES.get(day.get("alp"), 0),
                "middle": DANGER_VALUES.get(day.get("tln"), 0),
                "lower": DANGER_VALUES.get(day.get("btl"), 0),
                "valid_day": valid_days[idx],
            }
        )
    return danger


def describe_aspects(codes: Sequence[str]) -> str:
    """Return text for aspect and elevation codes such as 'ne_alp'."""
    by_elevation: Dict[str, List[str]] = {}
    for code in codes:
        aspect, _, elevation = code.partition("_")
        by_elevation.setdefault(elevation, []).append(aspect)

    parts = []
    for key, label in ELEVATION_LABELS:
        aspects = by_elevation.get(key)
        if not aspects:
            continue
        ordered = [a for a in ASPECT_ORDER if a in aspects]
        parts.append(f"{label}: {', '.join(a.upper() for a in ordered)}")
    return ". ".join(parts) + "." if parts else ""


def format_size(value) -> str:
    """Return '1.0' as '1' and '1.5' as '1.5'."""
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return str(value or "")


def convert_problems(product: dict) -> List[dict]:
    days = product.get("avalancheProblems", {}).get("days") or [[]]
    problems = []
    for problem in days[0]:
        size = problem.get("expectedSize") or {}
        aspects = describe_aspects(problem.get("aspectElevations") or [])
        problems.append(
            {
                "name": PROBLEM_NAMES.get(
                    problem.get("type", ""),
                    camel_to_words(problem.get("type", "")).title(),
                ),
                "likelihood": camel_to_words(problem.get("likelihood", "")),
                "size": [format_size(size.get("min")), format_size(size.get("max"))],
                "discussion": html.escape(aspects),
            }
        )
    return problems


def convert_discussion(discussion: Optional[dict]) -> Optional[str]:
    if not discussion or not discussion.get("message"):
        return None
    title = discussion.get("publicTitle")
    heading = f"<p><strong>{html.escape(title)}</strong></p>" if title else ""
    return heading + discussion["message"]


def _normalize(value: Any) -> Any:
    """Return the value in a form that does not change with order.

    Lists of strings, such as aspect codes, are sorted.
    """
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in value.items()}
    if isinstance(value, list):
        items = [_normalize(v) for v in value]
        if all(isinstance(v, str) for v in items):
            return sorted(items)
        return items
    return value


def _hash_time(value: Optional[str]) -> Optional[str]:
    """Return the time in one format, so that a format change is not a change."""
    return parse_time(value) if value else None


def content_hash(product: dict) -> str:
    """Return a hash of the most important content of a forecast.

    For CAIC subscriptions, send-avymail.py sends a forecast when this hash
    changes. CAIC can change a forecast after it issues it, and the API does not
    show if the issue time changes when that occurs.

    The hash has only these items:
    - the issue time and the expiry time
    - for the first forecast day: the danger rating of each elevation band,
      the avalanche problems, and the bottom line (the summary)

    Thus each new forecast sends an email, and so does a change to the
    content above. Images, the second-day ratings and the regional discussion
    are not in the hash.
    """
    danger_days = sorted(
        product.get("dangerRatings", {}).get("days") or [],
        key=lambda d: d.get("position", 0),
    )
    problem_days = product.get("avalancheProblems", {}).get("days") or []
    summary_days = product.get("avalancheSummary", {}).get("days") or []
    content = _normalize(
        {
            "issued": _hash_time(product.get("issueDateTime")),
            "expires": _hash_time(product.get("expiryDateTime")),
            "danger": (
                {k: danger_days[0].get(k) for k in DANGER_BANDS}
                if danger_days
                else None
            ),
            "problems": problem_days[0] if problem_days else [],
            "bottom_line": summary_days[0].get("content") if summary_days else None,
        }
    )
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def has_forecast(product: dict) -> bool:
    """Return False if the product has no danger rating and no summary.

    CAIC gives 'noForecast' ratings to areas that it does not forecast.
    """
    if any(
        d[k] > 0 for d in convert_danger(product) for k in ("upper", "middle", "lower")
    ):
        return True
    summary_days = product.get("avalancheSummary", {}).get("days") or []
    return any(d.get("content") for d in summary_days)


def area_names(product: dict, center_meta: dict) -> List[str]:
    """Return the names of the base polygons in the product, without repeats.

    The NAC zone list for CAIC has the names. The zone_id of a NAC zone is the
    UUID of a CAIC base polygon.
    """
    names_by_uuid = {
        str(z.get("zone_id", "")).upper(): z.get("name")
        for z in center_meta.get("zones", [])
    }
    names = {
        names_by_uuid[p.upper()]
        for p in product.get("polygons", [])
        if names_by_uuid.get(p.upper())
    }
    return sorted(names)


def point_url(lat: float, lon: float) -> str:
    """Return the URL of the CAIC forecast map with the point selected.

    The map opens the forecast for the point. With no date parameter, the map
    shows the forecast for the day that the reader opens the link.
    """
    return f"{CENTER_URL}?{urllib.parse.urlencode({'lat': lat, 'lng': lon})}"


def to_nac_forecast(
    product: dict,
    discussion: Optional[dict],
    zone_id: str,
    label: str,
    lat: float,
    lon: float,
    center_meta: dict,
) -> dict:
    """Return a CAIC product in the shape of a NAC forecast product.

    send-avymail.py gives the result to transform_forecast(). The forecast
    zone has the subscription's zone_id, its label as the zone name, and a URL
    that opens the CAIC map at the subscription's point.
    """
    # The label goes into the Subject header, so remove line breaks.
    label = " ".join(label.split())
    summary_days = product.get("avalancheSummary", {}).get("days") or []
    bottom_line = summary_days[0].get("content") if summary_days else None
    published = parse_time(product["issueDateTime"])

    return {
        "id": product.get("id"),
        "product_type": "forecast",
        "status": "published",
        "author": CENTER_NAME,
        "published_time": published,
        "updated_at": published,
        "expires_time": (
            parse_time(product["expiryDateTime"])
            if product.get("expiryDateTime")
            else None
        ),
        "bottom_line": bottom_line,
        "hazard_discussion": convert_discussion(discussion),
        "weather_discussion": None,
        "announcement": None,
        "media": convert_media(product, discussion),
        "danger": convert_danger(product),
        "forecast_avalanche_problems": convert_problems(product),
        "forecast_zone": [{"id": zone_id, "name": label, "url": point_url(lat, lon)}],
        "forecast_area_names": area_names(product, center_meta),
        "content_hash": content_hash(product),
        "avalanche_center": {"id": CENTER_ID, "name": CENTER_NAME, "url": CENTER_URL},
    }


class CAICAPI:
    def _get(self, path: str):
        response = requests.get(
            f"{AVID_BASE}/{path}",
            headers={"User-Agent": USER_AGENT},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()

    @func.ttl_cache(maxsize=4, ttl=CACHE_TTL_SECONDS)
    def products(self, product_type: str) -> List[dict]:
        return self._get(f"products/all?productType={product_type}&includeExpired=true")

    @func.ttl_cache(maxsize=4, ttl=CACHE_TTL_SECONDS)
    def areas(self, product_type: str) -> dict:
        return self._get(
            f"products/all/area?productType={product_type}&includeExpired=true"
        )

    def product_for_point(
        self, product_type: str, lat: float, lon: float
    ) -> Optional[dict]:
        """Return the product of this type whose area contains the point."""
        area_id = find_area_id(self.areas(product_type), lat, lon)
        if area_id is None:
            return None
        for product in self.products(product_type):
            if product.get("areaId") == area_id and product.get("type") == product_type:
                return product
        raise CAICException(
            f"No {product_type} product for area {area_id} (point {lat}, {lon})"
        )

    def get_forecast(
        self, zone_id: str, lat: float, lon: float, label: str, center_meta: dict
    ) -> Optional[dict]:
        """Return the forecast for a point in the NAC shape.

        Return None if no CAIC forecast area contains the point, or if the
        area has no forecast.
        """
        product = self.product_for_point(FORECAST_TYPE, lat, lon)
        if product is None:
            print(f"skip: no CAIC forecast area contains point {lat}, {lon}")
            return None
        if not has_forecast(product):
            print(f"skip: CAIC area {product.get('areaId')} has no forecast")
            return None

        try:
            discussion = self.product_for_point(DISCUSSION_TYPE, lat, lon)
        except CAICException as e:
            # The forecast is more important than the discussion.
            print(f"CAIC discussion not found: {e}")
            discussion = None

        return to_nac_forecast(
            product, discussion, zone_id, label, lat, lon, center_meta
        )
