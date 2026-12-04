"""
Cached outlook results (GET /outlook/{pid}): one row per pid and HK target
date. A row is "computing" from start_job until finish_job stores the
result (any other status, with the response body and computed_at).
"""

from datetime import date, datetime
from typing import Any, Dict, Optional

from app.config.constants import OutlookStatus
from app.db.connection import get_conn


def get(pid: str, target: date) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT pid, target_date, status, result_json, error_detail, started_at, computed_at "
            "FROM outlook_cache WHERE pid = ? AND target_date = ?",
            (pid, target.isoformat()),
        ).fetchone()
        return dict(row) if row else None


def start_job(pid: str, target: date, started_at: datetime) -> None:
    """Mark the pid's outlook for `target` as computing (keeps nothing of an
    older result)."""
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO outlook_cache (pid, target_date, status, result_json, error_detail, started_at, computed_at)
            VALUES (?, ?, ?, NULL, NULL, ?, NULL)
            ON CONFLICT(pid, target_date) DO UPDATE SET
                status = excluded.status, result_json = NULL, error_detail = NULL,
                started_at = excluded.started_at, computed_at = NULL
            """,
            (pid, target.isoformat(), OutlookStatus.COMPUTING.value, started_at.isoformat()),
        )


def finish_job(
    pid: str, target: date, status: OutlookStatus, result_json: str, computed_at: datetime,
    error_detail: Optional[str] = None,
) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE outlook_cache SET status = ?, result_json = ?, error_detail = ?, computed_at = ? "
            "WHERE pid = ? AND target_date = ?",
            (status.value, result_json, error_detail, computed_at.isoformat(), pid, target.isoformat()),
        )
