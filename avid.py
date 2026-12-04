"""Forecasts for a point from centers that use dynamic forecast areas.

Some centers do not use fixed forecast zones. Each day, the forecasters put a
set of fixed base areas into groups, and each group gets one forecast. The ID
of a group changes when its members change. Thus a subscription to one of
these centers is a point (latitude and longitude) with a label that the
subscriber gives. Each run finds the forecast area that contains the point.

These centers use the same forecast platform (AvID), and their APIs give
products and areas in almost the same form:
- Colorado Avalanche Information Center (CAIC). This API is not documented;
  the CAIC website uses it.
- Avalanche Canada. Its feed also has the forecasts of Parks Canada,
  Kananaskis Country and Avalanche Québec.

Each source converts its raw product into one common form (Forecast). This
module then converts a Forecast into the shape of a National Avalanche Center
(NAC) forecast, so that send-avymail.py can use the same transform and email
template for all centers.
"""

import hashlib
import html
import json
import re
import urllib.parse
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests
from cachetools import func
from dateutil import parser

import avalanche

USER_AGENT = "avymail (https://avy.email)"
REQUEST_TIMEOUT_SECONDS = 30

# All runs in one process use the same data for this time.
CACHE_TTL_SECONDS = 60
# The signup map shows the areas. The areas change once or twice each day.
AREA_MAP_CACHE_TTL_SECONDS = 300
# Decimal places of the area map coordinates. 4 places is about 10 m.
AREA_MAP_DECIMALS = 4
# The names of the CAIC base areas change only between seasons.
ZONE_NAMES_CACHE_TTL_SECONDS = 3600

FORECAST_TYPE = "avalancheforecast"

# Ratings that are not on this list, such as 'noForecast', 'norating' and
# 'earlyseason', become 0 (No Rating).
DANGER_VALUES = {
    "low": 1,
    "moderate": 2,
    "considerable": 3,
    "high": 4,
    "extreme": 5,
}
# The elevation bands of a danger rating.
DANGER_BANDS = ("alp", "tln", "btl")

ASPECT_ORDER = ["n", "ne", "e", "se", "s", "sw", "w", "nw"]
ELEVATION_LABELS = [
    ("alp", "Above treeline"),
    ("tln", "Treeline"),
    ("btl", "Below treeline"),
]

THUMBNAIL_TRANSFORM = "c_limit,w_600,f_jpg"
LARGE_TRANSFORM = "c_limit,w_2000,f_jpg"
CLOUDINARY_UPLOAD = "/image/upload/"

Point = Tuple[float, float]  # (longitude, latitude), as in GeoJSON


class AvidException(Exception):
    pass


@dataclass
class Problem:
    name: str
    likelihood: str
    size_min: str
    size_max: str
    aspect_elevations: List[str]
    # HTML. CAIC problems have no discussion.
    comment: Optional[str] = None


@dataclass
class Forecast:
    """The content of one forecast product, in a form that all sources use."""

    product_id: str
    issued: str
    expires: Optional[str]
    timezone: str
    # One item for each day, in date order. Each item has the raw rating of
    # each elevation band, for example {"alp": "moderate", ...}.
    danger: List[Dict[str, Optional[str]]]
    problems: List[Problem]
    # HTML.
    bottom_line: Optional[str]
    # HTML.
    discussion: Optional[str]
    # Raw image items, each with 'id', 'url', 'caption' and 'isArchived'.
    images: List[dict]
    area_names: List[str]
    url: str
    author: str
    center_name: str
    extra_images: List[dict] = field(default_factory=list)


def camel_to_words(value: str) -> str:
    """Return 'veryLikely' as 'very likely'."""
    return re.sub(r"(?<!^)(?=[A-Z])", " ", value).lower()


# Avalanche Canada likelihood terms, from low to high. A range such as
# 'likely_possible' has two terms.
AVCAN_LIKELIHOOD_TERMS = [
    "unlikely",
    "possible",
    "likely",
    "very_likely",
    "almost_certain",
    "certain",
]
AVCAN_LIKELIHOOD_PATTERN = re.compile(
    "|".join(sorted(AVCAN_LIKELIHOOD_TERMS, key=len, reverse=True))
)


