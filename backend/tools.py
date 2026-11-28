# backend/tools.py
"""
SimePhony business rules and database operations: the one place that changes a case.

Follows the web app's model (backend/demo_api):
  - time comes from the demo clock (real time + app_meta.clock_offset_days), timestamps are UTC "...000Z"
  - visits and repairs start at fixed Malaysia-time blocks (config.SLOT_TIMES, 2 h each, no Sundays,
    14-day window); a booking is a row in `slots` linked to the case
  - visits go to in-house technicians; repairs follow config.REPAIR_PLAN (duration, trade and
    whether a subcontractor does it)

Callers:
  - LangGraph agents import this module directly.
  - mcp_server.py exposes the agent-facing tools (not the human decisions) to MCP clients.
  - demo_api/workflow.py (the web app) calls these inside each request's transaction (use_connection).

Write tools return {"ok": False, "error": "..."} instead of raising when a business rule blocks
the action (wrong status, technician busy, outside grace period), so an agent can react.
"""
import base64
import functools
import json
import logging
import math
import os
import re
import smtplib
import sqlite3
import sys
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from email.message import EmailMessage
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path
from typing import Optional

import numpy as np
from dotenv import load_dotenv

load_dotenv()

import db
import email_render
from calendar_utils import calendar_url
if str(db.ROOT) not in sys.path:
    sys.path.insert(0, str(db.ROOT))
from demo_api import config
from demo_api.analytics import cluster_confidence
from demo_api.migrate import migrate
from demo_api.timeutil import add_days, days_between, demo_now, fmt_date, fmt_datetime, local_day, norm, parse, slot_iso

ROOT = db.ROOT
UPLOADS_DIR = ROOT / os.getenv("UPLOADS_DIR", "uploads")
RULES_PATH = config.RULES_PATH

PHOTO_KINDS = ("original", "reopen", "verdict", "repair", "verification")
MAX_PHOTO_BYTES = 15 * 1024 * 1024
SDP_SIGNER = f"{config.SDP_STAFF_NAME}, {config.SDP_STAFF_TITLE}"
log = logging.getLogger("simephony.tools")


class ToolError(Exception):
    """A business-rule failure, returned to the caller as {"ok": False, "error": ...}."""


