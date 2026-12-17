"""Employees catalog and schedule cells (only saved days exist)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from psycopg import errors as pg_errors

from app.config import Settings
from app.services.sales.repository import get_drogueria
from app.services.schedule import repository as repo
from app.services.schedule.slots import get_slot, schedule_count, schedule_slot_defs

MAX_RANGE_DAYS = 92
MAX_BATCH = 100


class ScheduleError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise TypeError(f"unexpected date: {type(value)!r}")


def _require_drogueria(settings: Settings, drogueria_id: int) -> dict[str, Any]:
    drogueria = get_drogueria(settings, drogueria_id)
    if drogueria is None:
        raise ScheduleError("drogueria_not_found", "Drogueria not found")
    return drogueria


def _normalize_name(raw: Any) -> str:
    return str(raw or "").strip()


def list_employees_dto(
    settings: Settings, *, q: str | None = None
) -> list[dict[str, Any]]:
    return [
        {"id": int(r["id"]), "name": r["name"]}
        for r in repo.list_employees(settings, q=q)
    ]


def create_employee(settings: Settings, name: str) -> dict[str, Any]:
    clean = _normalize_name(name)
    if not clean:
        raise ScheduleError("invalid_name", "name is empty")
    try:
        rec = repo.insert_employee(settings, clean)
    except pg_errors.UniqueViolation as e:
        raise ScheduleError(
            "duplicate_employee", "employee name already exists"
        ) from e
    return {"id": int(rec["id"]), "name": rec["name"]}


def rename_employee(
    settings: Settings, employee_id: int, name: str
) -> dict[str, Any]:
    clean = _normalize_name(name)
    if not clean:
        raise ScheduleError("invalid_name", "name is empty")
    try:
        rec = repo.update_employee_name(settings, employee_id, clean)
    except pg_errors.UniqueViolation as e:
        raise ScheduleError(
            "duplicate_employee", "employee name already exists"
        ) from e
    if rec is None:
        raise ScheduleError("employee_not_found", "Employee not found")
    return {"id": int(rec["id"]), "name": rec["name"]}


def _check_range(date_from: date, date_to: date) -> None:
    if date_from > date_to:
        raise ScheduleError("invalid_range", "date_from cannot be after date_to")
    if (date_to - date_from).days + 1 > MAX_RANGE_DAYS:
        raise ScheduleError(
            "range_too_long",
            f"Range cannot exceed {MAX_RANGE_DAYS} days",
        )


def _check_slot(drogueria_id: int, shift_count: int, slot_no: int) -> dict[str, Any]:
    slot = get_slot(drogueria_id, shift_count, slot_no)
    if slot is None:
        n = schedule_count(drogueria_id, shift_count)
        raise ScheduleError(
            "invalid_shift",
            f"shift_no must be between 1 and {n}",
        )
    return slot


def _apply_slot(
    settings: Settings,
    *,
    drogueria_id: int,
    work_date: date,
    slot: dict[str, Any],
    employee_id: int | None,
) -> None:
    for leg in slot["legs"]:
        day = work_date + timedelta(days=int(leg["day_offset"]))
        shift_no = int(leg["shift_no"])
        if employee_id is None:
            repo.delete_assignment(
                settings,
                drogueria_id=drogueria_id,
                work_date=day,
                shift_no=shift_no,
            )
        else:
            repo.upsert_assignment(
                settings,
                drogueria_id=drogueria_id,
                work_date=day,
                shift_no=shift_no,
                employee_id=employee_id,
            )


def _apply_extra(
    settings: Settings,
    *,
    drogueria_id: int,
    work_date: date,
    employee_id: int | None,
    extra_type: str = "t3",
) -> None:
    if extra_type not in ("t2", "t3"):
        raise ScheduleError("invalid_extra_type", "extra_type must be 't2' or 't3'")
    if employee_id is None:
        repo.delete_extra(
            settings,
            drogueria_id=drogueria_id,
            work_date=work_date,
            extra_type=extra_type,
        )
    else:
        repo.upsert_extra(
            settings,
            drogueria_id=drogueria_id,
            work_date=work_date,
            employee_id=employee_id,
            extra_type=extra_type,
        )


def list_schedule_range(
    settings: Settings,
    *,
    drogueria_id: int,
    date_from: date,
    date_to: date,
) -> dict[str, Any]:
    drogueria = _require_drogueria(settings, drogueria_id)
    _check_range(date_from, date_to)
    shift_count = int(drogueria["shift_count"])
    defs = schedule_slot_defs(drogueria_id, shift_count)
    extra_span = max(int(leg["day_offset"]) for slot in defs for leg in slot["legs"])
    rows = repo.list_assignments(
        settings,
        drogueria_id=drogueria_id,
        date_from=date_from,
        date_to=date_to + timedelta(days=extra_span),
    )
    by_cell: dict[tuple[date, int], dict[str, Any]] = {}
    for row in rows:
        key = (_as_date(row["work_date"]), int(row["shift_no"]))
        by_cell[key] = {
            "employee_id": int(row["employee_id"]),
            "employee": row["employee"],
        }

    extra_rows = repo.list_extras(
        settings,
        drogueria_id=drogueria_id,
        date_from=date_from,
        date_to=date_to,
    )
    by_extra_t2: dict[date, dict[str, Any]] = {}
    by_extra_t3: dict[date, dict[str, Any]] = {}
    for row in extra_rows:
        d = _as_date(row["work_date"])
        extra_data = {
            "employee_id": int(row["employee_id"]),
            "employee": row["employee"],
        }
        if row.get("extra_type") == "t2":
            by_extra_t2[d] = extra_data
        else:
            by_extra_t3[d] = extra_data

    days: list[dict[str, Any]] = []
    cursor = date_from
    while cursor <= date_to:
        shifts = []
        for slot in defs:
            first = slot["legs"][0]
            cell = by_cell.get(
                (cursor + timedelta(days=int(first["day_offset"])), int(first["shift_no"]))
            )
            shifts.append(
                {
                    "shift_no": slot["slot_no"],
                    "employee_id": cell["employee_id"] if cell else None,
                    "employee": cell["employee"] if cell else None,
                }
            )
        ex_t2 = by_extra_t2.get(cursor)
        ex_t3 = by_extra_t3.get(cursor)
        days.append(
            {
                "date": cursor,
                "shifts": shifts,
                "extra_t2": {
                    "employee_id": ex_t2["employee_id"] if ex_t2 else None,
                    "employee": ex_t2["employee"] if ex_t2 else None,
                },
                "extra_t3": {
                    "employee_id": ex_t3["employee_id"] if ex_t3 else None,
                    "employee": ex_t3["employee"] if ex_t3 else None,
                },
            }
        )
        cursor += timedelta(days=1)

    return {
        "drogueria_id": drogueria_id,
        "shift_count": shift_count,
        "schedule_count": len(defs),
        "date_from": date_from,
        "date_to": date_to,
        "days": days,
    }


def _day_after_write(
    settings: Settings, *, drogueria_id: int, work_date: date
) -> dict[str, Any]:
    payload = list_schedule_range(
        settings,
        drogueria_id=drogueria_id,
        date_from=work_date,
        date_to=work_date,
    )
    return payload["days"][0]


def assign_shift(
    settings: Settings,
    *,
    drogueria_id: int,
    work_date: date,
    shift_no: int,
    employee_id: int,
) -> dict[str, Any]:
    drogueria = _require_drogueria(settings, drogueria_id)
    shift_count = int(drogueria["shift_count"])
    slot = _check_slot(drogueria_id, shift_count, shift_no)
    if repo.get_employee(settings, employee_id) is None:
        raise ScheduleError("employee_not_found", "Employee not found")
    try:
        _apply_slot(
            settings,
            drogueria_id=drogueria_id,
            work_date=work_date,
            slot=slot,
            employee_id=employee_id,
        )
    except pg_errors.ForeignKeyViolation as e:
        raise ScheduleError("employee_not_found", "Employee not found") from e
    return _day_after_write(
        settings, drogueria_id=drogueria_id, work_date=work_date
    )


def clear_shift(
    settings: Settings,
    *,
    drogueria_id: int,
    work_date: date,
    shift_no: int,
) -> dict[str, Any]:
    drogueria = _require_drogueria(settings, drogueria_id)
    slot = _check_slot(drogueria_id, int(drogueria["shift_count"]), shift_no)
    _apply_slot(
        settings,
        drogueria_id=drogueria_id,
        work_date=work_date,
        slot=slot,
        employee_id=None,
    )
    return _day_after_write(
        settings, drogueria_id=drogueria_id, work_date=work_date
    )


def assign_extra(
    settings: Settings,
    *,
    drogueria_id: int,
    work_date: date,
    employee_id: int,
    extra_type: str = "t3",
) -> dict[str, Any]:
    _require_drogueria(settings, drogueria_id)
    if repo.get_employee(settings, employee_id) is None:
        raise ScheduleError("employee_not_found", "Employee not found")
    try:
        _apply_extra(
            settings,
            drogueria_id=drogueria_id,
            work_date=work_date,
            employee_id=employee_id,
            extra_type=extra_type,
        )
    except pg_errors.ForeignKeyViolation as e:
        raise ScheduleError("employee_not_found", "Employee not found") from e
    return _day_after_write(
        settings, drogueria_id=drogueria_id, work_date=work_date
    )


def clear_extra(
    settings: Settings,
    *,
    drogueria_id: int,
    work_date: date,
    extra_type: str = "t3",
) -> dict[str, Any]:
    _require_drogueria(settings, drogueria_id)
    _apply_extra(
        settings,
        drogueria_id=drogueria_id,
        work_date=work_date,
        employee_id=None,
        extra_type=extra_type,
    )
    return _day_after_write(
        settings, drogueria_id=drogueria_id, work_date=work_date
    )


def save_schedule_batch(
    settings: Settings,
    *,
    drogueria_id: int,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    if not items:
        raise ScheduleError("empty_batch", "Send at least one item")
    if len(items) > MAX_BATCH:
        raise ScheduleError("batch_too_long", f"Maximum {MAX_BATCH} items")
    drogueria = _require_drogueria(settings, drogueria_id)
    shift_count = int(drogueria["shift_count"])
    dates: list[date] = []
    for i, item in enumerate(items):
        work_date = item["work_date"]
        extra_type = item.get("extra_type")
        employee_id = item.get("employee_id")
        try:
            if employee_id is not None and repo.get_employee(
                settings, int(employee_id)
            ) is None:
                raise ScheduleError(
                    "employee_not_found",
                    f"Item {i + 1}: employee not found",
                )
            if extra_type is not None:
                if extra_type not in ("t2", "t3"):
                    raise ScheduleError(
                        "invalid_extra_type",
                        f"Item {i + 1}: extra_type must be 't2' or 't3'",
                    )
                if item.get("shift_no") is not None:
                    raise ScheduleError(
                        "invalid_extra",
                        f"Item {i + 1}: extra items must not include shift_no",
                    )
                _apply_extra(
                    settings,
                    drogueria_id=drogueria_id,
                    work_date=work_date,
                    employee_id=int(employee_id) if employee_id is not None else None,
                    extra_type=extra_type,
                )
            else:
                if item.get("shift_no") is None:
                    raise ScheduleError(
                        "invalid_shift",
                        f"Item {i + 1}: shift_no is required (or set extra_type)",
                    )
                slot = _check_slot(drogueria_id, shift_count, int(item["shift_no"]))
                _apply_slot(
                    settings,
                    drogueria_id=drogueria_id,
                    work_date=work_date,
                    slot=slot,
                    employee_id=int(employee_id) if employee_id is not None else None,
                )
        except ScheduleError:
            raise
        except pg_errors.ForeignKeyViolation as e:
            raise ScheduleError(
                "employee_not_found",
                f"Item {i + 1}: employee not found",
            ) from e
        dates.append(work_date)
    return list_schedule_range(
        settings,
        drogueria_id=drogueria_id,
        date_from=min(dates),
        date_to=max(dates),
    )