def avcan_likelihood(value: str) -> str:
    """Return 'likely_possible' as 'possible to likely'."""
    terms = AVCAN_LIKELIHOOD_PATTERN.findall(value)
    if not terms:
        return value.replace("_", " ")
    terms = sorted(set(terms), key=AVCAN_LIKELIHOOD_TERMS.index)
    return " to ".join(t.replace("_", " ") for t in terms)


def parse_time(value: str) -> str:
    """Return an ISO 8601 time in one format.

    The APIs give times as '...T23:30:00Z' and as '...T23:30:00.000Z'.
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


def _round_coordinates(value: Any) -> Any:
    """Return GeoJSON coordinates with AREA_MAP_DECIMALS decimal places."""
    if isinstance(value, (int, float)):
        return round(value, AREA_MAP_DECIMALS)
    return [_round_coordinates(v) for v in value]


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

    Some images are WebP, and some mail clients do not show WebP.
    """
    url = url.replace("http://", "https://", 1)
    if CLOUDINARY_UPLOAD in url:
        return url.replace(CLOUDINARY_UPLOAD, f"{CLOUDINARY_UPLOAD}{transform}/", 1)
    return url


def convert_media(images: Sequence[dict]) -> List[dict]:
    """Return the images in the NAC media shape, without repeats."""
    media = []
    seen = set()
    for image in images:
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


def convert_danger(danger: Sequence[Dict[str, Optional[str]]]) -> List[dict]:
    """Return the first two days of ratings in the NAC danger shape."""
    valid_days = ["current", "tomorrow"]
    result = []
    for idx, day in enumerate(danger[: len(valid_days)]):
        result.append(
            {
                "upper": DANGER_VALUES.get(day.get("alp") or "", 0),
                "middle": DANGER_VALUES.get(day.get("tln") or "", 0),
                "lower": DANGER_VALUES.get(day.get("btl") or "", 0),
                "valid_day": valid_days[idx],
            }
        )
    return result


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


def convert_problems(problems: Sequence[Problem]) -> List[dict]:
    """Return the problems in the NAC shape.

    The discussion has the problem comment, if there is one, and the aspects
    and elevations as text.
    """
    result = []
    for problem in problems:
        aspects = html.escape(describe_aspects(problem.aspect_elevations))
        if problem.comment:
            discussion = problem.comment + (f"<p>{aspects}</p>" if aspects else "")
        else:
            discussion = aspects
        result.append(
            {
                "name": problem.name,
                "likelihood": problem.likelihood,
                "size": [problem.size_min, problem.size_max],
                "discussion": discussion,
            }
        )
    return result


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


def content_hash(forecast: Forecast) -> str:
    """Return a hash of the most important content of a forecast.

    For these subscriptions, send-avymail.py sends a forecast when this hash
    changes. A center can change a forecast after it issues it, and the APIs
    do not show if the issue time changes when that occurs.

    The hash has only these items:
    - the issue time and the expiry time
    - for the first forecast day: the danger rating of each elevation band,
      the avalanche problems, and the bottom line

    Thus each new forecast sends an email, and so does a change to the
    content above. Images, the second-day ratings and the discussion are not
    in the hash.
    """
    content = _normalize(
        {
            "issued": parse_time(forecast.issued),
            "expires": parse_time(forecast.expires) if forecast.expires else None,
            "danger": (
                {k: forecast.danger[0].get(k) for k in DANGER_BANDS}
                if forecast.danger
                else None
            ),
            "problems": [asdict(p) for p in forecast.problems],
            "bottom_line": forecast.bottom_line,
        }
    )
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def has_rating(forecast: Forecast) -> bool:
    """Return True if one or more days have a danger rating.

    Values such as 'noForecast', 'norating' and 'earlyseason' are not ratings.
    """
    return any(
        DANGER_VALUES.get(d.get(k) or "") for d in forecast.danger for k in DANGER_BANDS
    )


def has_forecast(forecast: Forecast) -> bool:
    """Return False if the forecast has no danger rating and no bottom line.

    CAIC gives 'noForecast' ratings to areas that it does not forecast.
    """
    return has_rating(forecast) or bool(forecast.bottom_line)


