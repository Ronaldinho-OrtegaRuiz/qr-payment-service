"""Snapshots de /stats: lectura inmediata e invalidación tras escrituras."""

from __future__ import annotations

import logging
import threading
from datetime import date
from typing import Any

import psycopg
from fastapi.encoders import jsonable_encoder
from psycopg.rows import dict_row
from psycopg.types.json import Json

from app.config import Settings
from app.services.payments.repository import get_payments_timezone
from app.services.sales import repository as sales_repo
from app.services.stats.service import (
    StatsError,
    get_month_stats,
    get_year_stats,
    normalize_stats_sections,
)

logger = logging.getLogger(__name__)

_SECTION_KEYS = ("qr", "sales", "invoices", "employees", "compare")
_REFRESH_DELAY_SEC = 1.0

_compute_locks: dict[int, threading.Lock] = {}
_compute_locks_guard = threading.Lock()
_refresh_timers: dict[int, threading.Timer] = {}
_refresh_guard = threading.Lock()


def apply_stats_sections(
    payload: dict[str, Any], sections: set[str] | None
) -> dict[str, Any]:
    """Deja en null las secciones que el cliente no pidió."""
    wanted = normalize_stats_sections(sections)
    out = dict(payload)
    for key in _SECTION_KEYS:
        if key not in wanted:
            out[key] = None
    return out


def get_cached_month_stats(
    settings: Settings,
    *,
    drogueria_id: int,
    year: int,
    month: int,
    sections: set[str] | None = None,
) -> dict[str, Any]:
    normalize_stats_sections(sections)
    _require_drogueria(settings, drogueria_id)
    cached = _read_fresh(settings, drogueria_id, "month", year, month)
    if cached is not None:
        return apply_stats_sections(cached, sections)
    with _lock_for(drogueria_id):
        cached = _read_fresh(settings, drogueria_id, "month", year, month)
        if cached is not None:
            return apply_stats_sections(cached, sections)
        payload = _compute_and_store(
            settings,
            drogueria_id=drogueria_id,
            period="month",
            year=year,
            month=month,
        )
    return apply_stats_sections(payload, sections)


def get_cached_year_stats(
    settings: Settings,
    *,
    drogueria_id: int,
    year: int,
    sections: set[str] | None = None,
) -> dict[str, Any]:
    normalize_stats_sections(sections)
    _require_drogueria(settings, drogueria_id)
    cached = _read_fresh(settings, drogueria_id, "year", year, 0)
    if cached is not None:
        return apply_stats_sections(cached, sections)
    with _lock_for(drogueria_id):
        cached = _read_fresh(settings, drogueria_id, "year", year, 0)
        if cached is not None:
            return apply_stats_sections(cached, sections)
        payload = _compute_and_store(
            settings,
            drogueria_id=drogueria_id,
            period="year",
            year=year,
            month=0,
        )
    return apply_stats_sections(payload, sections)


def touch_stats_snapshots(settings: Settings, drogueria_id: int) -> None:
    """Marca snapshots viejos y agenda el recálculo. Nunca propaga errores."""
    try:
        if not (settings.database_url or "").strip():
            return
        _bump_revision(settings, int(drogueria_id))
        _schedule_refresh(settings, int(drogueria_id))
    except Exception:
        logger.exception(
            "No se pudo invalidar snapshots de stats drogueria_id=%s",
            drogueria_id,
        )


def touch_all_stats_snapshots(settings: Settings) -> None:
    """Invalidación global, p. ej. al renombrar un empleado."""
    try:
        rows = sales_repo.list_droguerias(settings)
    except Exception:
        logger.exception("No se pudieron listar droguerías para invalidar stats")
        return
    for row in rows:
        touch_stats_snapshots(settings, int(row["id"]))


def warm_current_stats_snapshots(settings: Settings) -> None:
    """Precalcula mes y año actuales para que la primera carga ya lea el snapshot."""
    try:
        if not (settings.database_url or "").strip():
            return
        today = _today()
        for row in sales_repo.list_droguerias(settings):
            drogueria_id = int(row["id"])
            try:
                get_cached_month_stats(
                    settings,
                    drogueria_id=drogueria_id,
                    year=today.year,
                    month=today.month,
                )
                get_cached_year_stats(
                    settings,
                    drogueria_id=drogueria_id,
                    year=today.year,
                )
            except Exception:
                logger.exception(
                    "No se pudo precalcular stats drogueria_id=%s", drogueria_id
                )
    except Exception:
        logger.exception("No se pudo precalcular snapshots de stats")


def _require_drogueria(settings: Settings, drogueria_id: int) -> None:
    if sales_repo.get_drogueria(settings, drogueria_id) is None:
        raise StatsError("drogueria_not_found", "Droguería no encontrada")


def _today() -> date:
    from datetime import datetime

    return datetime.now(get_payments_timezone()).date()


def _lock_for(drogueria_id: int) -> threading.Lock:
    with _compute_locks_guard:
        lock = _compute_locks.get(drogueria_id)
        if lock is None:
            lock = threading.Lock()
            _compute_locks[drogueria_id] = lock
        return lock


def _url(settings: Settings) -> str:
    url = (settings.database_url or "").strip()
    if not url:
        raise ValueError("missing_database_url")
    return url