def _returns_errors(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError as e:
            return {"ok": False, "error": str(e)}
    return wrapper


def load_rules() -> dict:
    """rules.yaml as a dict (loaded once by demo_api.config; restart to pick up edits)."""
    return config.RULES


# ---------- database access ----------

_ready_dbs: set[str] = set()
_shared_conn: ContextVar[Optional[sqlite3.Connection]] = ContextVar("tools_shared_conn", default=None)


@contextmanager
def use_connection(conn: sqlite3.Connection):
    """Run tool calls inside the caller's open transaction (the web app's request), so one request is one
    transaction: the tools then neither commit nor close, and a later failure rolls everything back."""
    token = _shared_conn.set(conn)
    try:
        yield
    finally:
        _shared_conn.reset(token)


@contextmanager
def _connect():
    """The caller's transaction (use_connection), or a new one on the live DB. The first own connection per
    DB file applies schema.sql and the web app's migrations, so agents work without starting FastAPI."""
    shared = _shared_conn.get()
    if shared is not None:
        yield shared
        return
    key = str(db.current_db_path())
    if key not in _ready_dbs:
        db.ensure_db()
        with db.get_conn() as conn:
            migrate(conn)
        _ready_dbs.add(key)
    with db.get_conn() as conn:
        yield conn


def _now(conn: sqlite3.Connection) -> str:
    """The same demo clock as the web app: real time plus the days skipped with "Skip days"."""
    return demo_now(conn)


def _emit(conn: sqlite3.Connection, case_id: Optional[str], event_type: str, message: str,
          agent: Optional[str] = None, **payload) -> str:
    """Write a case_events row. `message` is what the timeline and SDP trace pages show."""
    if event_type == "agent.step":
        from agents.telemetry import current_telemetry, record_agent_step_event, telemetry_payload

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        telemetry = telemetry_payload(current_telemetry())
        merged = {}
        for k in set(telemetry) | set(data):
            v_data = data.get(k)
            v_telemetry = telemetry.get(k)
            if v_data is not None and v_telemetry is not None:
                if isinstance(v_data, dict) and isinstance(v_telemetry, dict):
                    merged[k] = {**v_telemetry, **v_data}
                else:
                    merged[k] = v_data
            elif v_data is not None:
                merged[k] = v_data
            else:
                merged[k] = v_telemetry

        # A score only when one was given: a rule-based step has no model, so no confidence to show
        confidence = merged.get("confidence_score")
        try:
            confidence = float(confidence) if confidence is not None else None
        except (ValueError, TypeError):
            confidence = None
        merged["confidence_score"] = confidence

        reasoning = merged.get("reasoning")
        # A step whose model ran is the AI's work: label it so, not as a rule-based assessment.
        default_rule = (f"{agent or 'Agent'} AI assessment ({merged['model']})" if merged.get("model")
                        else f"Rule-based {agent or 'agent'} assessment")
        if reasoning is None:
            reasoning = {
                "matched_rule": default_rule,
                "evidence": message,
                "related_cases": [],
            }
        elif isinstance(reasoning, str):
            reasoning = {
                "matched_rule": reasoning,
                "evidence": message,
                "related_cases": [],
            }
        elif isinstance(reasoning, dict):
            if not reasoning.get("matched_rule") and not reasoning.get("evidence"):
                reasoning["matched_rule"] = default_rule
                reasoning["evidence"] = message
        merged["reasoning"] = reasoning

        payload["data"] = {**merged, "telemetry": dict(merged)}
        payload["telemetry"] = dict(merged)
        record_agent_step_event()
        print(f"DEBUG TELEMETRY: case={case_id}, reasoning={reasoning}, confidence={confidence}")
    event_id = db.next_record_id(conn, "case_events")
    body = {"message": message, **({"agent": agent} if agent else {}), **payload}
    int_id = int(re.sub(r"\D", "", event_id) or 0)
    try:
        conn.execute(
            "INSERT INTO case_events (event_id, case_id, type, payload, created_at, id) VALUES (?, ?, ?, ?, ?, ?)",
            (event_id, case_id, event_type, json.dumps(body), _now(conn), int_id),
        )
    except sqlite3.OperationalError:
        conn.execute(
            "INSERT INTO case_events (event_id, case_id, type, payload, created_at) VALUES (?, ?, ?, ?, ?)",
            (event_id, case_id, event_type, json.dumps(body), _now(conn)),
        )
    return event_id


def _next_id(conn: sqlite3.Connection, table: str, column: str, prefix: str, width: int) -> str:
    db.lock_for_write(conn)  # read the highest ID and insert the next one atomically (see db.lock_for_write)
    rows = conn.execute(f"SELECT {column} AS v FROM {table} WHERE {column} LIKE ?", (f"{prefix}-%",)).fetchall()
    n = max((int(m.group(1)) for r in rows if (m := re.match(rf"{prefix}-(\d+)$", r["v"]))), default=0)
    return f"{prefix}-{n + 1:0{width}d}"


def _get_case(conn: sqlite3.Connection, case_id: str) -> dict:
    row = conn.execute("SELECT * FROM cases WHERE case_id = ?", (case_id,)).fetchone()
    if row is None:
        raise ToolError(f"Case {case_id!r} not found")
    return dict(row)


def _require_status(case: dict, allowed: tuple, action: str, message: Optional[str] = None) -> None:
    """`message` is the wording shown to people in the web app; agents get the technical one."""
    if case["status"] not in allowed:
        raise ToolError(message or f"Cannot {action}: case {case['case_id']} is {case['status']} (needs {' / '.join(allowed)})")


def _unit(conn: sqlite3.Connection, unit_id: str) -> dict:
    return dict(conn.execute("SELECT * FROM units WHERE unit_id = ?", (unit_id,)).fetchone())


def _workers(conn: sqlite3.Connection) -> list[dict]:
    return [
        {**dict(r), "skills": json.loads(r["skills"]), "blocks": json.loads(r["blocks"]), "kind": r["kind"] or "technician"}
        for r in conn.execute("SELECT * FROM technicians")
    ]


def _worker(conn: sqlite3.Connection, worker_id: Optional[str]) -> Optional[dict]:
    return next((w for w in _workers(conn) if w["technician_id"] == worker_id), None)


def _worker_label(w: dict) -> str:
    return f"{w['name']} ({w['company']})" if w.get("company") else w["name"]


def _calendar_event(conn: sqlite3.Connection, case: dict) -> Optional[dict]:
    """Return the active scheduled visit or repair for a case, including its recipients."""
    kind = JOB_KIND.get(case["status"])
    if kind is None:
        return None
    rows = conn.execute(
        """SELECT s.start_at, s.end_at, s.technician_id, t.name, t.email
           FROM slots s JOIN technicians t ON t.technician_id = s.technician_id
           WHERE s.case_id = ? AND s.kind = ? ORDER BY s.start_at, s.end_at""",
        (case["case_id"], kind),
    ).fetchall()
    if not rows:
        return None
    buyer = conn.execute("SELECT name, email FROM buyers WHERE buyer_id = ?", (case["buyer_id"],)).fetchone()
    start = min((row["start_at"] for row in rows), key=parse)
    ends = [row["end_at"] for row in rows if row["end_at"]]
    end = max(ends, key=parse) if ends else None
    technicians = {
        row["technician_id"]: {"technician_id": row["technician_id"], "name": row["name"], "email": row["email"]}
        for row in rows
    }
    unit = conn.execute("SELECT unit_id FROM units WHERE unit_id = ?", (case["unit_id"],)).fetchone()
    job = "Repair" if kind == "repair" else JOB_NAME[case["status"]].title()
    description = f"Case: {case['case_id']}\nUnit: {unit['unit_id'] if unit else case['unit_id']}"
    if case.get("summary"):
        description += f"\nDefect: {case['summary']}"
    return {
        "case_id": case["case_id"],
        "kind": kind,
        "job": job,
        "summary": f"SDP {job} - Case {case['case_id']}",
        "start": start,
        "end": end,
        "description": description,
        "buyer": dict(buyer) if buyer else None,
        "technicians": list(technicians.values()),
    }


def get_calendar_event(case_id: str) -> Optional[dict]:
    """Get the current scheduled job for the downloadable case calendar event."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        return _calendar_event(conn, case)


def _calendar_email_body(body: str, case_id: str, event: Optional[dict]) -> str:
    if event is None:
        return body
    return f"{body.rstrip()}\n\nAdd to Calendar: {calendar_url(case_id)}"


def _send_calendar_invite_if_standalone(case_id: str) -> None:
    if os.getenv("GOOGLE_CALENDAR_CREATE_EVENT", "false").lower() != "true":
        return
    if _shared_conn.get() is not None:
        return
    try:
        from calendar_service import create_booking_invitation

        create_booking_invitation(case_id)
    except Exception as e:
        print(f"⚠️ Calendar API failed, falling back to .ics: {e}")


_create_calendar_invitation_if_standalone = _send_calendar_invite_if_standalone


# ---------- scheduling rules (same as demo_api/agents.py) ----------

def _upcoming_slots(now: str, days: int = config.BOOKING_WINDOW_DAYS) -> list[str]:
    """Bookable start times: config.SLOT_TIMES (Malaysia time) on the next `days` non-Sunday days."""
    out = []
    for d in range(1, days + 4):
        day = local_day(add_days(now, d))
        if datetime.fromisoformat(f"{day}T12:00:00+08:00").weekday() == 6:
            continue
        out.extend(slot_iso(day, t) for t in config.SLOT_TIMES)
        if len(out) >= days * len(config.SLOT_TIMES):
            break
    return out


def _bookings(conn: sqlite3.Connection, ignore_case: Optional[str] = None, ignore_kind: Optional[str] = None) -> list[dict]:
    rows = conn.execute("SELECT technician_id, case_id, kind, start_at, end_at FROM slots WHERE case_id IS NOT NULL AND kind NOT GLOB '*_done'").fetchall()
    return [
        {"technician_id": r["technician_id"], "start": parse(r["start_at"]), "end": parse(r["end_at"])}
        for r in rows
        if not (ignore_case and r["case_id"] == ignore_case and r["kind"] == ignore_kind)
    ]


def _busy(bookings: list[dict], worker_id: str, start: str) -> bool:
    s, e = parse(start), parse(add_days(start, config.SLOT_HOURS / 24))
    return any(b["technician_id"] == worker_id and b["start"] < e and b["end"] > s for b in bookings)


def _visit_technicians(workers: list[dict], category: Optional[str], block: str) -> list[dict]:
    """In-house technicians covering the block with a skill for the category."""
    skills = set(config.skills_for(category)) if category else None
    return [w for w in workers if w["kind"] == "technician" and block in w["blocks"] and (skills is None or skills & set(w["skills"]))]


def _repair_plan(category: Optional[str]) -> dict:
    return config.REPAIR_PLAN.get(category, config.REPAIR_PLAN["other"])


def _case_repair_plan(case: dict) -> dict:
    """The category's repair plan, using the case's own estimate (set_repair_estimate) when it has one."""
    plan = dict(_repair_plan(case.get("category")))
    if case.get("repair_hours"):
        plan["hours"] = case["repair_hours"]
        if case.get("repair_estimate_reason"):
            plan["estimate_reason"] = case["repair_estimate_reason"]
    return plan


def _repairers(workers: list[dict], category: Optional[str], block: str) -> list[dict]:
    """Workers for the category's repair plan; the planned kind (subcontractor / technician) first."""
    plan = _repair_plan(category)
    fits = [w for w in workers if block in w["blocks"] and set(w["skills"]) & set(plan["skills"])]
    return [w for w in fits if w["kind"] == plan["by"]] or fits


def _repair_blocks(hours: float) -> int:
    return min(len(config.SLOT_TIMES), max(1, -(-int(hours * 10) // (config.SLOT_HOURS * 10))))


def _repair_options(conn: sqlite3.Connection, case: dict, pool: Optional[list[dict]] = None) -> list[dict]:
    """Repair start times where a worker (from the repair plan, or `pool`) is free for the whole job. Jobs stay
    within one session: 1 block any time, 2 blocks morning or afternoon, longer from 9am."""
    plan = _case_repair_plan(case)
    n = _repair_blocks(plan["hours"])
    if pool is None:
        pool = _repairers(_workers(conn), case["category"], _unit(conn, case["unit_id"])["block"])
    bookings = _bookings(conn, ignore_case=case["case_id"], ignore_kind="repair")
    starts = list(range(len(config.SLOT_TIMES))) if n == 1 else [0, 2] if n == 2 else [0]
    out = []
    for day in sorted({local_day(s) for s in _upcoming_slots(_now(conn))}):
        for i in starts:
            times = config.SLOT_TIMES[i:i + n]
            if len(times) < n:
                continue
            slots = [slot_iso(day, t) for t in times]
            free = [w for w in pool if all(not _busy(bookings, w["technician_id"], s) for s in slots)]
            if free:
                out.append({
                    "start": slots[0], "start_local": fmt_datetime(slots[0]), "slots": slots,
                    "workers": [{"technician_id": w["technician_id"], "name": _worker_label(w), "kind": w["kind"]} for w in free],
                })
    return out


def _book(conn: sqlite3.Connection, case_id: str, worker_id: str, start: str, kind: str) -> str:
    slot_id = _next_id(conn, "slots", "slot_id", "S", 4)
    conn.execute(
        "INSERT INTO slots (slot_id, technician_id, start_at, end_at, case_id, kind) VALUES (?, ?, ?, ?, ?, ?)",
        (slot_id, worker_id, start, add_days(start, config.SLOT_HOURS / 24), case_id, kind),
    )
    return slot_id


def _drop_slots(conn: sqlite3.Connection, slot_ids: list[str]) -> None:
    for slot_id in slot_ids:
        conn.execute("UPDATE assignment_history SET slot_id = NULL WHERE slot_id = ?", (slot_id,))
        conn.execute("DELETE FROM slots WHERE slot_id = ?", (slot_id,))


def _release(conn: sqlite3.Connection, case_id: str, kind: str) -> None:
    """Cancel a booking that won't happen (reassignment, rebooking) so the time is free again."""
    _drop_slots(conn, [r["slot_id"] for r in conn.execute("SELECT slot_id FROM slots WHERE case_id = ? AND kind = ?", (case_id, kind))])


def _release_worker(conn: sqlite3.Connection, case_id: str, kind: str, worker_id: str) -> None:
    """Cancel one worker's bookings for this job (e.g. the one handing it over)."""
    _drop_slots(conn, [r["slot_id"] for r in conn.execute(
        "SELECT slot_id FROM slots WHERE case_id = ? AND kind = ? AND technician_id = ?", (case_id, kind, worker_id))])


def _pending_assignment(case: dict) -> dict:
    """Fields for giving the case's next job to a worker, who still has to accept it."""
    return {"booking_status": "PENDING", "assignment_attempts": (case.get("assignment_attempts") or 0) + 1,
            "handed_over_from": None, "handover_reason": None, "handed_over_at": None, "handover_prev_slot": None}


def _finish(conn: sqlite3.Connection, case_id: str, kind: str) -> None:
    """The job is done: keep the booking as its record (kind visit_done / repair_done); finished bookings don't block anyone."""
    conn.execute("UPDATE slots SET kind = ? WHERE case_id = ? AND kind = ?", (f"{kind}_done", case_id, kind))


def _declined_technicians(conn: sqlite3.Connection, case_id: str) -> list[str]:
    """Technicians who rejected this case's visit since its last accepted visit (the current booking round)."""
    declined: list[str] = []
    for r in conn.execute("SELECT technician_id, outcome FROM assignment_history WHERE case_id = ? ORDER BY created_at, assignment_id", (case_id,)):
        if r["outcome"] == "ACCEPTED":
            declined = []
        elif r["technician_id"] not in declined:
            declined.append(r["technician_id"])
    return declined


# A job a worker accepts or hands over, by case status: the slot kind it books and its name in messages.
JOB_KIND = {"VISIT_SCHEDULED": "visit", "EXTRA_INSPECTION": "visit", "REPAIR_BOOKED": "repair"}
JOB_NAME = {"VISIT_SCHEDULED": "inspection visit", "EXTRA_INSPECTION": "detailed inspection", "REPAIR_BOOKED": "repair"}


def _job_slots(case: dict, kind: str, start: str) -> list[str]:
    """The 2-hour blocks a job starting at `start` takes: one for a visit, the repair plan's blocks for a repair."""
    if kind != "repair":
        return [start]
    n = _repair_blocks(_case_repair_plan(case)["hours"])
    day = local_day(start)
    i = next((j for j, t in enumerate(config.SLOT_TIMES) if slot_iso(day, t) == start), 0)
    return [slot_iso(day, t) for t in config.SLOT_TIMES[i:i + n]]


def _handover_current(conn: sqlite3.Connection, case: dict, kind: str) -> list[str]:
    """The handed-over job's time (from handover_prev_slot), if it is still bookable: a colleague free then keeps it."""
    prev = norm(case.get("handover_prev_slot"))
    return _job_slots(case, kind, prev) if prev and prev in _upcoming_slots(_now(conn)) else []


def _reassignment_options(conn: sqlite3.Connection, case: dict, kind: str, current: list[str]) -> list[dict]:
    """Colleagues who can take over a job: at the same time (`current`) if they're free, otherwise their next free
    time. Same-time options first, then the earliest. Skips workers who declined this round and the support
    subcontractor. Visits go to in-house technicians; repairs to anyone with the trade."""
    workers = _workers(conn)
    block = _unit(conn, case["unit_id"])["block"]
    if kind == "repair":
        plan = _repair_plan(case["category"])
        pool = [w for w in workers if block in w["blocks"] and set(w["skills"]) & set(plan["skills"])]
    else:
        pool = _visit_technicians(workers, case["category"], block)
    skip = {*_declined_technicians(conn, case["case_id"]), case.get("technician_id"), case.get("support_id")}
    pool = [w for w in pool if w["technician_id"] not in skip]
    bookings = _bookings(conn)
    repair = _repair_options(conn, case, pool) if kind == "repair" else []
    upcoming = _upcoming_slots(_now(conn))
    out = []
    for w in pool:
        wid = w["technician_id"]
        if current and all(not _busy(bookings, wid, s) for s in current):
            slots = current
        elif kind == "repair":
            slots = next((o["slots"] for o in repair if wid in [x["technician_id"] for x in o["workers"]]), None)
        else:
            slots = next(([s] for s in upcoming if not _busy(bookings, wid, s)), None)
        if slots:
            out.append({"technician_id": wid, "name": _worker_label(w), "start": slots[0], "start_local": fmt_datetime(slots[0]),
                        "slots": slots, "same_time": slots == current})
    return sorted(out, key=lambda o: (not o["same_time"], o["start"]))


# ---------- photos ----------

def _save_photo(conn: sqlite3.Connection, case_id: str, photo: Optional[str], kind: str) -> Optional[dict]:
    """Store a photo given as a data URL (from the browser) or a local file path. Saved as
    uploads/<case>_<photo>_<kind>_<random>.<ext> like the web app."""
    if not photo:
        return None
    if kind not in PHOTO_KINDS:
        raise ToolError(f"Invalid photo kind {kind!r} (use {' / '.join(PHOTO_KINDS)})")
    m = re.match(r"data:image/(png|jpe?g|webp);base64,(.+)$", photo, re.S)
    if m:
        raw, ext = base64.b64decode(m.group(2)), "png" if m.group(1) == "png" else "jpg"
    elif photo.startswith("data:"):
        raise ToolError("Photos must be JPG, PNG or WebP images.")
    else:
        src = Path(photo)
        if not src.is_absolute():
            up = db.scoped_dir(UPLOADS_DIR)
            src = up / src if (up / src).is_file() else ROOT / src
        if not src.is_file():
            raise ToolError(f"Photo not found: {photo}")
        ext = src.suffix.lstrip(".").lower().replace("jpeg", "jpg")
        if ext not in ("png", "jpg", "webp"):
            raise ToolError("Photos must be JPG, PNG or WebP images.")
        raw = src.read_bytes()
    if len(raw) > MAX_PHOTO_BYTES:
        raise ToolError("That photo is too large (max 15 MB).")
    photo_id = db.next_record_id(conn, "case_photos")
    # Random suffix: a demo reset restarts case and photo IDs, and a reused URL would show the browser's cached old photo.
    name = f"{case_id}_{photo_id}_{kind}_{uuid.uuid4().hex[:8]}.{ext}"
    up = db.scoped_dir(UPLOADS_DIR)
    up.mkdir(parents=True, exist_ok=True)
    (up / name).write_bytes(raw)
    conn.execute(
        "INSERT INTO case_photos (photo_id, case_id, path, kind, created_at) VALUES (?, ?, ?, ?, ?)",
        (photo_id, case_id, name, kind, _now(conn)),
    )
    return {"photo_id": photo_id, "path": name, "url": db.scoped_url("/uploads", name)}


# ---------- case lifecycle helpers ----------

def _save(conn: sqlite3.Connection, case_id: str, **fields) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE cases SET {sets} WHERE case_id = ?", [*fields.values(), case_id])


def _close_if_both_signed(conn: sqlite3.Connection, case_id: str) -> bool:
    c = _get_case(conn, case_id)
    if not (c["buyer_signed_at"] and c["developer_signed_at"]):
        return False
    _save(conn, case_id, status="CLOSED", closed_at=_now(conn))
    _emit(conn, case_id, "case.closed", "Buyer and developer both signed off: case closed")
    return True


_FINISHED = ("CLOSED", "INVALID")  # closed, or not a defect: nothing left for the buyer to check


def unit_signoff_state(conn: sqlite3.Connection, unit_id: str) -> dict:
    """Where a unit is in the buyer sign-off (#71). SDP approves every repaired defect in the unit first; then the
    buyer checks each one (Fixed / Not Fixed); then signs off once for the whole unit.
    canVerify: every open defect is approved by the developer, so the buyer may start checking.
    ready: every open defect is approved and checked Fixed, so the unit can be signed off.
    waitingForDeveloper / waitingForBuyer: the open defects still waiting on each side; waitingFor is both.
    caseIds: the open defects, which a unit sign-off closes together.
    deadline: once the buyer can check, the end of the sign-off period (config.SIGNOFF_PERIOD_DAYS), counted from
    SDP's last approval in the unit (#75); otherwise null.
    A unit with no open defects is neither (no Sign off button for a new account or a finished unit)."""
    rows = conn.execute(
        "SELECT case_id, status, developer_signed_at, verification_status FROM cases WHERE unit_id = ? ORDER BY case_id",
        (unit_id,),
    ).fetchall()
    open_cases = [r for r in rows if r["status"] not in _FINISHED]
    approved = [r for r in open_cases if r["status"] == "PENDING_SIGNOFF" and r["developer_signed_at"]]
    developer = [r["case_id"] for r in open_cases if r not in approved]
    buyer = [r["case_id"] for r in approved if r["verification_status"] != "verified"]
    can_verify = bool(open_cases) and not developer
    last_approval = max((r["developer_signed_at"] for r in approved), key=parse) if can_verify else None
    return {
        "unitId": unit_id,
        "canVerify": can_verify,
        "ready": can_verify and not buyer,
        "waitingFor": developer + buyer,
        "waitingForDeveloper": developer,
        "waitingForBuyer": buyer,
        "caseIds": [r["case_id"] for r in open_cases],
        "deadline": add_days(last_approval, config.SIGNOFF_PERIOD_DAYS) if last_approval else None,
    }


def _unit_not_ready(unit: dict) -> str:
    """Why a unit can't be signed off yet, in the buyer's words."""
    if not unit["caseIds"]:
        return "There are no repairs to sign off in this unit."
    if unit["waitingForDeveloper"]:
        return ("Our team still has to approve some repairs before you can sign off: "
                f"{', '.join(unit['waitingForDeveloper'])}.")
    return f"Please check every repair first. Still to check: {', '.join(unit['waitingForBuyer'])}."


@_returns_errors
def sign_off_unit(unit_id: str, note: str = "") -> dict:
    """Buyer signs off the whole unit once (#74): every open defect must be approved by SDP and checked Fixed
    (unit_signoff_state ready; re-checked here, the button may be stale). Signs off and closes them all together.
    Returns {ok, unit_id, closed: [case ids]}."""
    with _connect() as conn:
        if conn.execute("SELECT 1 FROM units WHERE unit_id = ?", (unit_id,)).fetchone() is None:
            raise ToolError(f"Unit {unit_id!r} not found")
        unit = unit_signoff_state(conn, unit_id)
        if not unit["ready"]:
            raise ToolError(_unit_not_ready(unit))
        now = _now(conn)
        for case_id in unit["caseIds"]:
            _save(conn, case_id, buyer_signed=1, buyer_signed_at=now, buyer_signoff_note=note)
            _emit(conn, case_id, "signoff.completed", f"Buyer signed off unit {unit_id}", party="buyer", unit_id=unit_id)
            _close_if_both_signed(conn, case_id)
        record_id = _record_signoff(conn, unit_id, "signed", now, unit["caseIds"], note)
    return {"ok": True, "unit_id": unit_id, "closed": unit["caseIds"], "record_id": record_id}


def _record_signoff(conn: sqlite3.Connection, unit_id: str, kind: str, at: str, case_ids: list[str], note: str = "") -> str:
    """Write the unit's defect rectification record (unit_signoffs) for one sign-off: kind signed or auto_closed."""
    db.ensure_unit_signoffs(conn)
    buyer = conn.execute("SELECT buyer_id FROM cases WHERE case_id = ?", (case_ids[0],)).fetchone() if case_ids else None
    record_id = db.next_record_id(conn, "unit_signoffs")
    conn.execute(
        "INSERT INTO unit_signoffs (record_id, unit_id, buyer_id, kind, signed_at, case_ids, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (record_id, unit_id, buyer["buyer_id"] if buyer else None, kind, at, json.dumps(case_ids), (note or "").strip() or None))
    return record_id


def _reopen(conn: sqlite3.Connection, case: dict, description: str) -> int:
    count = (case["reopen_count"] or 0) + 1
    _save(conn, case["case_id"], reopen_count=count, status="REOPENED", closed_at=None)
    _emit(conn, case["case_id"], "case.reopened", f"Reopened (#{count}): {description}", reopen_count=count)
    return count


def _parse_guide(text: Optional[str]):
    try:
        return json.loads(text) if text else None
    except (TypeError, ValueError):
        return text


# ---------- embeddings (find_similar_cases) ----------

EMBED_MODEL = "all-MiniLM-L6-v2"
_embedder_loaded = False


_embedder_lock = threading.Lock()


def _load_embedder():
    """The sentence-transformers model, loaded once per process (first import takes ~15 s). None if unavailable.
    The startup warm-up loads it in the background; a request that needs it sooner waits on the lock instead
    of loading a second copy."""
    with _embedder_lock:
        return _load_embedder_once()


_load_embedder.cache_clear = lambda: _load_embedder_once.cache_clear()


@functools.lru_cache(maxsize=1)
def _load_embedder_once():
    global _embedder_loaded
    try:
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(EMBED_MODEL)
        _embedder_loaded = True
        return model
    except Exception:
        _embedder_loaded = False
        return None


def embedder_health() -> dict:
    """Report cached embedder readiness without loading a model during a health request."""
    if os.getenv("EMBEDDINGS_ENABLED", "true").lower() != "true":
        return {"status": "disabled", "message": "Disabled by configuration"}
    if _embedder_loaded:
        return {"status": "ok", "message": f"Loaded ({EMBED_MODEL})"}
    return {"status": "error", "message": "Not loaded"}


def warmup_ai_models() -> bool:
    """Load the sentence-transformers model before requests need embeddings."""
    global _embedder_loaded
    if os.getenv("EMBEDDINGS_ENABLED", "true").lower() != "true":
        log.info("Embedder warmup skipped because EMBEDDINGS_ENABLED is false")
        return False
    try:
        model = _load_embedder()
        if model is None:
            _load_embedder.cache_clear()
            _embedder_loaded = False
            log.warning("Embedder unavailable during startup; it will retry lazy loading on first use")
            return False
        model.encode(["SimePhony startup warmup"], convert_to_numpy=True)
        _embedder_loaded = True
        return True
    except Exception:
        _load_embedder.cache_clear()
        _embedder_loaded = False
        log.exception("Embedder warmup failed; it will retry lazy loading on first use")
        return False


def _embed(text: str) -> Optional[np.ndarray]:
    if os.getenv("EMBEDDINGS_ENABLED", "true").lower() != "true":
        return None
    model = _load_embedder()
    return model.encode([text], convert_to_numpy=True)[0].astype(np.float32) if model else None


def _case_vector(conn: sqlite3.Connection, case: sqlite3.Row) -> Optional[np.ndarray]:
    """Stored embedding for a case, computing and storing it (same text format as the seed) if missing."""
    row = conn.execute("SELECT vector FROM case_embeddings WHERE case_id = ?", (case["case_id"],)).fetchone()
    if row:
        return np.frombuffer(row["vector"], dtype=np.float32)
    text = (f"{case['summary'] or ''}. {case['description'] or ''}. Category: {case['category']} "
            f"({case['sub_category']}). Location: {case['location_in_unit']} in unit {case['unit_id']}.")
    vector = _embed(text)
    if vector is not None:
        conn.execute(
            "INSERT OR REPLACE INTO case_embeddings (case_id, model, vector) VALUES (?, ?, ?)",
            (case["case_id"], EMBED_MODEL, vector.tobytes()),
        )
    return vector


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom else 0.0


# =====================================================================
# Read tools (agents, MCP and UI)
# =====================================================================

def get_clock() -> dict:
    """Current demo time (the web app's clock, moved by 'skip days'). Use it instead of the real date.
    Returns {now, now_local}."""
    with _connect() as conn:
        now = _now(conn)
    return {"now": now, "now_local": fmt_datetime(now)}


@_returns_errors
def get_case(case_id: str) -> dict:
    """Full case record with unit, buyer, technician, photos, bookings, latest verification guide,
    related cases, inspection brief, approvals and technician accept/reject history. Use this before
    drafting any message or guide."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        case["missing_info"] = json.loads(case["missing_info"]) if case["missing_info"] else []
        case["unit"] = _unit(conn, case["unit_id"])
        buyer = conn.execute("SELECT buyer_id, name, email FROM buyers WHERE buyer_id = ?", (case["buyer_id"],)).fetchone()
        case["buyer"] = dict(buyer) if buyer else None
        for key in ("technician_id", "inspector_id", "support_id"):
            w = _worker(conn, case.get(key))
            case[key.replace("_id", "")] = {k: w[k] for k in ("technician_id", "name", "email", "skills", "kind", "company")} if w else None
        case["photos"] = [
            {"photo_id": r["photo_id"], "kind": r["kind"], "url": db.scoped_url("/uploads", r["path"]), "created_at": r["created_at"]}
            for r in conn.execute("SELECT * FROM case_photos WHERE case_id = ? ORDER BY created_at, photo_id", (case_id,))
        ]
        case["bookings"] = [
            {"kind": r["kind"], "technician_id": r["technician_id"], "start": norm(r["start_at"]), "start_local": fmt_datetime(r["start_at"])}
            for r in conn.execute("SELECT * FROM slots WHERE case_id = ? ORDER BY start_at", (case_id,))
        ]
        v = conn.execute(
            "SELECT * FROM verifications WHERE case_id = ? ORDER BY created_at DESC, verification_id DESC LIMIT 1", (case_id,)
        ).fetchone()
        case["verification"] = {**dict(v), "protocol": _parse_guide(v["protocol"])} if v else None
        case["related_cases"] = [
            dict(r) for r in conn.execute("SELECT related_case_id, reason, score FROM case_links WHERE case_id = ?", (case_id,))
        ]
        brief = conn.execute("SELECT brief FROM inspection_briefs WHERE case_id = ?", (case_id,)).fetchone()
        case["inspection_brief"] = _parse_guide(brief["brief"]) if brief else None
        case["approvals"] = [
            {**dict(r), "reasons": json.loads(r["reasons"]) if r["reasons"] else []}
            for r in conn.execute("SELECT * FROM approvals WHERE case_id = ? ORDER BY created_at DESC", (case_id,))
        ]
        case["assignment_history"] = [
            dict(r) for r in conn.execute(
                "SELECT technician_id, slot_id, outcome, rejected_reason, created_at FROM assignment_history WHERE case_id = ? ORDER BY created_at, assignment_id",
                (case_id,),
            )
        ]
        case["repair_plan"] = _case_repair_plan(case)
        case["verdict_measurement"] = verdict_measurement(case)
        case["verdict_suggestion_result"] = verdict_suggestion(case)
    return case


@_returns_errors
def get_unit(unit_id: str) -> dict:
    """Unit details and its buyer. Returns {unit_id, block, floor, stack, contractor, buyer: {buyer_id, name, email}}."""
    with _connect() as conn:
        unit = conn.execute("SELECT * FROM units WHERE unit_id = ?", (unit_id,)).fetchone()
        if unit is None:
            raise ToolError(f"Unit {unit_id!r} not found")
        buyer = conn.execute("SELECT buyer_id, name, email FROM buyers WHERE unit_id = ?", (unit_id,)).fetchone()
    return {**dict(unit), "buyer": dict(buyer) if buyer else None}


def get_available_slots(
    block: str,
    skill: Optional[str | list[str]] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    include_subcontractors: bool = False,
    limit: int = 20,
) -> list[dict]:
    """Free 2-hour blocks in the next 14 days (demo clock), earliest first, for workers covering
    `block` with the skill (or any of a list; None = any skill). In-house technicians only unless
    include_subcontractors. from_date / to_date are Malaysia dates YYYY-MM-DD (inclusive).
    Returns [{start, start_local, technician_id, technician_name, kind}]."""
    skills = {skill} if isinstance(skill, str) else set(skill) if skill else None
    with _connect() as conn:
        workers = [
            w for w in _workers(conn)
            if block in w["blocks"] and (skills is None or skills & set(w["skills"]))
            and (include_subcontractors or w["kind"] == "technician")
        ]
        bookings = _bookings(conn)
        times = _upcoming_slots(_now(conn))
    out = []
    for start in times:
        day = local_day(start)
        if (from_date and day < from_date[:10]) or (to_date and day > to_date[:10]):
            continue
        for w in workers:
            if not _busy(bookings, w["technician_id"], start):
                out.append({"start": start, "start_local": fmt_datetime(start), "technician_id": w["technician_id"],
                            "technician_name": _worker_label(w), "kind": w["kind"]})
                if len(out) >= limit:
                    return out
    return out


@_returns_errors
def get_booking_options(case_id: str, kind: str = "visit", limit: int = 3) -> dict:
    """Everything needed to book this case.
    kind=visit (TriageAgent): in-house technicians with the category's skills in the unit's block,
      excluding those who rejected this visit (excluded_technicians).
      `preferred` = technicians free at the buyer's chosen time (preferred_visit_at), or null;
      `alternatives` = the next `limit` other times with at least one free technician.
    kind=repair: start times where a worker from the category's repair plan (config.REPAIR_PLAN:
      trade, hours, subcontractor or in-house) is free for the whole job; first `limit` options.
    Returns {case_id, kind, block, urgency, skills | plan, preferred_at, preferred, alternatives | options,
    excluded_technicians, no_availability}."""
    if kind not in ("visit", "repair"):
        raise ToolError(f"Invalid kind {kind!r} (use visit / repair)")
    with _connect() as conn:
        case = _get_case(conn, case_id)
        block = _unit(conn, case["unit_id"])["block"]
        if kind == "repair":
            options = _repair_options(conn, case)
            return {"case_id": case_id, "kind": kind, "block": block, "urgency": case["urgency"],
                    "plan": _case_repair_plan(case), "preferred_worker": case.get("support_id"),
                    "options": options[:limit], "no_availability": not options}

        excluded = _declined_technicians(conn, case_id)
        techs = [t for t in _visit_technicians(_workers(conn), case["category"], block) if t["technician_id"] not in excluded]
        bookings = _bookings(conn, ignore_case=case_id, ignore_kind="visit")
        times = _upcoming_slots(_now(conn))

    def free_at(start):
        return [{"technician_id": t["technician_id"], "name": t["name"]} for t in techs if not _busy(bookings, t["technician_id"], start)]

    preferred_at = norm(case["preferred_visit_at"]) if case.get("preferred_visit_at") else None
    preferred = None
    if preferred_at and preferred_at in times:
        free = free_at(preferred_at)
        preferred = {"start": preferred_at, "start_local": fmt_datetime(preferred_at), "technicians": free} if free else None
    alternatives = []
    for start in times:
        if start == preferred_at:
            continue
        free = free_at(start)
        if free:
            alternatives.append({"start": start, "start_local": fmt_datetime(start), "technicians": free})
            if len(alternatives) == limit:
                break
    return {"case_id": case_id, "kind": kind, "block": block, "urgency": case["urgency"],
            "skills": config.skills_for(case["category"]), "preferred_at": preferred_at, "preferred": preferred,
            "alternatives": alternatives, "excluded_technicians": excluded, "no_availability": not (preferred or alternatives)}


@_returns_errors
def get_verification_protocol(category: str) -> dict:
    """Predefined safe post-repair checks for a defect category (rules.yaml verification_protocols).
    Returns {category, matched, steps}. matched=False means the generic 'other' protocol was used."""
    protocols = load_rules().get("verification_protocols", {})
    steps = protocols.get(category)
    return {"category": category, "matched": steps is not None, "steps": steps or protocols.get("other", [])}


def get_case_history(case_id: Optional[str] = None, unit_id: Optional[str] = None) -> list[dict]:
    """Timeline events for a case, or for every case in a unit. Returns [{event_id, case_id, type, payload, created_at}]."""
    if not case_id and not unit_id:
        return []
    with _connect() as conn:
        if case_id:
            rows = conn.execute(
                "SELECT e.* FROM case_events e WHERE e.case_id = ? ORDER BY e.created_at, e.event_id", (case_id,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT e.* FROM case_events e JOIN cases c ON c.case_id = e.case_id WHERE c.unit_id = ? ORDER BY e.created_at, e.event_id",
                (unit_id,),
            ).fetchall()
    return [
        {"event_id": r["event_id"], "case_id": r["case_id"], "type": r["type"],
         "payload": json.loads(r["payload"]) if r["payload"] else {}, "created_at": norm(r["created_at"])}
        for r in rows
    ]


CASE_FILTERS = (("unit_id", "c.unit_id"), ("block", "u.block"), ("floor", "u.floor"), ("stack", "u.stack"),
                ("category", "c.category"), ("contractor", "u.contractor"))


def _relation(base: sqlite3.Row, r: sqlite3.Row) -> tuple[float, Optional[str]]:
    """How physically related a candidate case is to the base case: (weight 0-1, reason)."""
    if r["unit_id"] == base["unit_id"]:
        return 1.0, f"Same unit {r['unit_id']}"
    if r["block"] == base["block"] and r["stack"] == base["stack"]:
        d = r["floor"] - base["floor"]
        return max(0.5, 0.9 - 0.05 * abs(d)), f"Same stack {r['block']}-{r['stack']}, {abs(d)} floor(s) {'above' if d > 0 else 'below'} ({r['unit_id']})"
    if r["block"] == base["block"] and r["floor"] == base["floor"] and r["stack"].isdigit() and base["stack"].isdigit() \
            and abs(int(r["stack"]) - int(base["stack"])) == 1:
        return 0.7, f"Next door on the same floor ({r['unit_id']})"
    if r["contractor"] and r["contractor"] == base["contractor"]:
        return 0.2, f"Same contractor ({r['contractor']})"
    return 0.0, None


def find_similar_cases(case_id: Optional[str] = None, text: Optional[str] = None, filters: Optional[dict] = None, top_k: int = 5) -> list[dict]:
    """Related past cases, best first. With case_id: same-category cases in the same unit, same stack
    (any floor), next door or same contractor, blended with text similarity (embeddings) when available;
    cases of any location with text similarity >= 0.6 are also included. With text only: ranked by text
    similarity. filters (unit_id, block, floor, stack, category, contractor) are hard constraints.
    INVALID cases are returned but flagged counts_toward_escalation=false.
    Returns [{case_id, score, reason, unit_id, category, sub_category, status, created_at, counts_toward_escalation}]."""
    filters = filters or {}
    with _connect() as conn:
        base = None
        if case_id:
            base = conn.execute(
                "SELECT c.*, u.block, u.floor, u.stack, u.contractor FROM cases c JOIN units u ON u.unit_id = c.unit_id WHERE c.case_id = ?",
                (case_id,),
            ).fetchone()
            if base is None:
                return []
        query_vec = _case_vector(conn, base) if base else (_embed(text) if text else None)

        wheres, params = ["c.case_id != ?"], [case_id or ""]
        for key, col in CASE_FILTERS:
            if filters.get(key) is not None:
                wheres.append(f"{col} = ?"); params.append(filters[key])
        if base and base["category"] and "category" not in filters:
            wheres.append("c.category = ?"); params.append(base["category"])
        rows = conn.execute(
            f"""
            SELECT c.case_id, c.unit_id, c.category, c.sub_category, c.status, c.created_at,
                   u.block, u.floor, u.stack, u.contractor, e.vector
            FROM cases c JOIN units u ON u.unit_id = c.unit_id LEFT JOIN case_embeddings e ON e.case_id = c.case_id
            WHERE {' AND '.join(wheres)}
            """,
            params,
        ).fetchall()

    filter_reason = ", ".join(f"same {key.replace('_id', '')}" for key, _ in CASE_FILTERS if filters.get(key) is not None) or "filter match"
    results = []
    for r in rows:
        semantic = _cosine(query_vec, np.frombuffer(r["vector"], dtype=np.float32)) if query_vec is not None and r["vector"] else None
        reasons = []
        if base:
            weight, where = _relation(base, r)
            if weight == 0 and (semantic is None or semantic < 0.6):
                continue
            if where:
                reasons.append(where)
            if base["sub_category"] and r["sub_category"] == base["sub_category"]:
                reasons.append(f"same defect type ({r['sub_category']})")
            score = 0.6 * weight + 0.4 * semantic if semantic is not None else weight
        elif semantic is not None:
            score = semantic
        else:
            score = 1.0
            reasons.append(filter_reason)
        if semantic is not None:
            reasons.append(f"text similarity {semantic:.2f}")
        results.append({
            "case_id": r["case_id"], "score": round(score, 4), "reason": "; ".join(reasons),
            "unit_id": r["unit_id"], "category": r["category"], "sub_category": r["sub_category"],
            "status": r["status"], "created_at": norm(r["created_at"]), "counts_toward_escalation": r["status"] != "INVALID",
        })
    results.sort(key=lambda x: (x["score"], x["created_at"]), reverse=True)
    return results[:top_k]


def _related_cases(conn: sqlite3.Connection, case: dict, unit: dict) -> list[sqlite3.Row]:
    """Other non-INVALID cases of the same category in the same unit or the same block/stack."""
    return conn.execute(
        """
        SELECT c.case_id, c.unit_id, c.reopen_count FROM cases c JOIN units u ON u.unit_id = c.unit_id
        WHERE c.case_id != ? AND c.category = ? AND c.status != 'INVALID'
          AND (c.unit_id = ? OR (u.block = ? AND u.stack = ?))
        ORDER BY c.created_at
        """,
        (case["case_id"], case["category"], case["unit_id"], unit["block"], unit["stack"]),
    ).fetchall()


def _open_issue(conn: sqlite3.Connection, category: str, unit: dict) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM systemic_issues WHERE category = ? AND block = ? AND stack = ? AND status != 'resolved' ORDER BY detected_at DESC LIMIT 1",
        (category, unit["block"], unit["stack"]),
    ).fetchone()


@_returns_errors
def check_escalation(case_id: str) -> dict:
    """Apply the rules.yaml escalation rule (same as the web app's RecurrenceAgent). occurrence_count =
    earlier non-INVALID cases of the same category in the same unit + this one + its reopens; stack_unit_count =
    distinct units in the same block/stack with that category, including this one. Also returns the open
    systemic issue for the stack (request_extra_inspection reuses it) and any pending approval.
    Returns {occurrence_count, reopen_count, stack_units, stack_unit_count, thresholds, repeated_defect,
    stack_cluster, should_escalate, reasons, related_case_ids, existing_systemic_issue, pending_approval_id}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        if not case["category"]:
            raise ToolError(f"Case {case_id} has no category yet; run intake first")
        unit = _unit(conn, case["unit_id"])
        related = _related_cases(conn, case, unit)
        issue = _open_issue(conn, case["category"], unit)
        pending = conn.execute(
            "SELECT approval_id FROM approvals WHERE case_id = ? AND status = 'pending' ORDER BY created_at DESC LIMIT 1", (case_id,)
        ).fetchone()

    label = config.CATEGORY_LABEL.get(case["category"], case["category"])
    same_unit = [r for r in related if r["unit_id"] == case["unit_id"]]
    stack_units = sorted({r["unit_id"] for r in related if r["unit_id"] != case["unit_id"]})
    reopens = case["reopen_count"] or 0
    # rules.yaml occurrence (agreed 20 Oct): earlier same-unit cases + this case + its reopens, so one case
    # that keeps coming back also reaches the threshold
    occurrence, stack_unit_count = len(same_unit) + 1 + reopens, len(stack_units) + 1
    repeated = occurrence >= config.OCCURRENCE_THRESHOLD
    cluster = stack_unit_count >= config.STACK_CLUSTER_THRESHOLD
    reasons = []
    if repeated:
        reopened = f", and this case has been reopened {reopens}×" if reopens else ""
        reasons.append(f"{label} reported in {case['unit_id']} {occurrence} times ({len(same_unit)} earlier case(s){reopened}).")
    if cluster:
        reasons.append(f"{stack_unit_count} units in stack {unit['block']}-{unit['stack']} have the same problem: "
                       f"{', '.join([case['unit_id'], *stack_units])}.")
    return {
        "case_id": case_id, "occurrence_count": occurrence, "reopen_count": case["reopen_count"] or 0,
        "stack_units": stack_units, "stack_unit_count": stack_unit_count,
        "thresholds": {"occurrence": config.OCCURRENCE_THRESHOLD, "stack_cluster": config.STACK_CLUSTER_THRESHOLD},
        "repeated_defect": repeated, "stack_cluster": cluster,
        "should_escalate": (repeated or cluster) and case["status"] not in ("INVALID", "CLOSED") and pending is None,
        "reasons": reasons, "related_case_ids": [r["case_id"] for r in related],
        "existing_systemic_issue": {k: issue[k] for k in ("issue_id", "title", "status", "approval_id")} if issue else None,
        "pending_approval_id": pending["approval_id"] if pending else None,
    }


def get_stack_cases(block: str, stack: str) -> list[dict]:
    """All cases in one vertical stack (e.g. block A, stack 08), newest first."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT c.case_id, c.unit_id, u.floor, c.status, c.category, c.sub_category, c.urgency, c.summary, c.reopen_count, c.created_at, c.closed_at FROM cases c JOIN units u ON u.unit_id = c.unit_id WHERE u.block = ? AND u.stack = ? ORDER BY c.created_at DESC",
            (block, stack),
        ).fetchall()
    return [dict(r) for r in rows]


def get_recurring_stats(filters: Optional[dict] = None) -> dict:
    """Case counts, reopens and days-to-close by category and block, plus the most-reopened cases.
    filters: block, stack, category, status, from_date, to_date. Returns {by_category, by_block, top_recurring}."""
    filters = filters or {}
    wheres, params = [], []
    for key, col in [("block", "u.block"), ("stack", "u.stack"), ("category", "c.category"), ("status", "c.status")]:
        if filters.get(key):
            wheres.append(f"{col} = ?"); params.append(filters[key])
    if filters.get("from_date"):
        wheres.append("c.created_at >= ?"); params.append(filters["from_date"])
    if filters.get("to_date"):
        wheres.append("c.created_at <= ?"); params.append(filters["to_date"])
    where_sql = ("WHERE " + " AND ".join(wheres)) if wheres else ""

    with _connect() as conn:
        by_category = [dict(r) for r in conn.execute(f"SELECT c.category, COUNT(*) AS total_cases, SUM(c.reopen_count) AS total_reopens, AVG(CASE WHEN c.closed_at IS NOT NULL THEN JULIANDAY(c.closed_at) - JULIANDAY(c.created_at) END) AS avg_days_to_close FROM cases c JOIN units u ON u.unit_id = c.unit_id {where_sql} GROUP BY c.category ORDER BY total_cases DESC", params).fetchall()]
        by_block = [dict(r) for r in conn.execute(f"SELECT u.block, COUNT(*) AS total_cases, SUM(c.reopen_count) AS total_reopens FROM cases c JOIN units u ON u.unit_id = c.unit_id {where_sql} GROUP BY u.block ORDER BY total_cases DESC", params).fetchall()]
        top_recurring = [dict(r) for r in conn.execute(f"SELECT c.case_id, c.unit_id, c.category, c.reopen_count, c.status, c.summary, c.created_at, u.block, u.stack, u.floor FROM cases c JOIN units u ON u.unit_id = c.unit_id {where_sql} ORDER BY c.reopen_count DESC, c.created_at DESC LIMIT 10", params).fetchall()]
    return {"by_category": by_category, "by_block": by_block, "top_recurring": top_recurring}


def get_systemic_issues(status: Optional[str] = None, category: Optional[str] = None, block: Optional[str] = None) -> list[dict]:
    """Systemic issues (clusters raised to SDP), newest first. status: open / under_inspection / monitoring / resolved."""
    wheres, params = [], []
    for key, val in (("status", status), ("category", category), ("block", block)):
        if val:
            wheres.append(f"{key} = ?"); params.append(val)
    where_sql = ("WHERE " + " AND ".join(wheres)) if wheres else ""
    with _connect() as conn:
        rows = conn.execute(f"SELECT * FROM systemic_issues {where_sql} ORDER BY detected_at DESC", params).fetchall()
    return [{**dict(r), "related_cases": json.loads(r["related_cases"]) if r["related_cases"] else []} for r in rows]


def get_approval_status(approval_id: str) -> dict:
    """Status of an extra-inspection request. Returns {approval_id, case_id, status: pending/approved/rejected, decided_by, decided_at}."""
    with _connect() as conn:
        row = conn.execute("SELECT approval_id, case_id, status, decided_by, decided_at FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
    if not row:
        return {"ok": False, "error": f"Approval {approval_id!r} not found"}
    return dict(row)


# =====================================================================
# Agent write tools (exposed over MCP)
# =====================================================================

@_returns_errors
def save_intake_result(case_id: str, intake: dict) -> dict:
    """IntakeAgent: store the intake JSON (CONTRACTS.md 'AI Intake JSON Contract') on the case.
    Sets INFO_NEEDED when follow_up_question is non-empty, otherwise SUBMITTED (ready for triage).
    Returns {ok, status, warnings}."""
    warnings = []
    category = intake.get("category")
    if category not in config.CATEGORY_TO_SKILL:
        warnings.append(f"Unknown category {category!r}; stored as 'other'")
        category = "other"
    urgency = (intake.get("urgency") or "normal").lower()
    if urgency not in ("high", "normal", "low"):
        warnings.append(f"Unknown urgency {urgency!r}; stored as 'normal'")
        urgency = "normal"
    question = (intake.get("follow_up_question") or "").strip()
    status = "INFO_NEEDED" if question else "SUBMITTED"

    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("SUBMITTED", "INFO_NEEDED"), "save intake result")
        occurrence = case["occurrence_count"] or 1
        mentioned = intake.get("mentioned_recurrence_count")
        if isinstance(mentioned, int) and mentioned > occurrence:
            occurrence = mentioned
        _save(conn, case_id, status=status, category=category, sub_category=intake.get("sub_category"),
              location_in_unit=intake.get("location_in_unit"), summary=intake.get("summary"), urgency=urgency,
              missing_info=json.dumps(intake.get("missing_info") or []), follow_up_question=question or None,
              inspection_outcome=intake.get("preliminary_outcome"), occurrence_count=occurrence)
        # The case text changed; find_similar_cases re-embeds it on next use.
        conn.execute("DELETE FROM case_embeddings WHERE case_id = ?", (case_id,))
        if status == "INFO_NEEDED":
            _emit(conn, case_id, "case.info_needed", question, missing_info=intake.get("missing_info") or [])
    return {"ok": True, "status": status, "warnings": warnings}


@_returns_errors
def save_similar_cases(case_id: str, links: Optional[list[dict]] = None, occurrence_count: Optional[int] = None) -> dict:
    """SimilarDefectAgent / RecurrenceAgent: store related cases (replacing earlier links for this case),
    shown on the case page. links: [{related_case_id, reason, score?}]; omit to keep the links and only
    update occurrence_count (reports of this defect in this unit including this one, as check_escalation
    computes it). Returns {ok, linked}."""
    with _connect() as conn:
        _get_case(conn, case_id)
        now = _now(conn)
        if links is not None:
            conn.execute("DELETE FROM case_links WHERE case_id = ?", (case_id,))
        for link in links or []:
            if not conn.execute("SELECT 1 FROM cases WHERE case_id = ?", (link["related_case_id"],)).fetchone():
                raise ToolError(f"Related case {link['related_case_id']!r} not found")
            conn.execute(
                "INSERT INTO case_links (case_id, related_case_id, reason, score, created_at) VALUES (?, ?, ?, ?, ?)",
                (case_id, link["related_case_id"], link.get("reason") or "Related case", link.get("score"), now),
            )
        if occurrence_count is not None:
            _save(conn, case_id, occurrence_count=occurrence_count)
    return {"ok": True, "linked": len(links or [])}


@_returns_errors
def assign_technician(
    case_id: str, technician_id: str, start: str, reason: str,
    urgency: Optional[str] = None, support_id: Optional[str] = None,
) -> dict:
    """TriageAgent: book the inspection visit with an in-house technician who has the category's skill,
    covers the block and is free at `start` (one of the times from get_booking_options). The time is held
    and the technician still has to accept it (booking_status PENDING): SUBMITTED / REOPENED ->
    VISIT_SCHEDULED; EXTRA_INSPECTION keeps its status (optionally with a subcontractor `support_id` for a
    joint inspection). The technician accepts or hands the job over (respond_to_assignment); after a
    hand-over use get_reassignment_options + reassign_job. Rebooking replaces the earlier visit.
    Returns {ok, status, booking_status, technician_id, start, start_local}."""
    if urgency and urgency.lower() not in ("high", "normal", "low"):
        raise ToolError(f"Invalid urgency {urgency!r} (use high / normal / low)")
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("SUBMITTED", "VISIT_SCHEDULED", "REOPENED", "EXTRA_INSPECTION"), "book a visit")
        start = norm(start)
        if start not in _upcoming_slots(_now(conn)):
            raise ToolError(f"{start} is not a bookable visit time (see get_booking_options)")
        if technician_id in _declined_technicians(conn, case_id):
            raise ToolError(f"{technician_id} already rejected this visit; choose another technician")
        block = _unit(conn, case["unit_id"])["block"]
        workers = _workers(conn)
        tech = next((w for w in _visit_technicians(workers, case["category"], block) if w["technician_id"] == technician_id), None)
        if tech is None:
            raise ToolError(f"{technician_id} is not an in-house technician with {' / '.join(config.skills_for(case['category']))} covering block {block}")
        bookings = _bookings(conn, ignore_case=case_id, ignore_kind="visit")
        if _busy(bookings, technician_id, start):
            raise ToolError(f"{technician_id} is already booked at {fmt_datetime(start)}")
        support = None
        if support_id:
            if case["status"] != "EXTRA_INSPECTION":
                raise ToolError("A support subcontractor joins extra inspections only")
            support = next((w for w in _repairers(workers, case["category"], block)
                            if w["technician_id"] == support_id and w["kind"] == "subcontractor"), None)
            if support is None:
                raise ToolError(f"{support_id} is not a subcontractor for {case['category']} in block {block}")
            if _busy(bookings, support_id, start):
                raise ToolError(f"{support_id} is already booked at {fmt_datetime(start)}")

        _release(conn, case_id, "visit")
        slot_id = _book(conn, case_id, technician_id, start, "visit")
        if support:
            _book(conn, case_id, support_id, start, "visit")
        fields = {"technician_id": technician_id, "triage_reason": reason, **_pending_assignment(case),
                  "status": "EXTRA_INSPECTION" if case["status"] == "EXTRA_INSPECTION" else "VISIT_SCHEDULED"}
        if urgency:
            fields["urgency"] = urgency.lower()
        if support:
            fields["support_id"] = support_id
        if case["status"] in ("REOPENED", "EXTRA_INSPECTION"):
            fields.update(_cleared_verdict(case))  # new inspection, new verdict
        _save(conn, case_id, **fields)
        _emit(conn, case_id, "case.assigned", f"Assigned to {tech['name']}", technician_id=technician_id, start=start)
        _emit(conn, case_id, "booking.requested", f"Visit requested from {tech['name']} for {fmt_datetime(start)}; waiting for the technician to accept",
              technician_id=technician_id, slot_id=slot_id, start=start)
    try:
        _send_calendar_invite_if_standalone(case_id)
    except Exception as e:
        print(f"⚠️ Calendar API failed, falling back to .ics: {e}")
    return {"ok": True, "status": fields["status"], "booking_status": "PENDING", "technician_id": technician_id,
            "start": start, "start_local": fmt_datetime(start)}


book_visit = assign_technician


@_returns_errors
def set_repair_estimate(case_id: str, hours: float, reason: str) -> dict:
    """RepairEstimateAgent (P2): case-specific repair duration after a VALID verdict, from the
    technician's note. hours is 2, 4 or 8 (whole 2-hour blocks, at most a day). Repair options, the case
    page (repair_plan.hours / estimate_reason) and book_repair then use it instead of the category's
    REPAIR_PLAN hours. Returns {ok, repair_hours}."""
    if hours not in (2, 4, 8):
        raise ToolError("hours must be 2, 4 or 8 (whole 2-hour blocks, at most a day)")
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("VALID",), "set a repair estimate")
        _save(conn, case_id, repair_hours=hours, repair_estimate_reason=reason)
        _emit(conn, case_id, "agent.step", f"Repair estimated at about {hours:g} hours: {reason}", agent="RepairEstimateAgent")
    return {"ok": True, "repair_hours": hours}


@_returns_errors
def set_triage_result(case_id: str, urgency: str, reason: str) -> dict:
    """TriageAgent (P2): save the urgency triage settled on (it can raise intake's urgency when a rules.yaml
    high rule matches), before the visit is booked; booking and the case page then use it. reason is
    shown on the timeline. Returns {ok, urgency}."""
    urgency = (urgency or "").lower()
    if urgency not in ("high", "normal", "low"):
        raise ToolError(f"Invalid urgency {urgency!r} (use high / normal / low)")
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("SUBMITTED", "REOPENED", "INFO_NEEDED"), "set the triage result")
        _save(conn, case_id, urgency=urgency)
        _emit(conn, case_id, "agent.step", f"Triage: {urgency} urgency. {reason}", agent="TriageAgent")
    return {"ok": True, "urgency": urgency}


@_returns_errors
def flag_case_for_human_review(case_id: str, step: str, reason: str, confidence_score: float) -> dict:
    """Pause automated case handling and record why a decision needs SDP human review."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        if case["status"] == "PENDING_REVIEW":
            return {"ok": True, "status": "PENDING_REVIEW"}
        if case["status"] in ("CLOSED", "INVALID"):
            raise ToolError(f"Cannot route case {case_id} to review after it is {case['status']}")
        if case["status"] in ("VISIT_SCHEDULED", "EXTRA_INSPECTION", "REPAIR_BOOKED"):
            # A job not done yet: cancel it, so the time is free and SDP's decision rebooks it.
            _release(conn, case_id, "visit")
            _release(conn, case_id, "repair")
            _save(conn, case_id, status="PENDING_REVIEW", technician_id=None, booking_status=None)
        else:
            # Work already done (e.g. a held repair check): the technician keeps the job while SDP reviews it.
            _save(conn, case_id, status="PENDING_REVIEW")
        _emit(
            conn,
            case_id,
            "case.review_requested",
            reason,
            agent=step,
            confidence_score=confidence_score,
            previous_status=case["status"],
        )
    return {"ok": True, "status": "PENDING_REVIEW"}


@_returns_errors
def get_reassignment_options(case_id: str) -> dict:
    """TriageAgent: after a technician hands a job over (respond_to_assignment with accept=false), the
    colleagues who can take it: at the same time if they're free (same_time=true), otherwise their next free
    time; same-time options first. Visits: in-house technicians; repairs: anyone with the trade. Workers who
    declined this round are skipped. Returns {case_id, job, previous_start, options: [{technician_id, name,
    start, start_local, slots, same_time}]}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        kind = JOB_KIND.get(case["status"])
        if kind is None or case["booking_status"] != "REJECTED":
            raise ToolError(f"Case {case_id} has no job waiting for a new technician")
        options = _reassignment_options(conn, case, kind, _handover_current(conn, case, kind))
    return {"case_id": case_id, "job": JOB_NAME[case["status"]], "previous_start": norm(case.get("handover_prev_slot")), "options": options}


@_returns_errors
def reassign_job(case_id: str, technician_id: str, start: str) -> dict:
    """TriageAgent: give a handed-over job to a colleague from get_reassignment_options (technician_id and
    its start). Books the job (repairs take the repair plan's blocks); the new worker still has to accept
    (booking_status PENDING). For a joint extra inspection moved to a new time, the subcontractor moves too.
    Returns {ok, status, booking_status, technician_id, start, start_local, same_time}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        kind = JOB_KIND.get(case["status"])
        if kind is None or case["booking_status"] != "REJECTED":
            raise ToolError(f"Case {case_id} has no job waiting for a new technician")
        option = next((o for o in _reassignment_options(conn, case, kind, _handover_current(conn, case, kind))
                       if o["technician_id"] == technician_id and o["start"] == norm(start)), None)
        if option is None:
            raise ToolError(f"{technician_id} at {start} is not one of the reassignment options (see get_reassignment_options)")
        for s in option["slots"]:
            _book(conn, case_id, technician_id, s, kind)
        support = case.get("support_id")
        if case["status"] == "EXTRA_INSPECTION" and support and not option["same_time"]:
            _release_worker(conn, case_id, "visit", support)
            _book(conn, case_id, support, option["start"], "visit")
        # Keep the hand-over details (handed_over_from / reason / previous slot) for the screens.
        _save(conn, case_id, technician_id=technician_id, booking_status="PENDING",
              assignment_attempts=(case.get("assignment_attempts") or 0) + 1)
        _emit(conn, case_id, "case.assigned", f"Handed over to {option['name']} "
              + ("(same time)" if option["same_time"] else f"(moved to {option['start_local']})"), technician_id=technician_id)
    try:
        _send_calendar_invite_if_standalone(case_id)
    except Exception as e:
        print(f"⚠️ Calendar API failed, falling back to .ics: {e}")
    return {"ok": True, "status": case["status"], "booking_status": "PENDING", "technician_id": technician_id,
            "start": option["start"], "start_local": option["start_local"], "same_time": option["same_time"]}


@_returns_errors
def escalate_booking(case_id: str, reason: str) -> dict:
    """TriageAgent: no qualified technician is free (get_booking_options returned no_availability).
    Sets booking_status NEEDS_STAFF (status unchanged), records booking.escalated and emails SDP staff
    to book manually. Returns {ok, booking_status, email_status}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _save(conn, case_id, booking_status="NEEDS_STAFF")
        _emit(conn, case_id, "booking.escalated", f"No technician available: {reason}. Flagged to SDP for manual booking.")
    email = send_email(
        os.getenv("SDP_STAFF_EMAIL") or config.SDP_STAFF_EMAIL, f"[Action needed] No technician available for {case_id}",
        f"No qualified technician is free for case {case_id} at {case['unit_id']} "
        f"({config.CATEGORY_LABEL.get(case['category'], 'uncategorised')}: {case['summary'] or 'no summary yet'}), "
        f"so the TriageAgent could not book it.\n\nReason: {reason}\n\nPlease book a technician manually from the SDP console.",
        case_id,
    )
    return {"ok": True, "booking_status": "NEEDS_STAFF", "email_status": email["status"]}


@_returns_errors
def start_verification(case_id: str, guide: dict | list[str] | str) -> dict:
    """VerificationAgent: issue the case-specific check guide to the buyer after a repair
    (REPAIRED -> PENDING_SIGNOFF). guide: {intro, steps: [...], ifFails} as the buyer's sign-off page
    shows it, or just a list of steps. Base the steps on get_verification_protocol and the case's
    location, description and repair_note. Returns {ok, verification_id, status}."""
    if isinstance(guide, str):
        parsed = _parse_guide(guide)
        guide = parsed if isinstance(parsed, (dict, list)) else [s.strip() for s in guide.splitlines() if s.strip()]
    if isinstance(guide, list):
        guide = {"intro": "Please check only these points:", "steps": guide}
    if not guide.get("steps"):
        raise ToolError("The guide needs at least one step")
    guide.setdefault("ifFails", 'If any check fails, do not sign off: choose "Still not fixed" and add a photo. Your case will be reopened.')
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("REPAIRED",), "start verification")
        verification_id = _next_id(conn, "verifications", "verification_id", "V", 4)
        conn.execute(
            "INSERT INTO verifications (verification_id, case_id, protocol, outcome, evidence_notes, photo_path, created_at, completed_at) VALUES (?, ?, ?, NULL, NULL, NULL, ?, NULL)",
            (verification_id, case_id, json.dumps(guide), _now(conn)),
        )
        _save(conn, case_id, status="PENDING_SIGNOFF", verification_status="pending")
        _emit(conn, case_id, "verification.requested", "Buyer asked to verify the repair and sign off; developer sign-off also required")
    return {"ok": True, "verification_id": verification_id, "status": "PENDING_SIGNOFF"}


@_returns_errors
def request_extra_inspection(case_id: str, reasons: list[str], recommended_action: Optional[str] = None,
                             title: Optional[str] = None, keep_status: bool = False) -> dict:
    """RecurrenceAgent: ask SDP staff to approve an extra inspection (-> ESCALATION_PENDING) and email
    them. Links the case to the open systemic issue for the same category/block/stack if there is one
    (e.g. SI-002), otherwise creates one. Call check_escalation first; reasons come from it.
    keep_status=True (a new report on its 3rd occurrence / in a stack cluster): the case keeps its status so
    its booked inspection visit goes ahead; if SDP approves, that visit becomes the detailed inspection.
    Returns {ok, approval_id, issue_id, reused_issue, email_status}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        if case["status"] in ("INVALID", "CLOSED"):
            raise ToolError(f"Case {case_id} is {case['status']}; only open cases can be escalated")
        if not case["category"]:
            raise ToolError(f"Case {case_id} has no category yet; run intake first")
        if conn.execute("SELECT 1 FROM approvals WHERE case_id = ? AND status = 'pending'", (case_id,)).fetchone():
            raise ToolError(f"Case {case_id} already has a pending extra-inspection request")
        now = _now(conn)
        unit = _unit(conn, case["unit_id"])
        related = _related_cases(conn, case, unit)
        stack_ids = [r["case_id"] for r in related] + [case_id]
        cluster = [*({"unit_id": r["unit_id"], "reopen_count": r["reopen_count"] or 0} for r in related),
                   {"unit_id": case["unit_id"], "reopen_count": case["reopen_count"] or 0}]
        reopened = sum(1 for x in cluster if x["reopen_count"] > 0)
        per_unit: dict[str, int] = {}
        for x in cluster:
            per_unit[x["unit_id"]] = per_unit.get(x["unit_id"], 0) + 1
        # Same score the SDP Systemic Issues page shows for this block + stack + category cluster.
        confidence = cluster_confidence(len(per_unit), sum(1 for n in per_unit.values() if n > 1), sum(x["reopen_count"] for x in cluster))

        approval_id = _next_id(conn, "approvals", "approval_id", "APR", 4)
        conn.execute(
            "INSERT INTO approvals (approval_id, case_id, reasons, status, decided_by, created_at, decided_at) VALUES (?, ?, ?, 'pending', NULL, ?, NULL)",
            (approval_id, case_id, json.dumps(reasons), now),
        )
        issue = _open_issue(conn, case["category"], unit)
        if issue:
            issue_id = issue["issue_id"]
            related = list(dict.fromkeys([*json.loads(issue["related_cases"] or "[]"), *stack_ids]))
            conn.execute(
                "UPDATE systemic_issues SET related_cases = ?, recurrence_count = ?, reopened_count = MAX(reopened_count, ?), "
                "confidence = MAX(COALESCE(confidence, 0), ?), status = 'open', approval_id = ?, "
                "recommended_action = COALESCE(?, recommended_action) WHERE issue_id = ?",
                (json.dumps(related), len(related), reopened, confidence, approval_id, recommended_action, issue_id),
            )
        else:
            issue_id = _next_id(conn, "systemic_issues", "issue_id", "SI", 3)
            conn.execute(
                """INSERT INTO systemic_issues (issue_id, title, category, block, stack, related_cases, recurrence_count, reopened_count,
                   confidence, detected_at, status, recommended_action, approval_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)""",
                (issue_id, title or (case["sub_category"] or "").replace("_", " ").capitalize() or config.CATEGORY_LABEL.get(case["category"]),
                 case["category"], unit["block"], unit["stack"], json.dumps(stack_ids), len(stack_ids), reopened,
                 confidence, now,
                 recommended_action or f"Extra inspection of {case['unit_id']} and the unit above; check the shared riser for stack {unit['block']}-{unit['stack']}.",
                 approval_id),
            )
        if not keep_status:
            _save(conn, case_id, status="ESCALATION_PENDING")
        _emit(conn, case_id, "recurrence.detected", " ".join(reasons), agent="RecurrenceAgent")
        _emit(conn, case_id, "inspection.requested", f"Extra inspection requested ({issue_id}); waiting for SDP approval",
              agent="RecurrenceAgent", approval_id=approval_id, issue_id=issue_id)
    email = send_email(
        os.getenv("SDP_STAFF_EMAIL") or config.SDP_STAFF_EMAIL, f"[Approval needed] Extra inspection for {case_id} ({issue_id})",
        f"Approval is needed for case {case_id} at {case['unit_id']} "
        f"({config.CATEGORY_LABEL.get(case['category'], case['category'])}: {case['summary'] or 'no summary'}) "
        f"for a detailed inspection.\n\n"
        "Why:\n" + "\n".join(f"- {r}" for r in reasons),
        case_id,  # records email.sent on the case and lets the email link to it
    )
    return {"ok": True, "approval_id": approval_id, "issue_id": issue_id, "reused_issue": issue is not None, "email_status": email["status"]}


@_returns_errors
def attach_inspection_brief(case_id: str, brief: dict | str) -> dict:
    """InitialInspectionAgent: after SDP approves (the case needs an approved request), save the technician's
    pre-inspection brief and move the case to EXTRA_INSPECTION (then book the visit with assign_technician).
    brief keys shown in the app: timeline [{at, text}], photoComparison, neighbouringUnits [{unitId, cases, last}],
    likelyComponents [...], checklist [...]. Returns {ok, status}."""
    if isinstance(brief, str):
        brief = _parse_guide(brief)
        if not isinstance(brief, dict):
            raise ToolError("brief must be a JSON object with timeline, photoComparison, neighbouringUnits, likelyComponents, checklist")
    if not brief.get("checklist"):
        raise ToolError("The brief needs a checklist")
    with _connect() as conn:
        case = _get_case(conn, case_id)
        # Usually ESCALATION_PENDING; an approved request can also be on a case in another status (e.g. seeded
        # APR-0002 on a CLOSED case), and approval moves it to EXTRA_INSPECTION like the web app always has.
        if case["status"] == "INVALID":
            raise ToolError(f"Cannot attach an inspection brief: case {case_id} is INVALID")
        if not conn.execute("SELECT 1 FROM approvals WHERE case_id = ? AND status = 'approved'", (case_id,)).fetchone():
            raise ToolError(f"Case {case_id} has no approved extra-inspection request")
        now = _now(conn)
        brief = {"generatedAt": now, **brief}
        conn.execute(
            "INSERT INTO inspection_briefs (case_id, brief, created_at) VALUES (?, ?, ?) ON CONFLICT(case_id) DO UPDATE SET brief = excluded.brief, created_at = excluded.created_at",
            (case_id, json.dumps(brief), now),
        )
        _save(conn, case_id, status="EXTRA_INSPECTION", **_cleared_verdict(case))
        _emit(conn, case_id, "agent.step", f"Inspection brief ready: {len(brief['checklist'])}-point checklist", agent="InitialInspectionAgent")
    return {"ok": True, "status": "EXTRA_INSPECTION"}


def _email_disabled_reason() -> Optional[str]:
    """Why emails are only logged (EMAIL_ENABLED=false or no Gmail login), or None when they can be sent."""
    if db.SESSIONS_ENABLED:  # the public demo never sends real email, whatever .env says
        return "email is off in the hosted demo"
    if os.getenv("EMAIL_ENABLED", "true").lower() != "true":
        return "EMAIL_ENABLED is false"
    if not os.getenv("GMAIL_ADDRESS") or not os.getenv("GMAIL_APP_PASSWORD"):
        return "GMAIL_ADDRESS / GMAIL_APP_PASSWORD not set"
    return None


def _email_context(to: str, case_id: Optional[str]) -> dict:
    """Who the email is for (name, role) and its case row, for email_render. Empty when the lookup fails."""
    try:
        with _connect() as conn:
            buyer = conn.execute("SELECT name FROM buyers WHERE email = ?", (to,)).fetchone()
            worker = conn.execute("SELECT name FROM technicians WHERE email = ?", (to,)).fetchone()
            case = conn.execute("SELECT * FROM cases WHERE case_id = ?", (case_id,)).fetchone() if case_id else None
    except Exception:
        return {}
    if buyer:
        name, role = buyer["name"], "buyer"
    elif worker:
        name, role = worker["name"], "technician"
    elif to == (os.getenv("SDP_STAFF_EMAIL") or config.SDP_STAFF_EMAIL):
        name, role = config.SDP_STAFF_NAME, "staff"
    else:
        name, role = None, None
    return {"name": name, "role": role, "case": dict(case) if case else None}


def _smtp_send(to: str, subject: str, body: str, case_id: Optional[str] = None) -> Optional[str]:
    """Send one email via Gmail SMTP, laid out by email_render (sender name, clean subject, HTML + plain text);
    EMAIL_REDIRECT_TO sends it to the demo inbox instead. Returns None when sent, otherwise the error."""
    sender = os.getenv("GMAIL_ADDRESS", "")
    redirect = os.getenv("EMAIL_REDIRECT_TO", "").strip()
    try:
        subject, text, html = email_render.render(
            subject, body, to=to, redirected=bool(redirect) and redirect != to,
            app_url=os.getenv("FRONTEND_BASE_URL") or config.APP_URL, **_email_context(to, case_id))
        msg = MIMEMultipart("mixed")
        msg["From"] = formataddr((os.getenv("EMAIL_FROM_NAME") or "SimePhony Defect Care", sender))
        msg["To"] = redirect or to
        msg["Subject"] = subject

        alt_part = MIMEMultipart("alternative")
        alt_part.attach(MIMEText(text, "plain", "utf-8"))
        alt_part.attach(MIMEText(html, "html", "utf-8"))
        msg.attach(alt_part)

        ics_data = None
        if case_id:
            try:
                from calendar_utils import generate_ics

                event = get_calendar_event(case_id)
                if event:
                    recipient_email = redirect or to
                    organizer_mail = f"mailto:{sender}" if sender else None
                    attendee_list = [recipient_email] if recipient_email else None
                    ics_data = generate_ics(
                        event["case_id"],
                        event["summary"],
                        event["start"],
                        end=event.get("end"),
                        description=event.get("description", ""),
                        job=event.get("job", "Inspection Visit"),
                        organizer=organizer_mail,
                        attendees=attendee_list,
                    )
            except Exception as e:
                log.warning("Could not generate .ics for case %s: %s", case_id, e)

        if ics_data:
            cal_part = MIMEBase("text", "calendar")
            cal_part.set_payload(ics_data)
            cal_part.replace_header("Content-Type", 'text/calendar; method=REQUEST; charset="utf-8"')
            cal_part.add_header("Content-Disposition", "attachment", filename="invite.ics")
            msg.attach(cal_part)

        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
            smtp.login(sender, os.getenv("GMAIL_APP_PASSWORD", ""))
            smtp.send_message(msg)
        return None
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def send_email(to: str, subject: str, body: str, case_id: Optional[str] = None) -> dict:
    """Send an email via Gmail SMTP, always save it to the outbox and record email.sent. Never raises.
    EMAIL_ENABLED=false only logs; EMAIL_REDIRECT_TO sends every email to one demo inbox.
    Inside a web request (use_connection) the email is only queued: routes.py sends it with
    deliver_queued_emails after the commit, so a rolled-back request sends nothing.
    Returns {status: "sent" | "queued" | "logged, not sent", email_id, error}."""
    recipient = os.getenv("EMAIL_REDIRECT_TO", "").strip() or to
    status, error = "logged, not sent", _email_disabled_reason()
    if error is None:
        if _shared_conn.get() is not None:
            status = "queued"
        else:
            error = _smtp_send(recipient, subject, body, case_id)
            status = "sent" if error is None else "logged, not sent"

    email_id = None
    try:
        with _connect() as conn:
            email_id = db.next_record_id(conn, "outbox")
            conn.execute(
                "INSERT INTO outbox (email_id, case_id, to_addr, subject, body, status, error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (email_id, case_id, recipient, subject, body, status, error, _now(conn)),
            )
            _emit(conn, case_id, "email.sent", f"📧 Email to {recipient}: {subject}", to=recipient, subject=subject, status=status)
    except Exception as e:
        email_id = None
        error = f"{error + '; ' if error else ''}outbox write failed: {e}"
    return {"status": status, "email_id": email_id, "error": error}


def deliver_queued_emails() -> int:
    """Send the outbox rows that web requests queued (run after the commit, in the background).
    Each row is claimed first, so two passes never send the same email. Returns how many were sent."""
    with db.get_conn() as conn:
        queued = conn.execute("SELECT email_id, to_addr, subject, body, case_id FROM outbox WHERE status = 'queued' ORDER BY email_id").fetchall()
    sent = 0
    for row in queued:
        with db.get_conn() as conn:
            claimed = conn.execute("UPDATE outbox SET status = 'sending' WHERE email_id = ? AND status = 'queued'", (row["email_id"],)).rowcount
        if not claimed:
            continue
        error = _email_disabled_reason() or _smtp_send(row["to_addr"], row["subject"], row["body"], row["case_id"])
        with db.get_conn() as conn:
            conn.execute("UPDATE outbox SET status = ?, error = ? WHERE email_id = ?",
                         ("sent" if error is None else "logged, not sent", error, row["email_id"]))
        sent += error is None
    return sent


@_returns_errors
def notify_buyer(case_id: str, title: str, body: str, email: bool = True) -> dict:
    """CommsAgent: post an update to the buyer's in-app inbox and, by default, email it. Run the
    liability guardrail on the text first. Returns {ok, message_id, email_status}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        buyer = conn.execute("SELECT email FROM buyers WHERE buyer_id = ?", (case["buyer_id"],)).fetchone()
        calendar_event = _calendar_event(conn, case)
        message_id = db.next_record_id(conn, "buyer_messages")
        conn.execute(
            "INSERT INTO buyer_messages (message_id, case_id, title, body, created_at) VALUES (?, ?, ?, ?, ?)",
            (message_id, case_id, title, body, _now(conn)),
        )
        _emit(conn, case_id, "agent.step", f'Sent buyer update "{title}"', agent="CommsAgent")
    email_body = _calendar_email_body(body, case_id, calendar_event)
    email_status = send_email(buyer["email"], f"[{case_id}] {title}", email_body, case_id)["status"] if email and buyer else None
    return {"ok": True, "message_id": message_id, "email_status": email_status}


@_returns_errors
def notify_technician(case_id: str, subject: str, body: str, technician_id: Optional[str] = None) -> dict:
    """Email the case's technician (or another worker, e.g. the support subcontractor) about a job.
    Returns {ok, to, email_status}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        worker = _worker(conn, technician_id or case["technician_id"])
        calendar_event = _calendar_event(conn, case)
    if worker is None:
        raise ToolError(f"Case {case_id} has no technician to notify")
    email = send_email(worker["email"], f"[{case_id}] {subject}", _calendar_email_body(body, case_id, calendar_event), case_id)
    return {"ok": True, "to": worker["technician_id"], "email_status": email["status"]}


@_returns_errors
def log_agent_step(case_id: Optional[str], agent: str, message: str, data: Optional[dict] = None) -> dict:
    """Record what an agent did (agent.step event) for the SDP agent-trace page. case_id may be null for
    system-wide steps. Returns {ok, event_id}."""
    with _connect() as conn:
        if case_id:
            _get_case(conn, case_id)
        event_id = _emit(conn, case_id, "agent.step", message, agent=agent, **({"data": data} if data else {}))
    return {"ok": True, "event_id": event_id}


# =====================================================================
# Human actions (buyer / technician / SDP screens). Not exposed over MCP:
# these are decisions a person makes, so an AI client must not take them.
# Their error messages are shown to people in the web app.
# =====================================================================

def _log_assignment(conn: sqlite3.Connection, case_id: str, worker_id: str, outcome: str, job: str,
                    reason: Optional[str] = None, slot_id: Optional[str] = None) -> None:
    """assignment_history: every accept (ACCEPTED) and every decline or hand-over (REJECTED, with the reason),
    with the job it was for (inspection visit / detailed inspection / repair)."""
    conn.execute(
        "INSERT INTO assignment_history (assignment_id, case_id, technician_id, slot_id, outcome, rejected_reason, created_at, job) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (db.next_record_id(conn, "assignment_history"), case_id, worker_id, slot_id, outcome, reason, _now(conn), job),
    )


def _fmt_hours(h: float) -> str:
    if h >= 8:
        return "about 1 day"
    n = f"{h:.1f}" if h % 1 else f"{int(h)}"
    return f"about {n} hour{'' if h == 1 else 's'}"


def _room_label(unit_id: str, value: Optional[str]) -> Optional[str]:
    """Resolve a pinned room or detailed intake location to its floor-plan room label."""
    if not value:
        return None
    import floor_plan

    text = value.strip()
    labels = [room["label"] for room in floor_plan.layout_for(unit_id)["rooms"]]
    matches = [
        label for label in labels
        if re.search(rf"(?<!\w){re.escape(label)}(?!\w)", text, re.IGNORECASE)
    ]
    return matches[0].casefold() if len(matches) == 1 else None


LATENT_DEFECT_REVIEW = "POSSIBLE_LATENT_DEFECT"


def _repaired_recurrence(conn: sqlite3.Connection, unit_id: str, category: Optional[str],
                             room: Optional[str]) -> Optional[dict]:
    """The most recent repaired case in this unit with the same category and room, or None.
    Returns {case_id, repaired_at}: the earlier repair a post-DLP report recurs (#141, #144)."""
    if not category or not room:
        return None
    requested_category = category.strip().casefold()
    requested_room = _room_label(unit_id, room)
    if not requested_category or not requested_room:
        return None

    previous = conn.execute(
        """SELECT case_id, category, pin_room, location_in_unit, repaired_at, closed_at FROM cases
           WHERE unit_id = ? AND status IN ('REPAIRED', 'CLOSED', 'FIXED')
           ORDER BY COALESCE(repaired_at, closed_at, created_at) DESC, case_id DESC""",
        (unit_id,),
    ).fetchall()
    for case in previous:
        if ((case["category"] or "").strip().casefold() == requested_category
                and _room_label(unit_id, case["pin_room"] or case["location_in_unit"]) == requested_room):
            return {"case_id": case["case_id"], "repaired_at": case["repaired_at"] or case["closed_at"]}
    return None


@_returns_errors
def create_case(unit_id: str, buyer_id: str, description: str, preferred_slot: Optional[str] = None, photo: Optional[str] = None,
                pin: Optional[dict] = None, category: Optional[str] = None, room: Optional[str] = None) -> dict:
    """Buyer reports a defect (-> SUBMITTED; accepted post-DLP recurrences wait in PENDING_REVIEW).
    preferred_slot: the visit time the buyer picked (ISO). photo: data URL or local file path. pin: where the buyer tapped the unit floor plan,
    {x, y, room} from floor_plan.resolve_pin (x, y None for "Whole unit"); IntakeAgent then takes the room from it.
    category and room are the intake classification used for the post-DLP recurrence check.
    Returns {ok, case_id, status, preferred_visit_at, photo}."""
    if not description.strip():
        raise ToolError("Please describe the problem.")
    with _connect() as conn:
        if not conn.execute("SELECT 1 FROM buyers WHERE buyer_id = ? AND unit_id = ?", (buyer_id, unit_id)).fetchone():
            raise ToolError("Unknown buyer or unit.")
        unit = conn.execute("SELECT unit_id, vp_date FROM units WHERE unit_id = ?", (unit_id,)).fetchone()
        from agents.simephony.kb import dlp_status

        dlp = dlp_status(dict(unit), _now(conn))
        report_room = room or (pin.get("room") if pin else None)
        earlier = _repaired_recurrence(conn, unit_id, category, report_room) if dlp["status"] == "after" else None
        if dlp["status"] == "after" and not earlier:
            # Keep the response code aligned with kb/invalid_defect_reasons.yaml.
            # RM4.8M latent-defect liability: only allow a documented same-category, same-room recurrence.
            raise ToolError(
                f"POST_DLP_SUBMISSION: This report was rejected because the defect liability period ended on "
                f"{dlp['dlp_end']}. After the DLP, only a defect in the same category and room as a previously "
                "repaired issue can be reported; brand-new issues must be referred to the developer directly."
            )
        # Issue #142: an accepted post-DLP recurrence requires SDP review before any visit is booked.
        is_post_dlp_recurrence = earlier is not None
        case_status = "PENDING_REVIEW" if is_post_dlp_recurrence else "SUBMITTED"
        preferred = norm(preferred_slot) if preferred_slot else None
        case_id = _next_id(conn, "cases", "case_id", "C", 4)
        conn.execute(
            """INSERT INTO cases (case_id, unit_id, buyer_id, status, category, location_in_unit, description,
                                 occurrence_count, reopen_count, preferred_visit_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)""",
            (case_id, unit_id, buyer_id, case_status, category if is_post_dlp_recurrence else None,
             report_room if is_post_dlp_recurrence else None, description.strip(), preferred, _now(conn)),
        )
        if pin:  # pin columns only when there is a pin: reports without one work on a database not yet migrated
            _save(conn, case_id, pin_x=pin.get("x"), pin_y=pin.get("y"), pin_room=pin.get("room"))
        saved = _save_photo(conn, case_id, photo, "original")
        _emit(conn, case_id, "case.created", f"Buyer submitted a defect report{' with photo' if saved else ''}", preferred_visit_at=preferred)
        if is_post_dlp_recurrence:
            _emit(
                conn, case_id, "case.review_requested",
                "Post-DLP recurrence detected. Flagged for SDP review to determine developer liability for latent defect.",
                agent="create_case", confidence_score=1.0, previous_status="SUBMITTED",
                # Issue #144: the SDP review list shows the reason and links the earlier repair.
                reason_code=LATENT_DEFECT_REVIEW, earlier_case_id=earlier["case_id"],
                earlier_repaired_at=earlier["repaired_at"],
            )
    return {"ok": True, "case_id": case_id, "status": case_status, "preferred_visit_at": preferred, "photo": saved}


@_returns_errors
def add_photo(case_id: str, photo: str, kind: str) -> dict:
    """Attach a photo (data URL or local path) to a case. kind: original | reopen | verdict | repair | verification."""
    with _connect() as conn:
        _get_case(conn, case_id)
        saved = _save_photo(conn, case_id, photo, kind)
    return {"ok": True, **saved}


@_returns_errors
def answer_follow_up(case_id: str, answer: str, photo: Optional[str] = None, preferred_slot: Optional[str] = None,
                     resume: bool = False) -> dict:
    """Buyer answers IntakeAgent's question (optionally with a photo or a new visit time). Appends it to the
    description; the case stays INFO_NEEDED until intake runs again (save_intake_result). resume=True: the case
    goes back to SUBMITTED now, for agents that run after the request (the web app with USE_AI_AGENTS=only).
    Returns {ok, description, preferred_visit_at}."""
    if not answer.strip():
        raise ToolError("Please type an answer.")
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("INFO_NEEDED",), "answer a follow-up question", "This case isn't waiting for more information.")
        description = f"{case['description']}\n{answer.strip()}"
        preferred = norm(preferred_slot) if preferred_slot else norm(case.get("preferred_visit_at"))
        _save(conn, case_id, description=description, preferred_visit_at=preferred,
              **({"status": "SUBMITTED", "follow_up_question": None} if resume else {}))
        _save_photo(conn, case_id, photo, "original")
        if resume:
            _emit(conn, case_id, "case.answered", f'Buyer answered: "{answer.strip()[:200]}"')
    return {"ok": True, "description": description, "preferred_visit_at": preferred}


@_returns_errors
def respond_to_assignment(case_id: str, accept: bool, reason: str = "", technician_id: Optional[str] = None) -> dict:
    """The assigned worker accepts or hands over the case's current job (inspection visit, extra inspection
    or repair). technician_id: the worker responding (must be the one assigned).
    Accept (booking PENDING) -> CONFIRMED; the case keeps its status.
    Hand over (reason required; also after accepting, e.g. an emergency) -> their booking is cancelled, the
    technician is cleared and booking_status is REJECTED with the hand-over details; the case keeps its status.
    TriageAgent then gives the job to a colleague: handover_options here (same as get_reassignment_options),
    then reassign_job. Returns {ok, status, booking_status, job, start (the job's booked time),
    needs_reassignment, rejected_technicians, handover_options}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        kind = JOB_KIND.get(case["status"])
        if kind is None or not case["technician_id"]:
            raise ToolError("This case has no job to accept or hand over right now.")
        if technician_id and case["technician_id"] != technician_id:
            raise ToolError("This job is assigned to another technician.")
        worker_id = case["technician_id"]
        label = _worker_label(_worker(conn, worker_id))
        job = JOB_NAME[case["status"]]
        booked = conn.execute(
            "SELECT slot_id, start_at FROM slots WHERE case_id = ? AND kind = ? AND technician_id = ? ORDER BY start_at",
            (case_id, kind, worker_id),
        ).fetchall()
        starts = [norm(r["start_at"]) for r in booked]
        if accept:
            if case["booking_status"] != "PENDING":
                raise ToolError("You've already accepted this job.")
            _log_assignment(conn, case_id, worker_id, "ACCEPTED", job, slot_id=booked[0]["slot_id"] if booked else None)
            _save(conn, case_id, booking_status="CONFIRMED")
            _emit(conn, case_id, "booking.confirmed", f"{label} accepted the {job}", technician_id=worker_id)
            return {"ok": True, "status": case["status"], "booking_status": "CONFIRMED", "job": job, "start": starts[0] if starts else None,
                    "needs_reassignment": False, "rejected_technicians": _declined_technicians(conn, case_id), "handover_options": []}

        reason = reason.strip()
        if not reason:
            raise ToolError("Please give a reason.")
        declined = case["booking_status"] == "PENDING"
        _log_assignment(conn, case_id, worker_id, "REJECTED", job, reason)
        _release_worker(conn, case_id, kind, worker_id)
        _save(conn, case_id, technician_id=None, booking_status="REJECTED", handed_over_from=worker_id, handover_reason=reason,
              handed_over_at=_now(conn), handover_prev_slot=starts[0] if starts else None)
        _emit(conn, case_id, "booking.rejected", f"{label} {'declined' if declined else 'can no longer do'} the {job}: {reason}",
              technician_id=worker_id, reason=reason)
        case_now = _get_case(conn, case_id)
        options = _reassignment_options(conn, case_now, kind, _handover_current(conn, case_now, kind))
        rejected = _declined_technicians(conn, case_id)
    return {"ok": True, "status": case["status"], "booking_status": "REJECTED", "job": job, "start": starts[0] if starts else None,
            "needs_reassignment": True, "rejected_technicians": rejected, "handover_options": options}


@_returns_errors
def book_repair(case_id: str, start: str, technician_id: Optional[str] = None) -> dict:
    """Buyer books the repair after a VALID verdict, at a start time from get_booking_options(kind=repair).
    The job takes the repair plan's hours (several 2-hour blocks) and the worker still has to accept it
    (booking_status PENDING). technician_id: any worker free for that option; default is the extra
    inspection's subcontractor if free, else the first. Returns {ok, status, start, technician_id, repair_hours, duration}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("VALID",), "book a repair", "This case isn't ready for a repair booking.")
        option = next((o for o in _repair_options(conn, case) if o["start"] == norm(start)), None)
        if option is None:
            raise ToolError("That repair time is no longer available. Please choose another.")
        worker_ids = [w["technician_id"] for w in option["workers"]]
        if technician_id and technician_id not in worker_ids:
            raise ToolError(f"{technician_id} is not free for the whole repair at {fmt_datetime(option['start'])}")
        worker_id = technician_id or (case["support_id"] if case.get("support_id") in worker_ids else worker_ids[0])
        plan = _case_repair_plan(case)
        _release(conn, case_id, "repair")
        for s in option["slots"]:
            _book(conn, case_id, worker_id, s, "repair")
        _save(conn, case_id, inspector_id=case.get("inspector_id") or case["technician_id"], technician_id=worker_id,
              repair_hours=plan["hours"], status="REPAIR_BOOKED", **_pending_assignment(case))
        duration = _fmt_hours(plan["hours"])
        _emit(conn, case_id, "repair.booked",
              f"Repair booked for {fmt_datetime(option['start'])} ({duration}) with {_worker_label(_worker(conn, worker_id))}",
              technician_id=worker_id, start=option["start"])
    try:
        _send_calendar_invite_if_standalone(case_id)
    except Exception as e:
        print(f"⚠️ Calendar API failed, falling back to .ics: {e}")
    return {"ok": True, "status": "REPAIR_BOOKED", "start": option["start"], "technician_id": worker_id,
            "repair_hours": plan["hours"], "duration": duration}


def _require_accepted_job(case: dict, action: str) -> None:
    if case["booking_status"] == "PENDING":
        raise ToolError(f"Accept the job before {action}.")
    if case["booking_status"] in ("REJECTED", "NEEDS_STAFF"):
        raise ToolError("This job is waiting for a technician.")


# repair_estimate_reason when the technician chose the duration (the web app shows "set by your technician").
TECHNICIAN_ESTIMATE = "Set by the technician at the inspection"

# Every verdict field. A new inspection (or SDP's own verdict) clears them all, so an old reading never sticks.
VERDICT_FIELDS = ("inspection_outcome", "verdict_note", "verdict_at", "verdict_rule_id", "verdict_reading",
                  "verdict_unit", "verdict_reason_code", "verdict_suggestion", "verdict_agreed",
                  "verdict_disagree_reason")

# The verdict each rule suggestion points to (#131). A suggestion only: the technician makes the final call.
SUGGESTED_VERDICT = {"likely_defect": "VALID", "within_limit": "INVALID"}
SUGGESTION_LABEL = {"likely_defect": "likely a real defect", "within_limit": "within the limit"}


def _cleared_verdict(case: dict) -> dict:
    """VERDICT_FIELDS set to None. Skips columns the case row doesn't have (a DB not migrated yet, e.g. seed.db
    used over a shared connection), so the clear never fails where nothing could have been saved."""
    return {k: None for k in VERDICT_FIELDS if k in case}


def _verdict_measurement_fields(measurement: Optional[dict]) -> dict:
    """Check an optional verdict measurement {rule_id, reading} against kb/tolerances.yaml and return the columns to save.
    reading: a number in the rule's unit for a "measure" rule, true / false for a "yes_no" rule. The unit is not sent:
    it is copied from the rule, so a reading can't be saved in the wrong unit."""
    if measurement is None:
        return {}
    from agents.simephony import kb
    rule_id, reading = measurement.get("rule_id"), measurement.get("reading")
    if not rule_id or reading is None:
        raise ToolError("A measurement needs the rule it is for and the reading.")
    if isinstance(reading, float) and not math.isfinite(reading):
        raise ToolError("The reading must be a real number.")
    try:
        kb.check_measurement(rule_id, reading)  # unknown rule, wrong kind of reading or a negative number -> ValueError
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    return {"verdict_rule_id": rule_id, "verdict_reading": float(reading),  # True / False -> 1.0 / 0.0
            "verdict_unit": kb.get()["rules"][rule_id].get("unit")}


def verdict_measurement(case: dict) -> Optional[dict]:
    """The saved verdict measurement as {rule_id, reading, unit}, or None. A yes_no reading (saved with no unit)
    comes back as true / false. Reads only the saved row, so it still works if the rule later leaves the KB."""
    if not case.get("verdict_rule_id") or case.get("verdict_reading") is None:
        return None
    unit = case.get("verdict_unit")
    reading = case["verdict_reading"]
    return {"rule_id": case["verdict_rule_id"], "reading": bool(reading) if unit is None else reading, "unit": unit}


def _suggestion_fields(verdict: str, measurement: Optional[dict], disagree_reason: Optional[str]) -> dict:
    """Did the technician agree with the rule's suggestion for their measurement (#131)? Returns the columns to save.
    Going against it needs one short line of reason, so SDP can see where the rules and the technicians disagree.
    No measurement means no suggestion: nothing is saved and no reason is asked for."""
    if measurement is None:
        return {}
    from agents.simephony import kb
    answer = kb.check_measurement(measurement["rule_id"], measurement["reading"])["answer"]
    agreed = SUGGESTED_VERDICT.get(answer) == verdict
    reason = (disagree_reason or "").strip()
    if not agreed and not reason:
        raise ToolError(f"The rule suggests {SUGGESTION_LABEL[answer]}, but you chose {verdict.title()}. "
                        "Add one short line saying why.")
    return {"verdict_suggestion": answer, "verdict_agreed": 1 if agreed else 0,
            "verdict_disagree_reason": None if agreed else reason}


def verdict_suggestion(case: dict) -> Optional[dict]:
    """The saved rule suggestion and whether the technician agreed: {answer, agreed, disagree_reason}, or None."""
    if not case.get("verdict_suggestion"):
        return None
    return {"answer": case["verdict_suggestion"], "agreed": bool(case.get("verdict_agreed")),
            "disagree_reason": case.get("verdict_disagree_reason")}


def _invalid_review_message(tech_name: str, note: str, reason_code: Optional[str], reading: Optional[dict],
                            disagree_reason: Optional[str] = None) -> str:
    """What SDP reads on the review card for a technician's Invalid verdict: the note, the reason and the reading."""
    from agents.simephony import kb
    text = f'{tech_name} marked this not a defect: "{note}"'
    if reason_code:
        text += f' Reason: {kb.get()["reasons"][reason_code]["label"]}.'
    rule = kb.get()["rules"].get(reading["rule_id"]) if reading else None
    if rule and rule["check"] == "measure":
        side = "above" if rule["op"] == ">" else "below"
        text += (f' Measured {rule["metric"]}: {reading["reading"]:g} {rule["unit"]}'
                 f' (a defect {side} {rule["threshold"]:g} {rule["unit"]}).')
    elif rule:
        text += f' {rule["question"]} {"Yes" if reading["reading"] else "No"}.'
    if disagree_reason:
        text += f" Went against the rule's suggestion: \"{disagree_reason}\""
    return text


@_returns_errors
def record_verdict(case_id: str, verdict: str, note: str, photo: Optional[str] = None,
                   repair_hours: Optional[float] = None, measurement: Optional[dict] = None,
                   reason_code: Optional[str] = None, disagree_reason: Optional[str] = None) -> dict:
    """Technician's inspection result (the visit must be accepted). VALID -> buyer books a repair.
    INVALID -> PENDING_REVIEW: SDP confirms it (-> INVALID, closed) or overturns it (-> VALID) with resolve_review,
    because rejecting a defect is the developer's decision. repair_hours (VALID only): the technician's
    expected repair duration, 2, 4 or 8 (whole 2-hour blocks, at most a day); repair options and the
    buyer's pages then use it instead of the RepairEstimateAgent.
    measurement (optional, either verdict): {rule_id, reading} for a rule in kb/tolerances.yaml; reading is a
    number in the rule's unit, or true / false for a yes/no rule. The unit is taken from the rule.
    reason_code (optional, INVALID only): why it is not the developer's fault, a code in
    kb/invalid_defect_reasons.yaml (e.g. WEAR_AND_TEAR).
    disagree_reason (#131): one short line, required when a measurement's rule suggests the opposite verdict
    (likely a real defect -> INVALID, or within the limit -> VALID). Whether the technician agreed is saved.
    Returns {ok, status} (PENDING_REVIEW for INVALID)."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("VISIT_SCHEDULED", "EXTRA_INSPECTION"), "record a verdict", "This case isn't waiting for an inspection result.")
        _require_accepted_job(case, "recording the result")
        if verdict not in ("VALID", "INVALID") or not note.strip():
            raise ToolError("Choose Valid or Invalid and add a note.")
        if repair_hours is not None and (verdict != "VALID" or repair_hours not in (2, 4, 8)):
            raise ToolError("The expected repair duration must be 2, 4 or 8 hours, for a valid defect.")
        if reason_code is not None:
            from agents.simephony import kb
            if verdict != "INVALID":
                raise ToolError("A reason code is only for an Invalid result.")
            if reason_code not in kb.get()["reasons"]:
                raise ToolError(f"Unknown reason code {reason_code!r}.")
        measured = _verdict_measurement_fields(measurement)
        suggested = _suggestion_fields(verdict, measurement, disagree_reason)
        _save_photo(conn, case_id, photo, "verdict")
        _finish(conn, case_id, "visit")
        now = _now(conn)
        fields = {**_cleared_verdict(case), **measured, **suggested,
                  "inspection_outcome": "VALID_DEFECT" if verdict == "VALID" else "NOT_A_DEFECT", "verdict_note": note.strip(),
                  "verdict_at": now, "inspector_id": case["technician_id"], "status": verdict}
        if reason_code:
            fields["verdict_reason_code"] = reason_code
        if verdict == "INVALID":
            fields["status"] = "PENDING_REVIEW"  # the technician's verdict is saved; SDP confirms or overturns it
        if repair_hours is not None:
            fields["repair_hours"] = repair_hours
            fields["repair_estimate_reason"] = TECHNICIAN_ESTIMATE
        _save(conn, case_id, **fields)
        details = f"; expected repair about {repair_hours:g} hours" if repair_hours is not None else ""
        extra = {"repair_hours": repair_hours} if repair_hours is not None else {}
        reading = verdict_measurement(fields)
        if reading:
            shown = ("yes" if reading["reading"] else "no") if reading["unit"] is None else f'{reading["reading"]:g} {reading["unit"]}'
            details += f'; measured {shown} ({reading["rule_id"]})'
            extra["measurement"] = reading
        if reason_code:
            details += f"; reason {reason_code}"
            extra["reason_code"] = reason_code
        if suggested:
            extra["agreed_with_rule"] = bool(suggested["verdict_agreed"])
            if not suggested["verdict_agreed"]:
                label = SUGGESTION_LABEL[suggested["verdict_suggestion"]]
                details += f'; went against the rule ({label}): "{suggested["verdict_disagree_reason"]}"'
                extra["disagree_reason"] = suggested["verdict_disagree_reason"]
        _emit(conn, case_id, "verdict.recorded", f'Technician marked {verdict}: "{note.strip()}"{details}', verdict=verdict, **extra)
        if verdict == "INVALID":
            tech = _worker(conn, case["technician_id"])
            _emit(conn, case_id, "case.review_requested",
                  _invalid_review_message(tech["name"] if tech else "The technician", note.strip(), reason_code, reading,
                                          suggested.get("verdict_disagree_reason")),
                  agent="Technician", confidence_score=None, previous_status="INVALID")
    return {"ok": True, "status": fields["status"]}


@_returns_errors
def mark_repaired(case_id: str, repair_note: str, photo: Optional[str] = None) -> dict:
    """Technician marks the repair done (the repair must be accepted) -> REPAIRED, repair.done.
    VerificationAgent then calls start_verification. repair_note should say what was fixed and where.
    Returns {ok, status}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("REPAIR_BOOKED",), "mark repaired", "This case has no booked repair.")
        _require_accepted_job(case, "marking it repaired")
        if not repair_note.strip():
            raise ToolError("Add a repair note.")
        _save_photo(conn, case_id, photo, "repair")
        _finish(conn, case_id, "repair")
        _save(conn, case_id, status="REPAIRED", repair_note=repair_note.strip(), repaired_at=_now(conn),
              buyer_signed=0, developer_signed=0, buyer_signed_at=None, buyer_signoff_note=None, developer_signed_at=None,
              developer_signed_by=None, signoff_reminder_at=None, auto_closed_at=None, signoff_overdue_at=None,
              verification_status="pending", repair_photo_check=None)
        _emit(conn, case_id, "repair.done", f'Technician marked repaired: "{repair_note.strip()}"')
    return {"ok": True, "status": "REPAIRED"}


@_returns_errors
def save_repair_photo_check(case_id: str, check: dict) -> dict:
    """VerificationAgent: keep its repair photo check for the developer sign-off, where SDP decides.
    check = {assessment, observations, confidence, flagged, reason?, model?}. Returns {ok}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("REPAIRED", "PENDING_SIGNOFF"), "save the repair photo check")
        _save(conn, case_id, repair_photo_check=json.dumps({**check, "at": _now(conn)}))
    return {"ok": True}


@_returns_errors
def reject_repair(case_id: str, note: str, decided_by: Optional[str] = None) -> dict:
    """Developer (SDP) sign-off refused: the repair needs more work. PENDING_SIGNOFF -> VALID, so the buyer
    books a new repair. note: why (the buyer and technician see it). Returns {ok, status}."""
    note = " ".join((note or "").split())
    if not note:
        raise ToolError("Please add a short reason; the buyer and technician see it.")
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("PENDING_SIGNOFF",), "reject the repair", "This repair isn't waiting for sign-off.")
        if case["developer_signed_at"]:
            raise ToolError("The developer has already approved this repair.")
        by = decided_by or SDP_SIGNER
        _save(conn, case_id, status="VALID", repaired_at=None, repair_note=None, verification_status=None)
        _emit(conn, case_id, "repair.rejected", f'Repair not accepted by {by}: "{note}"', note=note, decided_by=by)
    return {"ok": True, "status": "VALID"}


@_returns_errors
def record_verification(case_id: str, outcome: str, note: str = "", photo: Optional[str] = None) -> dict:
    """Buyer's check of one repaired defect, as soon as the developer has approved it (other defects in the unit may
    still be open; the unit is signed off only once all are approved and checked).
    FIXED -> the defect is verified (verification_status "verified") and stays PENDING_SIGNOFF: it closes when
    the buyer signs off the whole unit. NOT_FIXED (photo required) -> REOPENED; RecurrenceAgent runs next.
    CANNOT_VERIFY -> stays PENDING_SIGNOFF. Returns {ok, outcome, status, reopen_count?, unit} (unit: unit_signoff_state)."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("PENDING_SIGNOFF",), "record verification", "This defect isn't waiting for your check.")
        if outcome not in ("FIXED", "NOT_FIXED", "CANNOT_VERIFY"):
            raise ToolError("Unknown result.")
        if outcome == "NOT_FIXED" and not photo:
            raise ToolError("Please add a new photo showing the problem.")
        if not case["developer_signed_at"]:
            raise ToolError("You can check this repair once our team has approved it.")
        now = _now(conn)
        saved = _save_photo(conn, case_id, photo, "reopen" if outcome == "NOT_FIXED" else "verification")
        v = conn.execute(
            "SELECT verification_id FROM verifications WHERE case_id = ? ORDER BY created_at DESC, verification_id DESC LIMIT 1", (case_id,)
        ).fetchone()
        if v:
            conn.execute(
                "UPDATE verifications SET outcome = ?, evidence_notes = ?, photo_path = ?, completed_at = ? WHERE verification_id = ?",
                (outcome, note, saved["path"] if saved else None, now, v["verification_id"]),
            )
        _emit(conn, case_id, "verification.completed",
              f"Buyer verification: {outcome.replace('_', ' ').lower()}" + (f' — "{note}"' if note else ""), outcome=outcome)
        result = {"ok": True, "outcome": outcome, "status": "PENDING_SIGNOFF"}
        if outcome == "FIXED":
            # Verified only: the case closes when the buyer signs off the whole unit
            _save(conn, case_id, verification_status="verified")
        elif outcome == "NOT_FIXED":
            _save(conn, case_id, verification_status="not_verified")
            result.update(status="REOPENED", reopen_count=_reopen(conn, case, note or "Buyer verification failed: still not fixed"))
        result["unit"] = unit_signoff_state(conn, case["unit_id"])
    return result


@_returns_errors
def record_signoff(case_id: str, party: str = "developer", signed_by: Optional[str] = None, note: str = "") -> dict:
    """Developer (SDP) sign-off while PENDING_SIGNOFF. Buyers sign off the whole unit with sign_off_unit
    (party="buyer" is refused, so one defect can't close on its own). Returns {ok, both_signed, status}."""
    if party not in ("developer", "buyer"):
        raise ToolError(f"Invalid party {party!r} (use developer / buyer)")
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("PENDING_SIGNOFF",), "sign off", "This case isn't waiting for sign-off.")
        now = _now(conn)
        if party == "developer":
            by = signed_by or SDP_SIGNER
            _save(conn, case_id, developer_signed=1, developer_signed_at=now, developer_signed_by=by)
            _emit(conn, case_id, "signoff.completed", f"Developer signed off ({by})", party="developer")
        else:
            raise ToolError("Buyers sign off the whole unit at once (sign_off_unit), not one defect.")
        closed = _close_if_both_signed(conn, case_id)
    return {"ok": True, "both_signed": closed, "status": "CLOSED" if closed else "PENDING_SIGNOFF"}


# Where an approved held case resumes. Holding cancels a job not done yet, so a held booking step goes back to
# where it gets booked again.
_REVIEW_RESUME = {"SUBMITTED": "SUBMITTED", "INFO_NEEDED": "SUBMITTED", "VISIT_SCHEDULED": "SUBMITTED",
                  "REOPENED": "REOPENED", "EXTRA_INSPECTION": "REOPENED", "ESCALATION_PENDING": "REOPENED",
                  "VALID": "VALID", "REPAIR_BOOKED": "VALID", "REPAIRED": "REPAIRED",
                  "INVALID": "INVALID"}  # a technician's Invalid verdict (record_verdict)


def review_request(conn: sqlite3.Connection, case_id: str) -> Optional[dict]:
    """The latest case.review_requested payload for a case: {message, agent, confidence_score, previous_status, at}."""
    row = conn.execute(
        "SELECT payload, created_at FROM case_events WHERE case_id = ? AND type = 'case.review_requested' "
        "ORDER BY created_at DESC, event_id DESC LIMIT 1", (case_id,)).fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row["payload"] or "{}")
    except ValueError:
        payload = {}
    return {**payload, "at": row["created_at"]} if isinstance(payload, dict) else {"at": row["created_at"]}


@_returns_errors
def resolve_review(case_id: str, approve: bool, note: str = "", decided_by: Optional[str] = None) -> dict:
    """SDP staff decide a case held in PENDING_REVIEW, by an AI agent (flag_case_for_human_review) or by a
    technician's Invalid verdict (record_verdict).
    Approve -> the case resumes from the held step: a new report goes back to SUBMITTED (to be booked), a reopened
    case to REOPENED, a held repair check to REPAIRED, a held repair booking to VALID, and a technician's Invalid
    verdict is confirmed (INVALID, closed).
    Reject -> a new report becomes INVALID (closed, not a defect); a reopened case goes back to CLOSED; a held
    repair goes back to VALID so the repair is redone; a technician's Invalid verdict is overturned (VALID, the
    repair gets booked). Returns {ok, status, previous_status, resume}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        _require_status(case, ("PENDING_REVIEW",), "decide the review", "This case isn't waiting for review.")
        held = review_request(conn, case_id) or {}
        previous = held.get("previous_status") or "SUBMITTED"
        resume = _REVIEW_RESUME.get(previous, "SUBMITTED")
        by = decided_by or SDP_SIGNER
        note = (note or "").strip()
        now = _now(conn)
        if approve:
            status = resume
            fields: dict = {"status": status}
            if status == "SUBMITTED":  # the reviewer accepts the report as it is
                fields.update(follow_up_question=None, missing_info="[]")
            elif status == "INVALID":  # SDP agrees with the technician: not a defect
                fields["closed_at"] = now
        elif resume == "INVALID":  # SDP overturns the technician: it is a defect after all
            status = "VALID"
            fields = {"status": status, "inspection_outcome": "VALID_DEFECT",
                      "verdict_note": note or "Accepted as a defect after SDP review."}
            if "verdict_reason_code" in case:  # the reason for rejecting no longer applies; the reading is kept
                fields["verdict_reason_code"] = None
        elif resume == "REOPENED":
            status = "CLOSED"
            fields = {"status": status, "closed_at": now}
        elif resume in ("REPAIRED", "VALID"):
            status = "VALID"
            fields = {"status": status, "repaired_at": None, "repair_note": None}
        else:
            status = "INVALID"
            fields = {**_cleared_verdict(case), "status": status, "inspection_outcome": "NOT_A_DEFECT", "verdict_at": now, "closed_at": now,
                      "verdict_note": note or "Not accepted as a defect after SDP review."}
        _save(conn, case_id, **fields)
        what = (("confirmed" if approve else "overturned") + " the technician's Invalid verdict" if previous == "INVALID"
                else ("approved" if approve else "rejected") + " the held case")
        _emit(conn, case_id, "case.review_approved" if approve else "case.review_rejected",
              f"{by} {what}" + (f' — "{note}"' if note else ""),
              decided_by=by, previous_status=previous, status=status, held_by=held.get("agent"))
    return {"ok": True, "status": status, "previous_status": previous, "resume": resume}


@_returns_errors
def record_rating(case_id: str, rating: int, comment: str = "") -> dict:
    """Buyer's satisfaction with the repair (1-5 stars, optional comment), once per case after they have
    signed off. Shown in the SDP analytics. Returns {ok, rating}."""
    if not isinstance(rating, int) or not 1 <= rating <= 5:
        raise ToolError("Please choose a rating from 1 to 5 stars.")
    with _connect() as conn:
        case = _get_case(conn, case_id)
        if not case["buyer_signed_at"]:
            raise ToolError("You can rate the repair after you have signed off.")
        if case["buyer_rating"] is not None:
            raise ToolError("You have already rated this repair.")
        comment = (comment or "").strip()
        _save(conn, case_id, buyer_rating=rating, buyer_rating_comment=comment or None, buyer_rated_at=_now(conn))
        _emit(conn, case_id, "feedback.submitted",
              f"Buyer rated the repair {rating}/5" + (f' — "{comment}"' if comment else ""), rating=rating)
    return {"ok": True, "rating": rating}


@_returns_errors
def record_unit_rating(unit_id: str, rating: int, comment: str = "") -> dict:
    """Buyer's satisfaction with a unit sign-off (1-5 stars, optional comment): one rating per sign-off, saved on
    every defect that sign-off closed (so the per-category figures still work). The latest sign-off of the unit that
    is not rated yet. Returns {ok, rating, case_ids}."""
    if not isinstance(rating, int) or not 1 <= rating <= 5:
        raise ToolError("Please choose a rating from 1 to 5 stars.")
    with _connect() as conn:
        last = conn.execute(
            "SELECT MAX(buyer_signed_at) AS at FROM cases WHERE unit_id = ? AND buyer_signed_at IS NOT NULL", (unit_id,)
        ).fetchone()["at"]
        if not last:
            raise ToolError("You can rate the repairs after you have signed off your unit.")
        batch = [r["case_id"] for r in conn.execute(
            "SELECT case_id FROM cases WHERE unit_id = ? AND buyer_signed_at = ? AND buyer_rating IS NULL ORDER BY case_id",
            (unit_id, last))]
        if not batch:
            raise ToolError("You have already rated this sign-off.")
        comment = (comment or "").strip()
        now = _now(conn)
        db.ensure_unit_signoffs(conn)
        conn.execute(
            "UPDATE unit_signoffs SET rating = ?, rating_comment = ?, rated_at = ? WHERE unit_id = ? AND signed_at = ? AND kind = 'signed'",
            (rating, comment or None, now, unit_id, last))
        for case_id in batch:
            _save(conn, case_id, buyer_rating=rating, buyer_rating_comment=comment or None, buyer_rated_at=now)
            _emit(conn, case_id, "feedback.submitted",
                  f"Buyer rated the unit {unit_id} sign-off {rating}/5" + (f' — "{comment}"' if comment else ""),
                  rating=rating, unit_id=unit_id)
    return {"ok": True, "rating": rating, "case_ids": batch}


@_returns_errors
def reopen_case(case_id: str, description: str, photo: str) -> dict:
    """Buyer reopens a CLOSED case within the grace period (rules.yaml grace_period_days, counted on the
    demo clock from closed_at) with a mandatory new photo (-> REOPENED; RecurrenceAgent runs next).
    INVALID cases can't be reopened. Returns {ok, status, reopen_count}."""
    with _connect() as conn:
        case = _get_case(conn, case_id)
        if case["status"] != "CLOSED" or not case["closed_at"] or days_between(case["closed_at"], _now(conn)) > config.GRACE_PERIOD_DAYS:
            raise ToolError(f"Only closed cases can be reopened, within {config.GRACE_PERIOD_DAYS} days of closing.")
        if not photo:
            raise ToolError("A new photo is required to reopen.")
        _save_photo(conn, case_id, photo, "reopen")
        count = _reopen(conn, case, description.strip() or "Problem came back")
    return {"ok": True, "status": "REOPENED", "reopen_count": count}


@_returns_errors
def decide_approval(approval_id: str, approve: bool, decided_by: Optional[str] = None) -> dict:
    """SDP staff decision on an extra-inspection request. Approved: inspection.approved; InitialInspectionAgent
    then attaches the brief and the visit is booked; systemic issue -> under_inspection. Rejected: an
    ESCALATION_PENDING case goes back to VALID for a normal repair booking; a case that kept its status (a new
    report escalated with keep_status) carries on as it was; systemic issue -> monitoring.
    Returns {ok, status, case_id}."""
    status = "approved" if approve else "rejected"
    with _connect() as conn:
        a = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if a is None or a["status"] != "pending":
            raise ToolError("This request has already been decided.")
        case_id = a["case_id"]
        conn.execute("UPDATE approvals SET status = ?, decided_by = ?, decided_at = ? WHERE approval_id = ?",
                     (status, decided_by or SDP_SIGNER, _now(conn), approval_id))
        conn.execute("UPDATE systemic_issues SET status = ? WHERE approval_id = ?", ("under_inspection" if approve else "monitoring", approval_id))
        if approve:
            _emit(conn, case_id, "inspection.approved", f"SDP approved extra inspection ({approval_id})")
        elif _get_case(conn, case_id)["status"] == "ESCALATION_PENDING":
            _save(conn, case_id, status="VALID")
            _emit(conn, case_id, "inspection.rejected", "SDP rejected extra inspection: normal repair booking")
        else:
            _emit(conn, case_id, "inspection.rejected", "SDP rejected extra inspection: the case carries on as booked")
    return {"ok": True, "status": status, "case_id": case_id}


# =====================================================================
# Time rules (run by the system, not exposed over MCP)
# =====================================================================

def signoff_deadline(case: dict) -> str:
    """One defect's own sign-off deadline: SIGNOFF_PERIOD_DAYS from the developer's sign-off. The buyer signs off
    per unit, so screens and the timer use unit_signoff_state()["deadline"], counted from the unit's last approval."""
    start = case.get("developer_signed_at") or case.get("repaired_at") or case.get("verdict_at") or case["created_at"]
    return add_days(start, config.SIGNOFF_PERIOD_DAYS)


def unit_signoff_deadline(conn: sqlite3.Connection, case: dict) -> str:
    """The deadline the buyer sees for a defect: its unit's, once the buyer can check; else its own."""
    return unit_signoff_state(conn, case["unit_id"])["deadline"] or signoff_deadline(case)


def sweep_signoffs() -> list[dict]:
    """Buyer sign-off period, per unit (#75). It starts when the buyer can check, i.e. when SDP has approved every
    open defect in the unit, and lasts config.SIGNOFF_PERIOD_DAYS from the last approval. A unit with any defect
    not approved yet is left alone, so no defect closes while another in the unit isn't ready.
    Once per unit: an in-app reminder config.SIGNOFF_REMINDER_DAYS_BEFORE days before the deadline, then every
    open defect auto-closes together; if any is high urgency the unit is flagged to SDP instead (rules.yaml
    safety.high_urgency.allow_auto_close). Runs on every web request.
    Returns [{case_id, unit_id, action: reminder|auto_closed|overdue}], one entry per defect."""
    done = []
    p, g = config.SIGNOFF_PERIOD_DAYS, config.GRACE_PERIOD_DAYS
    with _connect() as conn:
        now = _now(conn)
        units = [r["unit_id"] for r in conn.execute(
            "SELECT DISTINCT unit_id FROM cases WHERE status = 'PENDING_SIGNOFF' AND buyer_signed_at IS NULL "
            "AND developer_signed_at IS NOT NULL ORDER BY unit_id")]
        for unit_id in units:
            unit = unit_signoff_state(conn, unit_id)
            if not unit["canVerify"]:
                continue
            deadline, started = unit["deadline"], add_days(unit["deadline"], -p)
            cases = [_get_case(conn, cid) for cid in unit["caseIds"]]
            left = days_between(now, deadline)
            refs = "; ".join(f"{c['case_id']} ({c['summary']})" for c in cases)
            high = any(c["urgency"] == "high" for c in cases) and not config.HIGH_URGENCY_AUTO_CLOSE

            def since_start(field: str) -> bool:  # already done for every defect in this sign-off period
                return all(c.get(field) and parse(c[field]) >= parse(started) for c in cases)

            def message(title: str, body: str) -> None:  # one message for the unit, on its first defect
                conn.execute(
                    "INSERT INTO buyer_messages (message_id, case_id, title, body, created_at) VALUES (?, ?, ?, ?, ?)",
                    (db.next_record_id(conn, "buyer_messages"), cases[0]["case_id"], title, body, now),
                )

            def mark(action: str, event: str, text: str, **fields) -> None:
                for c in cases:
                    _save(conn, c["case_id"], **fields)
                    _emit(conn, c["case_id"], event, text, unit_id=unit_id)
                    done.append({"case_id": c["case_id"], "unit_id": unit_id, "action": action})

            if left <= 0:
                if high:
                    if since_start("signoff_overdue_at"):
                        continue
                    mark("overdue", "signoff.overdue",
                         f"Unit {unit_id} sign-off overdue ({p} days). High urgency, so not auto-closed: flagged to SDP",
                         signoff_overdue_at=now)
                    message("Sign-off overdue", f"Unit {unit_id}: {refs}. The {p}-day sign-off period has passed. "
                            "Our team will contact you to confirm the repairs.")
                else:
                    mark("auto_closed", "case.closed", f"Closed automatically with unit {unit_id}: no buyer sign-off within {p} days",
                         status="CLOSED", closed_at=deadline, auto_closed_at=deadline)
                    _record_signoff(conn, unit_id, "auto_closed", deadline, [c["case_id"] for c in cases])
                    message("Repairs closed automatically", f"Unit {unit_id}: {refs}. We didn't receive your sign-off within "
                            f"{p} days, so these repairs were closed. If a problem comes back, you can reopen it within "
                            f"{g} days with a new photo.")
            elif left <= config.SIGNOFF_REMINDER_DAYS_BEFORE and not since_start("signoff_reminder_at"):
                mark("reminder", "signoff.reminder", f"Unit {unit_id} sign-off reminder sent to buyer ({-int(-left)} day(s) left)",
                     signoff_reminder_at=now)
                tail = ("If we don't hear from you, our team will follow up." if high
                        else "After that the repairs will close automatically.")
                message("Reminder: please sign off your repairs", f"Unit {unit_id}: {refs}. Please check each repair and "
                        f"sign off the unit by {fmt_date(deadline)}. {tail}")
    return done


def sweep_visit_reminders() -> list[dict]:
    """Queue one buyer/technician reminder for each visit or repair starting within 24 hours.
    Only once the technician has accepted the job (booking CONFIRMED): before that the time may still change."""
    reminders = []
    with _connect() as conn, use_connection(conn):
        now = parse(_now(conn))
        cases = conn.execute(
            "SELECT * FROM cases WHERE status IN ('VISIT_SCHEDULED', 'EXTRA_INSPECTION', 'REPAIR_BOOKED') "
            "AND booking_status = 'CONFIRMED'"
        ).fetchall()
        sent = set()
        for row in conn.execute(
            "SELECT case_id, payload FROM case_events WHERE type = 'reminder.sent'"
        ):
            try:
                payload = json.loads(row["payload"] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if payload.get("kind") and payload.get("start"):
                sent.add((row["case_id"], payload["kind"], payload["start"]))

        for row in cases:
            case = dict(row)
            event = _calendar_event(conn, case)
            if event is None:
                continue
            start = parse(event["start"])
            hours_until = (start - now).total_seconds() / 3600
            key = (case["case_id"], event["kind"], norm(event["start"]))
            if not 0 <= hours_until <= 24 or key in sent:
                continue

            job, when = event["job"].lower(), fmt_datetime(event["start"])
            calendar = f"Add to Calendar: {calendar_url(case['case_id'])}"
            buyer_body = (
                f"Reminder: your {job} for Case {case['case_id']} is on {when}.\n\n"
                f"Please make sure someone is at unit {case['unit_id']} to let the technician in.\n\n{calendar}"
            )
            tech_body = (
                f"Reminder: you are booked for the {job} at unit {case['unit_id']} on {when} (Case {case['case_id']}).\n\n"
                + (f"Defect: {case['summary']}\n\n" if case.get("summary") else "")
                + calendar
            )
            recipients = []
            if event["buyer"] and event["buyer"].get("email"):
                recipients.append((event["buyer"]["email"], "Upcoming defect visit reminder", buyer_body))
            recipients.extend(
                (worker["email"], "Upcoming job reminder", tech_body)
                for worker in event["technicians"]
                if worker.get("email")
            )
            for address, subject, body in recipients:
                send_email(address, f"[{case['case_id']}] {subject}", body, case["case_id"])
            _emit(
                conn,
                case["case_id"],
                "reminder.sent",
                f"Pre-visit reminder queued for {event['job'].lower()}",
                kind=event["kind"],
                start=key[2],
            )
            sent.add(key)
            reminders.append({"case_id": case["case_id"], "kind": event["kind"], "start": key[2]})
    return reminders