def to_nac_forecast(
    forecast: Forecast, center_id: str, zone_id: str, label: str
) -> dict:
    """Return a Forecast in the shape of a NAC forecast product.

    send-avymail.py gives the result to transform_forecast(). The forecast
    zone has the subscription's zone_id and its label as the zone name.
    """
    # The label goes into the Subject header, so remove line breaks.
    label = " ".join(label.split())
    published = parse_time(forecast.issued)
    # A product with no rating on any day, such as an early-season message,
    # is general avalanche information and not a daily forecast. The email
    # then shows no danger table and says that the product has no ratings.
    is_rated = has_rating(forecast)

    return {
        "id": forecast.product_id,
        "product_type": "forecast" if is_rated else "summary",
        "status": "published",
        "author": forecast.author,
        "published_time": published,
        "updated_at": published,
        "expires_time": parse_time(forecast.expires) if forecast.expires else None,
        "bottom_line": forecast.bottom_line,
        "hazard_discussion": forecast.discussion,
        "weather_discussion": None,
        "announcement": None,
        "media": convert_media(forecast.images + forecast.extra_images),
        "danger": convert_danger(forecast.danger) if is_rated else [],
        "forecast_avalanche_problems": convert_problems(forecast.problems),
        "forecast_zone": [{"id": zone_id, "name": label, "url": forecast.url}],
        "forecast_area_names": forecast.area_names,
        "content_hash": content_hash(forecast),
        "timezone": forecast.timezone,
        "avalanche_center": {"id": center_id, "name": forecast.center_name},
    }


def _get_json(url: str):
    response = requests.get(
        url, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT_SECONDS
    )
    response.raise_for_status()
    return response.json()


class Source:
    """A center whose forecasts come from an AvID API."""

    center_id = ""
    center_name = ""
    base_url = ""
    products_path = ""
    areas_path = ""

    def area_id(self, product: dict) -> Optional[str]:
        raise NotImplementedError

    def parse(self, product: dict, lat: float, lon: float) -> Forecast:
        raise NotImplementedError

    def add_discussion(
        self, api: "AvidAPI", forecast: Forecast, lat: float, lon: float
    ) -> None:
        """Add content from other products. Most sources have none."""


class CAICSource(Source):
    center_id = "CAIC"
    center_name = "Colorado Avalanche Information Center"
    center_url = "https://avalanche.state.co.us/"
    base_url = "https://avalanche.state.co.us/avid"
    timezone = "America/Denver"
    products_path = f"products/all?productType={FORECAST_TYPE}&includeExpired=true"
    areas_path = f"products/all/area?productType={FORECAST_TYPE}&includeExpired=true"
    discussion_type = "regionaldiscussion"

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

    def area_id(self, product: dict) -> Optional[str]:
        return product.get("areaId")

    def point_url(self, lat: float, lon: float) -> str:
        """Return the URL of the CAIC forecast map with the point selected.

        The map opens the forecast for the point. With no date parameter, the
        map shows the forecast for the day that the reader opens the link.
        """
        return f"{self.center_url}?{urllib.parse.urlencode({'lat': lat, 'lng': lon})}"

    @func.ttl_cache(maxsize=1, ttl=ZONE_NAMES_CACHE_TTL_SECONDS)
    def zone_names(self) -> Dict[str, str]:
        """Return the names of the CAIC base areas, by UUID.

        The NAC zone list for CAIC has the names. The zone_id of a NAC zone is
        the UUID of a CAIC base area.
        """
        meta = _get_json(f"{avalanche.API_BASE}/avalanche-center/{self.center_id}")
        return {
            str(z.get("zone_id", "")).upper(): z.get("name")
            for z in meta.get("zones", [])
            if z.get("name")
        }

    def area_names(self, product: dict) -> List[str]:
        """Return the names of the base areas in the product, without repeats."""
        names = self.zone_names()
        return sorted(
            {
                names[p.upper()]
                for p in product.get("polygons", [])
                if p.upper() in names
            }
        )

    def parse(self, product: dict, lat: float, lon: float) -> Forecast:
        danger_days = sorted(
            product.get("dangerRatings", {}).get("days") or [],
            key=lambda d: d.get("position", 0),
        )
        problem_days = product.get("avalancheProblems", {}).get("days") or [[]]
        summary_days = product.get("avalancheSummary", {}).get("days") or []

        problems = []
        for problem in problem_days[0] if problem_days else []:
            kind = problem.get("type", "")
            size = problem.get("expectedSize") or {}
            problems.append(
                Problem(
                    name=self.PROBLEM_NAMES.get(kind, camel_to_words(kind).title()),
                    likelihood=camel_to_words(problem.get("likelihood", "")),
                    size_min=format_size(size.get("min")),
                    size_max=format_size(size.get("max")),
                    aspect_elevations=list(problem.get("aspectElevations") or []),
                )
            )

        return Forecast(
            product_id=product.get("id", ""),
            issued=product["issueDateTime"],
            expires=product.get("expiryDateTime"),
            timezone=self.timezone,
            danger=[{k: d.get(k) for k in DANGER_BANDS} for d in danger_days],
            problems=problems,
            bottom_line=summary_days[0].get("content") if summary_days else None,
            discussion=None,
            images=list((product.get("media") or {}).get("Images") or []),
            area_names=self.area_names(product),
            url=self.point_url(lat, lon),
            author=self.center_name,
            center_name=self.center_name,
        )

    def add_discussion(
        self, api: "AvidAPI", forecast: Forecast, lat: float, lon: float
    ) -> None:
        """Add the regional discussion for the point, and its images."""
        try:
            discussion = api.product_for_point(
                self,
                f"products/all?productType={self.discussion_type}&includeExpired=true",
                f"products/all/area?productType={self.discussion_type}"
                "&includeExpired=true",
                self.discussion_type,
                lat,
                lon,
            )
        except AvidException as e:
            # The forecast is more important than the discussion.
            print(f"CAIC discussion not found: {e}")
            return
        if not discussion or not discussion.get("message"):
            return
        title = discussion.get("publicTitle")
        heading = f"<p><strong>{html.escape(title)}</strong></p>" if title else ""
        forecast.discussion = heading + discussion["message"]
        forecast.extra_images = list(
            (discussion.get("media") or {}).get("Images") or []
        )


