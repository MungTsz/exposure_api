"""Request and response bodies for the HTTP API."""

from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import AwareDatetime, BaseModel, Field

from app.config.constants import (
    OUTLOOK_UNIT_NOTE, PLACE_LABEL_ID_MAX_LENGTH, PLACE_LABEL_MAX_RADIUS_M, PLACE_LABEL_MIN_RADIUS_M, DayType,
    OutlookLevel, OutlookStatus, PointKind, RoutineStatus, UnavailableReason,
)
from app.outlook.compute import Entry
from app.config.io_types import PLACE_LABEL_CATEGORIES
from app.routine.detect import RoutineItem, RoutineResult

# "HH" and "HH:MM" HK local, as returned by GET /routine and GET /outlook.
HOUR_FORMAT = "%H"
CLOCK_FORMAT = "%H:%M"


class IngestRequest(BaseModel):
    pid: str
    # Raw location records; see app/pipeline/parsers for the accepted formats.
    # Only each record's time and position are read.
    features: List[Dict[str, Any]]


class IngestQueued(BaseModel):
    status: str
    batch_id: int


class BatchStatusOut(BaseModel):
    id: int
    pid: str
    status: str  # see constants.BatchStatus
    error_detail: Optional[str] = None
    hours_processed: Optional[int] = None
    rows: Optional[int] = None  # rows stored, inside and outside HK
    created_at: str
    updated_at: str


class PlaceLabelIn(BaseModel):
    contributor_id: str = Field(min_length=1, max_length=PLACE_LABEL_ID_MAX_LENGTH)
    category: Literal[PLACE_LABEL_CATEGORIES]
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    radius_m: float = Field(ge=PLACE_LABEL_MIN_RADIUS_M, le=PLACE_LABEL_MAX_RADIUS_M)
    updated_at: AwareDatetime


class PlaceLabelOut(BaseModel):
    label_id: str
    contributor_id: str
    category: str
    lat: float
    lng: float
    radius_m: float
    updated_at: datetime  # UTC


class HourlyRow(BaseModel):
    hour_start_hk: str
    start_time_hk: str
    io: str
    # "label" if a place label decided io, "inferred" if the decision tree did.
    io_source: str
    # Which branch of the decision tree decided io (constants.Reason).
    reason: Optional[str] = None
    # "stay" (one point for a whole stay) or "route" (one point of a route).
    kind: Optional[str] = None
    delta_t_hours: float
    exposure_value: Optional[float] = None
    lng: Optional[float] = None
    lat: Optional[float] = None
    # Route points: direction towards the next point, 0 = north, clockwise.
    heading_deg: Optional[float] = None
    compass: Optional[str] = None
    # Vehicle points: the road the point is on.
    road_name: Optional[str] = None
    # False = outside Hong Kong: not scored by expo_calx, exposure_value is null.
    in_hk: bool


class DayDeleted(BaseModel):
    pid: str
    date: date  # HK local
    rows_deleted: int  # 0 if the day had no data


class RoutinePoint(BaseModel):
    lng: float
    lat: float
    io: str
    kind: PointKind
    minutes: float          # stay: usual minutes in the hour; trip: this point's minutes on the latest trip
    share: float            # share of the item's time (1 for a stay)
    road_name: Optional[str] = None
    in_hk: bool             # false: outside Hong Kong, expo_calx cannot score it


class RoutineItemOut(BaseModel):
    id: str
    day_type: DayType
    kind: PointKind                  # "stay" (a place in one HK clock hour) or "route" (a whole trip)
    io: str                          # stay: its usual io; trip: the io holding most of its time
    hour_start: str                  # "HH": the stay's hour, or the hour of the trip's usual departure
    departure: Optional[str] = None  # trips: usual departure "HH:MM"
    arrival: Optional[str] = None    # trips: usual departure + usual duration
    points: List[RoutinePoint]       # stay: its median point; trip: the points of its latest occurrence
    road_names: List[str]
    occurrences: int
    needed_occurrences: int
    observed_days: int
    frequency: float
    usual_minutes: float             # median minutes (stay: in that hour; trip: door to door)

    @classmethod
    def of(cls, item: RoutineItem) -> "RoutineItemOut":
        return cls(
            id=item.id, day_type=item.day_type, kind=item.kind, io=item.io,
            hour_start=f"{item.hour_start:02d}",
            departure=item.departure.strftime(CLOCK_FORMAT) if item.departure else None,
            arrival=item.arrival.strftime(CLOCK_FORMAT) if item.arrival else None,
            points=[
                RoutinePoint(lng=p.lng, lat=p.lat, io=p.io, kind=p.kind, minutes=p.minutes, share=p.share,
                             road_name=p.road_name, in_hk=p.in_hk)
                for p in item.points
            ],
            road_names=list(item.road_names), occurrences=item.occurrences,
            needed_occurrences=item.needed_occurrences, observed_days=item.observed_days,
            frequency=item.frequency, usual_minutes=item.usual_minutes,
        )


