import os
from datetime import date, time, datetime, timedelta
from decimal import Decimal
from dotenv import load_dotenv
from fastmcp import FastMCP
from database import db, safe
from booking_logic import (
    lock_capacity,
    recalc,
    active_jobs,
    capacity_values,
    create_booking,
    cancel_booking,
    get_booking,
    as_time,
    dec,
)

load_dotenv()
mcp = FastMCP("Home Service MCP")


@mcp.tool
def health_check() -> dict:
    """Check PostgreSQL connectivity."""
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT current_database() AS database, NOW() AS server_time")
        row = cur.fetchone()
    return {
        "status": "ok",
        "database": row["database"],
        "server_time": row["server_time"].isoformat(),
    }


@mcp.tool
def list_technicians(trade: str = "") -> list:
    """List technicians, optionally filtered by trade."""
    with db() as conn, conn.cursor() as cur:
        if trade:
            cur.execute(
                "SELECT * FROM technicians WHERE LOWER(trade)=LOWER(%s) ORDER BY technician_id",
                (trade,),
            )
        else:
            cur.execute("SELECT * FROM technicians ORDER BY technician_id")
        return safe(cur.fetchall())


@mcp.tool
def get_technician(technician_id: str) -> dict:
    """Get a technician by ID."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM technicians WHERE technician_id=%s", (technician_id,)
        )
        row = cur.fetchone()
    return safe(row) if row else {"found": False, "technician_id": technician_id}


@mcp.tool
def get_technician_availability(service_date: date, trade: str = "") -> list:
    """Show scheduled technicians and daily remaining capacity."""
    sql = """SELECT t.technician_id,t.technician_name,t.trade,t.shift_start,t.shift_end,
           c.service_date,c.scheduled,c.planned_booking_cap_hours,c.booked_job_hours,
           c.remaining_planned_hours,c.utilization,c.jobs_count,c.capacity_status
           FROM technicians t JOIN technician_capacity c USING(technician_id)
           WHERE c.service_date=%s"""
    params = [service_date]
    if trade:
        sql += " AND LOWER(t.trade)=LOWER(%s)"
        params.append(trade)
    sql += " ORDER BY t.trade,t.technician_id"
    with db() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return safe(cur.fetchall())


@mcp.tool
def get_technician_capacity(service_date: date, technician_id: str = "") -> list:
    """Get daily capacity for one or all technicians."""
    with db() as conn, conn.cursor() as cur:
        if technician_id:
            cur.execute(
                "SELECT * FROM technician_capacity WHERE service_date=%s AND technician_id=%s",
                (service_date, technician_id),
            )
        else:
            cur.execute(
                "SELECT * FROM technician_capacity WHERE service_date=%s ORDER BY technician_id",
                (service_date,),
            )
        return safe(cur.fetchall())


@mcp.tool
def recalculate_technician_capacity(service_date: date, technician_id: str) -> dict:
    """Recompute persisted daily capacity from active dispatch bookings."""
    with db() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cap = lock_capacity(cur, technician_id, service_date)
                result = recalc(cur, technician_id, service_date, cap)
    return safe(result)


@mcp.tool
def search_pricebook(
    query: str = "",
    category: str = "",
    subcategory: str = "",
    member_only: bool = False,
    limit: int = 30,
) -> list:
    """Search pricebook by item text, category or subcategory."""
    limit = max(1, min(limit, 100))
    pattern = f"%{query}%"
    sql = """SELECT item_code,category,subcategory,item_name,price_usd,description,
           member_price_usd,billing,updated_at FROM pricebook
           WHERE (%s='' OR item_name ILIKE %s OR item_code ILIKE %s OR COALESCE(description,'') ILIKE %s)
           AND (%s='' OR category ILIKE %s)
           AND (%s='' OR COALESCE(subcategory,'') ILIKE %s)
           AND (%s=FALSE OR member_price_usd IS NOT NULL)
           ORDER BY category,item_name LIMIT %s"""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            sql,
            (
                query,
                pattern,
                pattern,
                pattern,
                category,
                f"%{category}%",
                subcategory,
                f"%{subcategory}%",
                member_only,
                limit,
            ),
        )
        return safe(cur.fetchall())


@mcp.tool
def get_pricebook_item(item_code: str) -> dict:
    """Fetch one pricebook item by item_code."""
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM pricebook WHERE item_code=%s", (item_code,))
        row = cur.fetchone()
    return safe(row) if row else {"found": False, "item_code": item_code}


@mcp.tool
def list_memberships(query: str = "", limit: int = 50) -> list:
    """List membership plans and pricing."""
    limit = max(1, min(limit, 100))
    pattern = f"%{query}%"
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT item_code,membership_name,price_usd,billing FROM memberships
                       WHERE (%s='' OR membership_name ILIKE %s OR item_code ILIKE %s)
                       ORDER BY membership_name LIMIT %s""",
            (query, pattern, pattern, limit),
        )
        return safe(cur.fetchall())


