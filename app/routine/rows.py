"""
hourly_exposure rows -> Row, and the pipeline points they came from.

The pipeline cuts each point at HK clock hours (time_split.split_by_hour),
so one point is one or more consecutive rows with the same io, kind and
position, each later one starting exactly on the hour where the previous
ended. Joining them again gives each point's full duration, which is what
"a stay of 20 min+" and "a route point holding over 15 min" are about.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from app.config import io_types as io_cfg
from app.config import routine as cfg
from app.config.constants import HK_HOUR_FORMAT, HK_TIME_FORMAT, IoSource, PointKind

# Rows of one point meet at an hour boundary to within this (start_time_hk
# has whole seconds).
JOIN_TOLERANCE = timedelta(seconds=1)
SECONDS_PER_MINUTE = 60.0


@dataclass(frozen=True)
class Row:
    """One hourly_exposure row. Times are HK local, naive."""

    start: datetime
    end: datetime
    hour: datetime          # hour_start_hk
    io: str
    io_source: str
    reason: Optional[str]   # NULL on rows stored before the column existed
    kind: PointKind
    lng: float
    lat: float
    road_name: Optional[str]
    exposure_value: Optional[float]
    in_hk: bool

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / SECONDS_PER_MINUTE


@dataclass(frozen=True)
class RowPoint:
    """A pipeline point, rebuilt from its rows (time-ordered)."""

    rows: Tuple[Row, ...]

    @property
    def first(self) -> Row:
        return self.rows[0]

    @property
    def start(self) -> datetime:
        return self.rows[0].start

    @property
    def end(self) -> datetime:
        return self.rows[-1].end

    @property
    def io(self) -> str:
        return self.first.io

    @property
    def kind(self) -> PointKind:
        return self.first.kind

    @property
    def lng(self) -> float:
        return self.first.lng

    @property
    def lat(self) -> float:
        return self.first.lat

    @property
    def road_name(self) -> Optional[str]:
        return self.first.road_name

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / SECONDS_PER_MINUTE

    @property
    def is_place(self) -> bool:
        """A stay long enough to be a place (it delimits trips)."""
        return self.kind == PointKind.STAY and self.minutes >= cfg.TRIP_MIN_STAY_MINUTES

    @property
    def is_gap(self) -> bool:
        """A route point holding too long: a GPS gap, not a real place. An
        MTR point (an underground ride, GPS dark by nature) has its own,
        longer limit."""
        if self.kind != PointKind.ROUTE:
            return False
        limit = cfg.MAX_MTR_POINT_MINUTES if self.io == io_cfg.MTR else cfg.MAX_POINT_MINUTES
        return self.minutes > limit


def parse_rows(records: Iterable[Dict[str, Any]]) -> Tuple[List[Row], int]:
    """Rows sorted by start, and how many records were skipped because
    their `kind` is NULL (stored before that column existed)."""
    rows, skipped = [], 0
    for r in records:
        if r.get("kind") is None:
            skipped += 1
            continue
        start = datetime.strptime(r["start_time_hk"], HK_TIME_FORMAT)
        rows.append(Row(
            start=start,
            end=start + timedelta(hours=r["delta_t_hours"]),
            hour=datetime.strptime(r["hour_start_hk"], HK_HOUR_FORMAT),
            io=r["io"],
            io_source=r.get("io_source") or IoSource.INFERRED.value,
            reason=r.get("reason"),
            kind=PointKind(r["kind"]),
            lng=r["lng"],
            lat=r["lat"],
            road_name=r.get("road_name"),
            exposure_value=r.get("exposure_value"),
            in_hk=bool(r.get("in_hk", True)),
        ))
    rows.sort(key=lambda row: row.start)
    return rows, skipped


def _continues(point_rows: Sequence[Row], row: Row) -> bool:
    last = point_rows[-1]
    return (
        (row.io, row.kind, row.lng, row.lat) == (last.io, last.kind, last.lng, last.lat)
        and abs(row.start - last.end) <= JOIN_TOLERANCE
        and row.start == row.hour
    )


def build_points(rows: Sequence[Row]) -> List[RowPoint]:
    """Join the hourly rows of each point again (rows must be sorted)."""
    points: List[List[Row]] = []
    for row in rows:
        if points and _continues(points[-1], row):
            points[-1].append(row)
        else:
            points.append([row])
    return [RowPoint(tuple(p)) for p in points]