class RoutineProgress(BaseModel):
    observed_days: int  # days of this type with any row in the lookback
    days_needed: int


class RoutineExcluded(BaseModel):
    rows_without_kind: int  # older rows stored before `kind` existed
    gap_rows: int           # rows of route points holding over max_point_minutes (GPS gaps)
    trips_too_long: int     # trips over max_trip_minutes


class RoutineOut(BaseModel):
    pid: str
    as_of: date
    day_type: DayType
    status: RoutineStatus
    lookback_first: date
    lookback_last: date
    progress: RoutineProgress
    items: List[RoutineItemOut]
    candidates: List[RoutineItemOut]  # failed only on occurrences or frequency; never used by the outlook
    excluded: RoutineExcluded

    @classmethod
    def of(cls, pid: str, r: RoutineResult) -> "RoutineOut":
        return cls(
            pid=pid, as_of=r.as_of, day_type=r.day_type, status=r.status,
            lookback_first=r.lookback_first, lookback_last=r.lookback_last,
            progress=RoutineProgress(observed_days=r.observed_days, days_needed=r.days_needed),
            items=[RoutineItemOut.of(i) for i in r.items],
            candidates=[RoutineItemOut.of(i) for i in r.candidates],
            excluded=RoutineExcluded(
                rows_without_kind=r.rows_skipped_no_kind, gap_rows=r.gap_rows_excluded,
                trips_too_long=r.trips_too_long,
            ),
        )


class OutlookUsual(BaseModel):
    occurrences: int              # settled past occurrences with exposure values
    p25: Optional[float] = None
    p50: Optional[float] = None
    p75: Optional[float] = None


class OutlookItemOut(RoutineItemOut):
    hour: Optional[str] = None    # stays: "HH" on the target date (trips: departure / arrival)
    lead_hours: float             # from when the outlook was computed to the stay's hour / the trip's departure
    usual: OutlookUsual           # stay: its exposure in that hour; trip: the whole trip
    expected: Optional[float] = None
    level: OutlookLevel
    unavailable_reason: Optional[UnavailableReason] = None
    unit_note: str = OUTLOOK_UNIT_NOTE

    @classmethod
    def of_entry(cls, e: Entry) -> "OutlookItemOut":
        base = RoutineItemOut.of(e.item).model_dump()
        return cls(
            **base,
            hour=f"{e.item.hour_start:02d}" if e.item.kind == PointKind.STAY else None,
            lead_hours=e.lead_hours,
            usual=OutlookUsual(occurrences=e.usual.occurrences, p25=e.usual.p25, p50=e.usual.p50, p75=e.usual.p75),
            expected=e.expected, level=e.level, unavailable_reason=e.reason,
        )


class OutlookSummary(BaseModel):
    counts: Dict[OutlookLevel, int]          # items per level, every level listed
    highest: Optional[OutlookLevel] = None   # highest of usual / higher / much_higher; null if none computed


class OutlookOut(BaseModel):
    pid: str
    date: date                                 # HK target day
    day_type: DayType                          # of the target day (Friday asking for Saturday: weekend)
    status: OutlookStatus
    as_of: Optional[date] = None               # HK day the routine was learnt up to (the day the job ran)
    computed_at: Optional[datetime] = None     # UTC
    unit_note: str = OUTLOOK_UNIT_NOTE
    items: List[OutlookItemOut] = []
    summary: Optional[OutlookSummary] = None
    error_detail: Optional[str] = None