def _read_fresh(
    settings: Settings,
    drogueria_id: int,
    period: str,
    year: int,
    month: int,
) -> dict[str, Any] | None:
    try:
        with psycopg.connect(_url(settings)) as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT s.payload
                    FROM stats_snapshots s
                    JOIN stats_snapshot_revisions r
                      ON r.drogueria_id = s.drogueria_id
                    WHERE s.drogueria_id = %s
                      AND s.period = %s
                      AND s.year = %s
                      AND s.month = %s
                      AND s.fresh
                      AND s.as_of_date = %s
                      AND s.revision = r.revision
                    """,
                    (drogueria_id, period, year, month, _today()),
                )
                rec = cur.fetchone()
    except psycopg.errors.UndefinedTable:
        return None
    except Exception:
        logger.exception("No se pudo leer snapshot de stats")
        return None
    if not rec:
        return None
    payload = rec["payload"]
    return dict(payload) if isinstance(payload, dict) else None


def _current_revision(settings: Settings, drogueria_id: int) -> int:
    with psycopg.connect(_url(settings)) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT revision
                FROM stats_snapshot_revisions
                WHERE drogueria_id = %s
                """,
                (drogueria_id,),
            )
            rec = cur.fetchone()
    return int(rec[0]) if rec else 0


def _bump_revision(settings: Settings, drogueria_id: int) -> None:
    with psycopg.connect(_url(settings)) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO stats_snapshot_revisions (drogueria_id, revision, updated_at)
                VALUES (%s, 1, now())
                ON CONFLICT (drogueria_id) DO UPDATE
                SET revision = stats_snapshot_revisions.revision + 1,
                    updated_at = now()
                """,
                (drogueria_id,),
            )
            cur.execute(
                """
                UPDATE stats_snapshots
                SET fresh = false
                WHERE drogueria_id = %s
                """,
                (drogueria_id,),
            )
        conn.commit()


def _store(
    settings: Settings,
    *,
    drogueria_id: int,
    period: str,
    year: int,
    month: int,
    revision: int,
    fresh: bool,
    payload: dict[str, Any],
) -> None:
    encoded = jsonable_encoder(payload)
    with psycopg.connect(_url(settings)) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO stats_snapshot_revisions (drogueria_id, revision, updated_at)
                VALUES (%s, %s, now())
                ON CONFLICT (drogueria_id) DO NOTHING
                """,
                (drogueria_id, revision),
            )
            cur.execute(
                """
                INSERT INTO stats_snapshots (
                  drogueria_id, period, year, month,
                  as_of_date, revision, fresh, payload, computed_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (drogueria_id, period, year, month) DO UPDATE
                SET as_of_date = EXCLUDED.as_of_date,
                    revision = EXCLUDED.revision,
                    fresh = EXCLUDED.fresh,
                    payload = EXCLUDED.payload,
                    computed_at = now()
                """,
                (
                    drogueria_id,
                    period,
                    year,
                    month,
                    _today(),
                    revision,
                    fresh,
                    Json(encoded),
                ),
            )
        conn.commit()


def _compute_payload(
    settings: Settings,
    *,
    drogueria_id: int,
    period: str,
    year: int,
    month: int,
) -> dict[str, Any]:
    if period == "month":
        return get_month_stats(
            settings,
            drogueria_id=drogueria_id,
            year=year,
            month=month,
            sections=None,
        )
    return get_year_stats(
        settings,
        drogueria_id=drogueria_id,
        year=year,
        sections=None,
    )


def _compute_and_store(
    settings: Settings,
    *,
    drogueria_id: int,
    period: str,
    year: int,
    month: int,
) -> dict[str, Any]:
    payload: dict[str, Any] | None = None
    for _ in range(2):
        try:
            revision = _current_revision(settings, drogueria_id)
        except psycopg.errors.UndefinedTable:
            return _compute_payload(
                settings,
                drogueria_id=drogueria_id,
                period=period,
                year=year,
                month=month,
            )
        payload = _compute_payload(
            settings,
            drogueria_id=drogueria_id,
            period=period,
            year=year,
            month=month,
        )
        try:
            latest = _current_revision(settings, drogueria_id)
            fresh = latest == revision
            _store(
                settings,
                drogueria_id=drogueria_id,
                period=period,
                year=year,
                month=month,
                revision=latest if not fresh else revision,
                fresh=fresh,
                payload=payload,
            )
            if fresh:
                return payload
        except Exception:
            logger.exception(
                "No se pudo guardar snapshot de stats drogueria_id=%s %s %s-%s",
                drogueria_id,
                period,
                year,
                month,
            )
            return payload
    assert payload is not None
    return payload


def _schedule_refresh(settings: Settings, drogueria_id: int) -> None:
    def _run() -> None:
        with _refresh_guard:
            _refresh_timers.pop(drogueria_id, None)
        try:
            _refresh_drogueria(settings, drogueria_id)
        except Exception:
            logger.exception(
                "No se pudo refrescar snapshots de stats drogueria_id=%s",
                drogueria_id,
            )

    with _refresh_guard:
        previous = _refresh_timers.pop(drogueria_id, None)
        if previous is not None:
            previous.cancel()
        timer = threading.Timer(_REFRESH_DELAY_SEC, _run)
        timer.daemon = True
        _refresh_timers[drogueria_id] = timer
        timer.start()


def _refresh_drogueria(settings: Settings, drogueria_id: int) -> None:
    today = _today()
    targets: set[tuple[str, int, int]] = {
        ("month", today.year, today.month),
        ("year", today.year, 0),
    }
    try:
        with psycopg.connect(_url(settings)) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT period, year, month
                    FROM stats_snapshots
                    WHERE drogueria_id = %s
                    """,
                    (drogueria_id,),
                )
                for period, year, month in cur.fetchall():
                    targets.add((str(period), int(year), int(month)))
    except psycopg.errors.UndefinedTable:
        return

    with _lock_for(drogueria_id):
        for period, year, month in sorted(targets):
            _compute_and_store(
                settings,
                drogueria_id=drogueria_id,
                period=period,
                year=year,
                month=month,
            )