class AvalancheCanadaSource(Source):
    center_id = "AVCAN"
    center_name = "Avalanche Canada"
    base_url = "https://api.avalanche.ca/forecasts/en"
    default_timezone = "America/Vancouver"
    products_path = "products"
    areas_path = "areas"

    def area_id(self, product: dict) -> Optional[str]:
        return (product.get("area") or {}).get("id")

    @staticmethod
    def _value(item: Optional[dict]) -> Optional[str]:
        return (item or {}).get("value")

    def discussion(self, report: dict) -> Optional[str]:
        """Return the travel advice, summaries and confidence as HTML."""
        parts = []
        advice = report.get("terrainAndTravelAdvice") or []
        if advice:
            items = "".join(f"<li>{html.escape(a)}</li>" for a in advice)
            parts.append(
                f"<p><strong>Terrain and Travel Advice</strong></p><ul>{items}</ul>"
            )
        for summary in report.get("summaries") or []:
            if not summary.get("content"):
                continue
            title = (summary.get("type") or {}).get("display") or "Summary"
            parts.append(
                f"<p><strong>{html.escape(title)}</strong></p>{summary['content']}"
            )
        confidence = report.get("confidence") or {}
        rating = (confidence.get("rating") or {}).get("display")
        if rating:
            statements = " ".join(confidence.get("statements") or [])
            parts.append(
                f"<p><strong>Confidence: {html.escape(rating)}</strong></p>"
                f"<p>{html.escape(statements)}</p>"
            )
        return "".join(parts) or None

    def parse(self, product: dict, lat: float, lon: float) -> Forecast:
        report = product.get("report") or {}
        owner = product.get("owner") or {}

        danger_days = sorted(
            report.get("dangerRatings") or [],
            key=lambda d: self._value(d.get("date")) or "",
        )
        danger = [
            {
                band: self._value(
                    ((d.get("ratings") or {}).get(band) or {}).get("rating")
                )
                for band in DANGER_BANDS
            }
            for d in danger_days
        ]

        problems = []
        for problem in report.get("problems") or []:
            data = problem.get("data") or {}
            kind = problem.get("type") or {}
            size = data.get("expectedSize") or {}
            likelihood = data.get("likelihood") or {}
            problems.append(
                Problem(
                    name=kind.get("display") or kind.get("value") or "",
                    likelihood=avcan_likelihood(likelihood.get("value") or ""),
                    size_min=format_size(size.get("min")),
                    size_max=format_size(size.get("max")),
                    aspect_elevations=list(data.get("aspectElevations") or []),
                    comment=problem.get("comment") or None,
                )
            )

        return Forecast(
            product_id=product.get("id", ""),
            issued=report["dateIssued"],
            expires=report.get("validUntil"),
            timezone=report.get("timezone") or self.default_timezone,
            danger=danger,
            problems=problems,
            bottom_line=report.get("highlights") or None,
            discussion=self.discussion(report),
            images=list((product.get("media") or {}).get("images") or []),
            area_names=[report["title"]] if report.get("title") else [],
            url=product.get("url") or "https://avalanche.ca/",
            author=report.get("forecaster") or owner.get("display") or self.center_name,
            center_name=owner.get("display") or self.center_name,
        )