@mcp.tool
def find_opening_slots(
    service_date: date,
    trade: str,
    duration_hours: float,
    travel_buffer_hours: float = 0.5,
    slot_interval_minutes: int = 30,
) -> list:
    """Find slots fitting shift, lunch, active jobs, travel buffer and planned daily capacity."""
    if duration_hours <= 0 or travel_buffer_hours < 0:
        raise ValueError("Invalid duration or travel buffer.")
    if not 5 <= slot_interval_minutes <= 120:
        raise ValueError("slot_interval_minutes must be 5..120.")
    duration, buffer = dec(duration_hours), dec(travel_buffer_hours)
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT t.technician_id,t.technician_name,t.trade,t.shift_start,t.shift_end,c.*
                       FROM technicians t JOIN technician_capacity c USING(technician_id)
                       WHERE c.service_date=%s AND c.scheduled=TRUE AND LOWER(t.trade)=LOWER(%s)
                       ORDER BY t.technician_id""",
            (service_date, trade),
        )
        techs = cur.fetchall()
        result = []
        for tech in techs:
            if not tech["shift_start"] or not tech["shift_end"]:
                continue
            _, planned = capacity_values(tech)
            jobs = active_jobs(cur, tech["technician_id"], service_date)
            booked = sum(
                (
                    dec(j["duration_hours"]) + dec(j["travel_buffer_hours"])
                    for j in jobs
                ),
                Decimal(0),
            )
            if booked + duration + buffer > planned:
                continue
            shift_start = datetime.combine(service_date, as_time(tech["shift_start"]))
            shift_end = datetime.combine(service_date, as_time(tech["shift_end"]))
            candidate = shift_start
            step = timedelta(minutes=slot_interval_minutes)
            while (
                candidate + timedelta(seconds=float((duration + buffer) * 3600))
                <= shift_end
            ):
                occupied_end = candidate + timedelta(
                    seconds=float((duration + buffer) * 3600)
                )
                conflict = False
                if dec(tech["lunch_hours"]) == 1:
                    lunch_start = datetime.combine(service_date, time(13, 0))
                    lunch_end = datetime.combine(service_date, time(14, 0))
                    conflict = candidate < lunch_end and lunch_start < occupied_end
                for job in jobs:
                    if not job["scheduled_start"] or not job["scheduled_end"]:
                        continue
                    old_start = datetime.combine(
                        service_date, as_time(job["scheduled_start"])
                    )
                    old_end = datetime.combine(
                        service_date, as_time(job["scheduled_end"])
                    )
                    old_end += timedelta(
                        seconds=float(dec(job["travel_buffer_hours"]) * 3600)
                    )
                    if candidate < old_end and old_start < occupied_end:
                        conflict = True
                        break
                if not conflict:
                    result.append(
                        {
                            "technician_id": tech["technician_id"],
                            "technician_name": tech["technician_name"],
                            "trade": tech["trade"],
                            "service_date": service_date.isoformat(),
                            "start_time": candidate.time().isoformat(),
                            "service_end_time": (
                                candidate + timedelta(seconds=float(duration * 3600))
                            )
                            .time()
                            .isoformat(),
                            "occupied_until": occupied_end.time().isoformat(),
                            "duration_hours": float(duration),
                            "travel_buffer_hours": float(buffer),
                            "capacity_hours_required": float(duration + buffer),
                            "remaining_capacity_before_booking": float(
                                planned - booked
                            ),
                        }
                    )
                candidate += step
    return result


@mcp.tool
def create_confirmed_booking(
    service_date: date,
    technician_id: str,
    customer_job_label: str,
    trade: str,
    job_type: str,
    scheduled_start: time,
    duration_hours: float,
    travel_buffer_hours: float = 0.5,
    priority: str = "normal",
    service_address_zone: str = "",
    dispatch_notes: str = "",
) -> dict:
    """Create a confirmed booking atomically and recalculate technician capacity."""
    return create_booking(
        service_date,
        technician_id,
        customer_job_label,
        trade,
        job_type,
        scheduled_start,
        duration_hours,
        travel_buffer_hours,
        priority,
        service_address_zone,
        dispatch_notes,
    )


@mcp.tool
def get_booking_by_id(job_id: str) -> dict:
    """Get dispatch booking by job ID."""
    row = get_booking(job_id)
    return row if row else {"found": False, "job_id": job_id}


@mcp.tool
def list_daily_bookings(service_date: date, technician_id: str = "") -> list:
    """List all dispatch bookings on a date, optionally for one technician."""
    with db() as conn, conn.cursor() as cur:
        if technician_id:
            cur.execute(
                "SELECT * FROM jobs_dispatch WHERE service_date=%s AND technician_id=%s ORDER BY scheduled_start",
                (service_date, technician_id),
            )
        else:
            cur.execute(
                "SELECT * FROM jobs_dispatch WHERE service_date=%s ORDER BY scheduled_start",
                (service_date,),
            )
        return safe(cur.fetchall())


@mcp.tool
def cancel_confirmed_booking(job_id: str) -> dict:
    """Cancel a booking without deleting it and recalculate capacity."""
    return cancel_booking(job_id)


if __name__ == "__main__":
    mcp.run(
        transport="http",
        host=os.getenv("MCP_HOST", "127.0.0.1"),
        port=int(os.getenv("MCP_PORT", "8001")),
    )

