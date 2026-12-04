from os import environ
from fastapi import FastAPI
from fastapi import HTTPException
from fastapi import Depends
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import make_asgi_app, Counter


import secrets

from pydantic import BaseModel
from pydantic import EmailStr
from s3records import S3Records
from datetime import datetime
from typing import Optional
from typing import List, Union
from cachetools import func


import avalanche
import avid

S3_STORE = environ.get("S3_STORE", "s3://avymail/records.txt")


@func.ttl_cache(maxsize=1, ttl=3600)
def get_avalanche_api() -> avalanche.AvalancheAPI:
    return avalanche.AvalancheAPI()


class Recipient(BaseModel):
    email: EmailStr
    center_id: str
    zone_id: str
    data_last_updated_time: Optional[datetime]


class Subscription(BaseModel):
    """A request to subscribe.

    For a center in avid.SOURCES, the request has a point and a label, and the
    server assigns the zone_id. For other centers, the request has a zone_id.
    """

    email: EmailStr
    center_id: str
    zone_id: Optional[str]
    lat: Optional[float]
    lon: Optional[float]
    label: Optional[str]


# Limits for subscriptions to centers with dynamic forecast areas.
MAX_LABEL_CHARS = 40
MAX_POINTS_PER_EMAIL = 10
# Two points closer than about 10 m are the same point.
SAME_POINT_DECIMALS = 4


app = FastAPI()
metrics_app = make_asgi_app()
app.mount("/metrics", metrics_app)

CORS_ORIGINS = [
    "https://anthonycannistra.com",
    "http://anthonycannistra.com",
    "http://localhost",
    "http://localhost:8080",
    "https://avy.email",
    "http://avy.email",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def find_record(r: Recipient, db: S3Records) -> int:
    """Return the index of the record with the same email, center and zone.

    Raise ValueError if there is no such record. Records can have other
    fields (for example data_last_updated_time, lat and label), so compare
    only the fields that identify a subscription.
    """
    key = (r.email, r.center_id, str(r.zone_id))
    for idx, d in enumerate(db.data):
        if (d.get("email"), d.get("center_id"), str(d.get("zone_id"))) == key:
            return idx
    raise ValueError(f"{key} not found")


def clean_label(label: Optional[str]) -> str:
    """Return the label on one line, or raise HTTPException if it is not valid."""
    text = " ".join((label or "").split())
    if not text:
        raise HTTPException(status_code=422, detail="Give a name for the location.")
    if len(text) > MAX_LABEL_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"The location name can have {MAX_LABEL_CHARS} characters at most.",
        )
    return text


def new_point_record(s: Subscription, db: S3Records) -> dict:
    """Return a record for a point subscription, or raise HTTPException."""
    if s.lat is None or s.lon is None:
        raise HTTPException(status_code=422, detail="Select a location on the map.")
    if not (-90 <= s.lat <= 90 and -180 <= s.lon <= 180):
        raise HTTPException(status_code=422, detail="The location is not valid.")
    label = clean_label(s.label)

    lat = round(s.lat, 6)
    lon = round(s.lon, 6)
    points = [
        d
        for d in db.data
        if d.get("email") == s.email and d.get("center_id") in avid.SOURCES
    ]
    if len(points) >= MAX_POINTS_PER_EMAIL:
        raise HTTPException(
            status_code=409,
            detail=f"An email address can have {MAX_POINTS_PER_EMAIL} locations at most.",
        )
    for d in points:
        if (
            d["center_id"] == s.center_id
            and round(float(d["lat"]), SAME_POINT_DECIMALS)
            == round(lat, SAME_POINT_DECIMALS)
            and round(float(d["lon"]), SAME_POINT_DECIMALS)
            == round(lon, SAME_POINT_DECIMALS)
        ):
            raise HTTPException(status_code=409, detail="Record already exists.")

    if not get_avid_api().is_in_area(s.center_id, lat, lon):
        raise HTTPException(
            status_code=422,
            detail="The location is not in a forecast area of this center.",
        )

    return {
        "email": s.email,
        "center_id": s.center_id,
        "zone_id": f"{s.center_id.lower()}-{secrets.token_hex(4)}",
        "lat": lat,
        "lon": lon,
        "label": label,
        "data_last_updated_time": None,
    }


@app.post("/add", status_code=201)
def add_recipient(s: Subscription):
    db = S3Records(S3_STORE)

    if s.center_id in avid.SOURCES:
        record = new_point_record(s, db)
    else:
        if not s.zone_id:
            raise HTTPException(status_code=422, detail="Select a zone.")
        r = Recipient(
            email=s.email,
            center_id=s.center_id,
            zone_id=s.zone_id,
            data_last_updated_time=None,
        )
        try:
            find_record(r, db)
        except ValueError:
            record = r.dict()
        else:
            raise HTTPException(status_code=409, detail="Record already exists.")

    db.data.append(record)
    db.save()
    return {"message": "success", "recipient": record}


@app.get("/remove", status_code=200)
@app.post("/remove", status_code=200)
async def remove_recipient(r: Recipient = Depends()):
    db = S3Records(S3_STORE)
    try:
        idx = find_record(r, db)
        del db.data[idx]
        db.save()
    except ValueError:
        raise HTTPException(status_code=404, detail=f"{r.json()} not found")

    return {"message": "success"}


@app.get("/subs")
async def remove_recipient(email: str):
    db = S3Records(S3_STORE)
    relevant_records = [r for r in db.data if r["email"] == email]
    return relevant_records


SUPPORTED_ZONES = set(
    [
        "Northwest Avalanche Center",
        "Central Oregon Avalanche Center",
        "Sawtooth Avalanche Center",
        "Bridger-Teton Avalanche Center",
        "Mount Washington Avalanche Center",
        "Sierra Avalanche Center",
        "Flathead Avalanche Center",
        "Idaho Panhandle Avalanche Center",
        "Payette Avalanche Center",
        "Bridgeport Avalanche Center",
        "Sawtooth Avalanche Center",
        "Mount Shasta Avalanche Center",
        "Eastern Sierra Avalanche Center",
        "West Central Montana Avalanche Center",
        "Wallowa Avalanche Center",
        "Valdez Avalanche Center",
        "Hatcher Pass Avalanche Center",
        "Chugach National Forest Avalanche Center",
    ]
)


@func.ttl_cache(maxsize=1, ttl=3600)
def get_avid_api() -> avid.AvidAPI:
    return avid.AvidAPI()


# Centers with dynamic forecast areas. A subscription to one of these is a
# point on a map, so these centers have no zone list. See avid.py.
DYNAMIC_CENTERS = {
    s.center_name: {
        "center_id": s.center_id,
        "center_name": s.center_name,
        "zones": [],
        "dynamic": True,
    }
    for s in avid.SOURCES.values()
}


@app.get("/zones")
async def zones():
    a = get_avalanche_api()
    result = {k: v for k, v in a.centers.items() if k in SUPPORTED_ZONES}
    result.update(DYNAMIC_CENTERS)
    return result


@app.get("/areas/{center_id}")
def areas(center_id: str):
    """Return today's forecast areas of a dynamic center, as GeoJSON.

    The signup map shows these areas. The browser cannot get them from the
    center, because the center's API does not allow cross-origin requests.
    """
    if center_id not in avid.SOURCES:
        raise HTTPException(status_code=404, detail=f"{center_id} not found.")
    return get_avid_api().area_map(center_id)


emails_sent_counter = Counter("emails_sent_total", "number of emails sent")


@app.post("/emails_sent", status_code=200)
async def emails_sent(n: int):
    emails_sent_counter.inc(n)