SOURCES: Dict[str, Source] = {
    s.center_id: s for s in (CAICSource(), AvalancheCanadaSource())
}


class AvidAPI:
    @func.ttl_cache(maxsize=16, ttl=CACHE_TTL_SECONDS)
    def _get(self, url: str):
        return _get_json(url)

    def product_for_point(
        self,
        source: Source,
        products_path: str,
        areas_path: str,
        product_type: str,
        lat: float,
        lon: float,
    ) -> Optional[dict]:
        """Return the product of this type whose area contains the point.

        Return None if no area contains the point.
        """
        areas = self._get(f"{source.base_url}/{areas_path}")
        area_id = find_area_id(areas, lat, lon)
        if area_id is None:
            return None
        for product in self._get(f"{source.base_url}/{products_path}"):
            if (
                source.area_id(product) == area_id
                and product.get("type") == product_type
            ):
                return product
        raise AvidException(
            f"{source.center_id}: no {product_type} product for area {area_id} "
            f"(point {lat}, {lon})"
        )

    def get_forecast(
        self, center_id: str, zone_id: str, lat: float, lon: float, label: str
    ) -> Optional[dict]:
        """Return the forecast for a point in the NAC shape.

        Return None if no forecast area contains the point, or if the area has
        no forecast. The result has the forecast's time zone in 'timezone'.
        """
        source = SOURCES[center_id]
        product = self.product_for_point(
            source, source.products_path, source.areas_path, FORECAST_TYPE, lat, lon
        )
        if product is None:
            print(f"skip: no {center_id} forecast area contains point {lat}, {lon}")
            return None

        forecast = source.parse(product, lat, lon)
        if not has_forecast(forecast):
            print(f"skip: {center_id} area {source.area_id(product)} has no forecast")
            return None

        source.add_discussion(self, forecast, lat, lon)
        return to_nac_forecast(forecast, center_id, zone_id, label)

    def is_in_area(self, center_id: str, lat: float, lon: float) -> bool:
        """Return True if one of today's forecast areas contains the point."""
        source = SOURCES[center_id]
        areas = self._get(f"{source.base_url}/{source.areas_path}")
        return find_area_id(areas, lat, lon) is not None

    @func.ttl_cache(maxsize=4, ttl=AREA_MAP_CACHE_TTL_SECONDS)
    def area_map(self, center_id: str) -> dict:
        """Return today's forecast areas as GeoJSON, for the signup map.

        Each feature has these properties:
        - area_id
        - names: the names of the base areas in the area
        - danger: the first-day rating of each elevation band (0 to 5)
        - max_danger: the highest of the three ratings
        - rated: False if the area has no rating, for example early season
        """
        source = SOURCES[center_id]
        areas = self._get(f"{source.base_url}/{source.areas_path}")
        products = {
            source.area_id(p): p
            for p in self._get(f"{source.base_url}/{source.products_path}")
            if p.get("type") == FORECAST_TYPE
        }

        features = []
        for feature in areas.get("features", []):
            properties: Dict[str, Any] = {
                "area_id": feature["id"],
                "names": [],
                "danger": None,
                "max_danger": 0,
                "rated": False,
            }
            product = products.get(feature["id"])
            if product:
                lon, lat = (feature.get("properties") or {}).get("centroid") or (0, 0)
                forecast = source.parse(product, lat, lon)
                day = forecast.danger[0] if forecast.danger else {}
                danger = {
                    b: DANGER_VALUES.get(day.get(b) or "", 0) for b in DANGER_BANDS
                }
                properties.update(
                    names=forecast.area_names,
                    danger=danger,
                    max_danger=max(danger.values()),
                    rated=has_rating(forecast),
                )
            features.append(
                {
                    "type": "Feature",
                    "id": feature["id"],
                    "geometry": {
                        "type": feature["geometry"]["type"],
                        "coordinates": _round_coordinates(
                            feature["geometry"]["coordinates"]
                        ),
                    },
                    "properties": properties,
                }
            )
        return {"type": "FeatureCollection", "features": features}
