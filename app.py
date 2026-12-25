

from __future__ import annotations

import math
import hmac
import html
import sqlite3
from contextlib import contextmanager
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any, Iterator, Sequence

import folium
import pandas as pd
import streamlit as st
from streamlit_folium import st_folium


# ---------------------------------------------------------------------------
# Application configuration
# ---------------------------------------------------------------------------
APP_DIR = Path(__file__).resolve().parent
DATABASE_PATH = APP_DIR / "parknagpur.db"
DEFAULT_CENTER = (21.1458, 79.0882)

st.set_page_config(
    page_title="UrbanSlot | Smart Parking",
    page_icon="🅿️",
    layout="wide",
    initial_sidebar_state="expanded",
)


# ---------------------------------------------------------------------------
# Database access
# ---------------------------------------------------------------------------
@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """Open a database connection and close it reliably after use."""
    connection = sqlite3.connect(DATABASE_PATH, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def fetch_all(query: str, parameters: Sequence[Any] = ()) -> list[sqlite3.Row]:
    """Return all rows for a read-only query."""
    with get_connection() as connection:
        return connection.execute(query, parameters).fetchall()


def fetch_one(query: str, parameters: Sequence[Any] = ()) -> sqlite3.Row | None:
    """Return the first row for a read-only query, if one exists."""
    with get_connection() as connection:
        return connection.execute(query, parameters).fetchone()


def run_query(query: str, parameters: Sequence[Any] = ()) -> int:
    """Execute a write query and return the inserted row ID, if applicable."""
    with get_connection() as connection:
        cursor = connection.execute(query, parameters)
        return int(cursor.lastrowid or 0)


def initialise_database() -> None:
    """Create the application tables and insert sample data on first launch."""
    with get_connection() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS spaces (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                host_type TEXT NOT NULL,
                address TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                capacity INTEGER NOT NULL CHECK (capacity > 0),
                vehicle_type TEXT NOT NULL,
                hours TEXT NOT NULL,
                approved INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                host_name TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                space_id INTEGER NOT NULL REFERENCES spaces(id),
                driver_name TEXT NOT NULL,
                vehicle_type TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT,
                status TEXT NOT NULL,
                points_awarded INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS points (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_name TEXT NOT NULL,
                role TEXT NOT NULL,
                points INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_sessions_space_status
                ON sessions(space_id, status);
            CREATE INDEX IF NOT EXISTS idx_sessions_driver_status
                ON sessions(driver_name, status);
            CREATE INDEX IF NOT EXISTS idx_points_person
                ON points(person_name);
            CREATE TABLE IF NOT EXISTS daily_reward_claims (
                person_key TEXT NOT NULL,
                role TEXT NOT NULL,
                reward_date TEXT NOT NULL,
                PRIMARY KEY (person_key, role, reward_date)
            );
            CREATE TABLE IF NOT EXISTS auto_lanes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lane_name TEXT NOT NULL,
                address TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                length_m REAL NOT NULL,
                width_m REAL NOT NULL,
                capacity INTEGER NOT NULL CHECK (capacity > 0),
                existing_autos INTEGER NOT NULL DEFAULT 0,
                traffic_level TEXT NOT NULL,
                suitability TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Pending',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS auto_lane_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lane_id INTEGER NOT NULL REFERENCES auto_lanes(id),
                driver_name TEXT NOT NULL,
                auto_number TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT,
                status TEXT NOT NULL DEFAULT 'ACTIVE'
            );
            CREATE INDEX IF NOT EXISTS idx_auto_lane_sessions_status
                ON auto_lane_sessions(lane_id, status);
            CREATE TABLE IF NOT EXISTS auto_lane_applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                applicant_name TEXT NOT NULL,
                contact TEXT NOT NULL,
                lane_name TEXT NOT NULL,
                address TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                length_m REAL NOT NULL,
                width_m REAL NOT NULL,
                proposed_capacity INTEGER NOT NULL,
                existing_autos INTEGER NOT NULL DEFAULT 0,
                traffic_level TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Observation in progress',
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS auto_lane_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                application_id INTEGER NOT NULL REFERENCES auto_lane_applications(id),
                observation_date TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                accuracy_m REAL,
                note TEXT NOT NULL DEFAULT '',
                UNIQUE(application_id, observation_date)
            );
            CREATE INDEX IF NOT EXISTS idx_auto_applications_status
                ON auto_lane_applications(status);
            """
        )

        existing_spaces = connection.execute(
            "SELECT COUNT(*) FROM spaces"
        ).fetchone()[0]
        if existing_spaces == 0:
            sample_spaces = [
                ("Sitabuldi Side Lane Demo", "NMC", "Sitabuldi, Nagpur", 21.1458, 79.0882, 8, "Car / Two-wheeler", "09:00–21:00", 1, 1, "NMC Demo"),
                ("Dharampeth Host Demo", "Private", "Dharampeth, Nagpur", 21.1394, 79.0650, 4, "Car", "10:00–20:00", 1, 1, "Demo Property Owner"),
                ("Sadar Side Lane Demo", "NMC", "Sadar, Nagpur", 21.1608, 79.0820, 6, "Car / Two-wheeler", "08:00–22:00", 1, 1, "NMC Demo"),
                ("Unverified Private Host Demo", "Private", "Near Sitabuldi, Nagpur", 21.1490, 79.0910, 2, "Two-wheeler", "11:00–18:00", 0, 1, "Pending Host"),
            ]
            connection.executemany(
                """INSERT INTO spaces
                (name, host_type, address, lat, lon, capacity, vehicle_type,
                 hours, approved, active, host_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                sample_spaces,
            )


def current_timestamp() -> str:
    """Return a consistent local timestamp for demo records."""
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Parking and rewards logic
# ---------------------------------------------------------------------------
def distance_in_kilometres(
    start_lat: float, start_lon: float, end_lat: float, end_lon: float
) -> float:
    """Calculate the great-circle distance between two coordinate pairs."""
    earth_radius_km = 6371.0
    lat1, lat2 = math.radians(start_lat), math.radians(end_lat)
    delta_lat = math.radians(end_lat - start_lat)
    delta_lon = math.radians(end_lon - start_lon)
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * earth_radius_km * math.asin(math.sqrt(haversine))


def active_session_count(space_id: int) -> int:
    row = fetch_one(
        "SELECT COUNT(*) AS total FROM sessions WHERE space_id = ? AND status = 'ACTIVE'",
        (space_id,),
    )
    return int(row["total"] if row else 0)


def available_capacity(space: sqlite3.Row) -> int:
    return max(0, int(space["capacity"]) - active_session_count(int(space["id"])))


def points_balance(person_name: str) -> int:
    row = fetch_one(
        "SELECT COALESCE(SUM(points), 0) AS balance FROM points WHERE person_name = ?",
        (person_name,),
    )
    return int(row["balance"] if row else 0)


def award_points(person_name: str, role: str, amount: int, reason: str) -> None:
    """Award demo points once per display name and role per calendar day."""
    clean_name = person_name.strip()
    if not clean_name:
        return
    today = datetime.now().date().isoformat()
    person_key = clean_name.casefold()
    with get_connection() as connection:
        claim = connection.execute(
            "INSERT OR IGNORE INTO daily_reward_claims (person_key, role, reward_date) VALUES (?, ?, ?)",
            (person_key, role, today),
        )
        if claim.rowcount == 1:
            connection.execute(
                """INSERT INTO points (person_name, role, points, reason, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (clean_name, role, amount, reason[:200], current_timestamp()),
            )


def create_parking_session(space_id: int, driver_name: str, vehicle_type: str) -> tuple[bool, str]:
    """Atomically check capacity and create one active demo session per driver name."""
    clean_name = driver_name.strip()
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        active = connection.execute(
            "SELECT 1 FROM sessions WHERE lower(trim(driver_name)) = lower(?) AND status = 'ACTIVE' LIMIT 1",
            (clean_name,),
        ).fetchone()
        if active:
            return False, "You already have an active session under this display name."

        space = connection.execute(
            "SELECT * FROM spaces WHERE id = ? AND approved = 1 AND active = 1",
            (space_id,),
        ).fetchone()
        if space is None:
            return False, "This parking listing is not currently approved and active."

        occupied = connection.execute(
            "SELECT COUNT(*) FROM sessions WHERE space_id = ? AND status = 'ACTIVE'",
            (space_id,),
        ).fetchone()[0]
        if int(occupied) >= int(space['capacity']):
            return False, "This parking location is now full. Please choose another."

        connection.execute(
            """INSERT INTO sessions (space_id, driver_name, vehicle_type, start_time, status)
               VALUES (?, ?, ?, ?, 'ACTIVE')""",
            (space_id, clean_name, vehicle_type, current_timestamp()),
        )
        return True, str(space['host_name']) if space['host_type'] == 'Private' else ""


def vehicle_is_supported(requested_vehicle: str, listed_vehicles: str) -> bool:
    return requested_vehicle in listed_vehicles


def end_session(session_id: int) -> None:
    run_query(
        "UPDATE sessions SET status = 'COMPLETED', end_time = ? WHERE id = ? AND status = 'ACTIVE'",
        (current_timestamp(), session_id),
    )



def auto_lane_occupied(lane_id: int) -> int:
    row = fetch_one(
        "SELECT COUNT(*) AS total FROM auto_lane_sessions WHERE lane_id = ? AND status = 'ACTIVE'",
        (lane_id,),
    )
    return int(row["total"] if row else 0)


def auto_lane_available(lane: sqlite3.Row) -> int:
    return max(
        0,
        int(lane["capacity"]) - int(lane["existing_autos"]) - auto_lane_occupied(int(lane["id"])),
    )


def consecutive_observation_streak(application_id: int) -> int:
    """Count consecutive observed calendar days ending today."""
    rows = fetch_all(
        "SELECT observation_date FROM auto_lane_observations WHERE application_id = ? ORDER BY observation_date DESC",
        (application_id,),
    )
    dates = {row["observation_date"] for row in rows}
    streak = 0
    day = date.today()
    while day.isoformat() in dates:
        streak += 1
        day -= timedelta(days=1)
    return streak


def render_public_auto_lane_application() -> None:
    st.markdown("### 🛺 Suggest a lane for an auto-parking zone")
    st.write(
        "Any resident, auto driver or local business can suggest a lane. "
        "The applicant records the lane details manually and completes a "
        "7-consecutive-day observation streak before NMC review. No GPS or AI is used."
    )
    with st.expander("How the 7-day process works", expanded=True):
        st.markdown("""1. Submit the lane details, address and approximate map coordinates manually.
2. Confirm one observation on each of **7 consecutive calendar days**.
3. If a day is missed, the streak restarts from the next recorded day.
4. After day 7, the application becomes ready for NMC review.
5. NMC physically verifies traffic, usable road dimensions, access and safety before deciding.""")

    with st.form("public_auto_lane_application", clear_on_submit=True):
        st.markdown("**Applicant details**")
        a1, a2 = st.columns(2)
        with a1:
            applicant = st.text_input("Your name")
        with a2:
            contact = st.text_input("Contact number / email")
        st.markdown("**Suggested lane details**")
        lane_name = st.text_input("Lane name / nearby landmark", placeholder="Side lane near Sitabuldi")
        address = st.text_input("Full location / address", placeholder="Area, landmark, Nagpur")
        st.caption("No device location is accessed. Enter approximate map coordinates manually if known; otherwise use the default Nagpur map position and provide a clear address/landmark.")
        c1, c2 = st.columns(2)
        with c1:
            lat = st.number_input("Approx. latitude (manual)", value=21.1458, min_value=-90.0, max_value=90.0, format="%.6f")
        with c2:
            lon = st.number_input("Approx. longitude (manual)", value=79.0882, min_value=-180.0, max_value=180.0, format="%.6f")
        d1, d2, d3 = st.columns(3)
        with d1:
            length = st.number_input("Approx. usable length (m)", min_value=1.0, max_value=2000.0, value=40.0)
        with d2:
            width = st.number_input("Approx. usable width (m)", min_value=1.0, max_value=100.0, value=6.0)
        with d3:
            capacity = st.number_input("Suggested auto capacity", min_value=1, max_value=200, value=12)
        d4, d5 = st.columns(2)
        with d4:
            existing = st.number_input("Autos currently using this lane", min_value=0, max_value=500, value=0)
        with d5:
            traffic = st.selectbox("Observed traffic level", ["Low", "Medium", "High", "Not sure"])
        notes = st.text_area("Other observations (obstructions, pedestrian access, peak-hour traffic)")
        submitted = st.form_submit_button("Create lane application", type="primary")

    if submitted:
        if not applicant.strip() or not contact.strip() or not lane_name.strip() or not address.strip():
            st.error("Please complete your name, contact, lane name and address.")
        else:
            app_id = run_query(
                """INSERT INTO auto_lane_applications
                (applicant_name, contact, lane_name, address, lat, lon, length_m, width_m,
                 proposed_capacity, existing_autos, traffic_level, notes, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Observation in progress', ?)""",
                (applicant.strip(), contact.strip(), lane_name.strip(), address.strip(),
                 float(lat), float(lon), float(length), float(width), int(capacity), int(existing),
                 traffic, notes.strip(), current_timestamp()),
            )
            run_query(
                "INSERT OR IGNORE INTO auto_lane_observations (application_id, observation_date, lat, lon, accuracy_m, note) VALUES (?, ?, ?, ?, NULL, ?)",
                (app_id, date.today().isoformat(), float(lat), float(lon), "Applicant's initial manual observation"),
            )
            st.success("Application created. Day 1 of the manual observation streak is recorded.")
            st.rerun()

    applications = fetch_all("SELECT * FROM auto_lane_applications ORDER BY id DESC")
    if applications:
        st.markdown("#### Track submitted applications")
        for application in applications:
            streak = consecutive_observation_streak(int(application["id"]))
            if streak >= 7 and application["status"] == "Observation in progress":
                run_query("UPDATE auto_lane_applications SET status = 'Ready for NMC review' WHERE id = ?", (int(application["id"]),))
                application = fetch_one("SELECT * FROM auto_lane_applications WHERE id = ?", (int(application["id"]),))
            with st.container(border=True):
                st.markdown(f"**{application['lane_name']}** · {application['address']}")
                st.caption(f"Application #{application['id']} · {application['status']} · Manually entered map point: {application['lat']:.5f}, {application['lon']:.5f}")
                st.progress(min(streak / 7, 1.0), text=f"{streak}/7 consecutive observation days")
                if streak < 7 and application["status"] == "Observation in progress":
                    st.caption("Confirm that you have checked this lane today. Only one confirmation per calendar day is accepted.")
                    if st.button("Confirm today's manual observation", key=f"observe_lane_{application['id']}"):
                        run_query(
                            "INSERT OR IGNORE INTO auto_lane_observations (application_id, observation_date, lat, lon, accuracy_m, note) VALUES (?, ?, ?, ?, NULL, ?)",
                            (int(application["id"]), date.today().isoformat(), float(application["lat"]), float(application["lon"]), "Applicant-confirmed manual observation"),
                        )
                        st.rerun()
                elif streak >= 7:
                    st.success("7-day streak complete. This application is ready for NMC review.")


def render_auto_lane_recommendations() -> None:
    st.markdown("### 🛺 Smart auto-parking recommendations")
    st.caption(
        "Find vacant spaces in authority-approved auto stands. Lane capacity and "
        "availability are demo records, not live sensor data."
    )
    auto_lanes = fetch_all(
        "SELECT * FROM auto_lanes WHERE status = 'Approved' ORDER BY id DESC"
    )
    if not auto_lanes:
        st.info("No approved auto-parking zones are available yet. Check back after an administrator verifies a lane.")
        return

    current_driver = st.session_state.get("auto_driver_name", "Auto Driver")
    current_driver = st.text_input(
        "Auto driver name (demo)", value=current_driver, key="auto_driver_name_input"
    ).strip()
    st.session_state["auto_driver_name"] = current_driver
    auto_number = st.text_input(
        "Auto registration number (demo)", placeholder="e.g. MH-31-AB-1234",
        key="auto_registration_number",
    ).strip().upper()

    active = fetch_all(
        """SELECT s.id, s.driver_name, s.auto_number, s.start_time, l.lane_name
           FROM auto_lane_sessions s JOIN auto_lanes l ON l.id = s.lane_id
           WHERE lower(trim(s.driver_name)) = lower(?) AND s.status = 'ACTIVE'
           ORDER BY s.id DESC""",
        (current_driver,),
    ) if current_driver else []

    if active:
        st.info(f"Your auto is currently checked in at **{active[0]['lane_name']}**.")
        if st.button("Release my parking space", key="release_auto_space", type="primary"):
            run_query(
                "UPDATE auto_lane_sessions SET status = 'COMPLETED', end_time = ? WHERE id = ? AND status = 'ACTIVE'",
                (current_timestamp(), int(active[0]["id"])),
            )
            st.success("Space released and made available to another driver.")
            st.rerun()

    available_lanes = []
    for lane in auto_lanes:
        free = auto_lane_available(lane)
        if free > 0:
            available_lanes.append((lane, free, distance_in_kilometres(
                DEFAULT_CENTER[0], DEFAULT_CENTER[1], lane["lat"], lane["lon"]
            )))
    available_lanes.sort(key=lambda item: (-item[1], item[2]))

    for lane, free, _distance in available_lanes:
        with st.container(border=True):
            col_a, col_b = st.columns([3, 1])
            with col_a:
                st.markdown(f"**🛺 {lane['lane_name']}**")
                st.caption(lane["address"])
                st.caption(
                    f"{lane['traffic_level']} traffic · {lane['length_m']:.0f} m × "
                    f"{lane['width_m']:.1f} m · Existing autos: {lane['existing_autos']}"
                )
            with col_b:
                st.metric("Spaces free", f"{free}/{lane['capacity']}")
            if not active and current_driver and auto_number:
                if st.button("Park here", key=f"auto_park_{lane['id']}"):
                    result_message = ""
                    parked = False
                    with get_connection() as connection:
                        connection.execute("BEGIN IMMEDIATE")
                        already = connection.execute(
                            "SELECT 1 FROM auto_lane_sessions WHERE lower(trim(driver_name)) = lower(?) AND status = 'ACTIVE'",
                            (current_driver,),
                        ).fetchone()
                        latest_lane = connection.execute(
                            "SELECT * FROM auto_lanes WHERE id = ? AND status = 'Approved'",
                            (int(lane["id"]),),
                        ).fetchone()
                        occupied = connection.execute(
                            "SELECT COUNT(*) FROM auto_lane_sessions WHERE lane_id = ? AND status = 'ACTIVE'",
                            (int(lane["id"]),),
                        ).fetchone()[0]
                        if already:
                            result_message = "This driver name already has an active auto-parking session."
                        elif latest_lane is None or int(latest_lane["existing_autos"]) + int(occupied) >= int(latest_lane["capacity"]):
                            result_message = "This lane has just become full. Please choose another."
                        else:
                            connection.execute(
                                """INSERT INTO auto_lane_sessions
                                   (lane_id, driver_name, auto_number, start_time, status)
                                   VALUES (?, ?, ?, ?, 'ACTIVE')""",
                                (int(lane["id"]), current_driver, auto_number, current_timestamp()),
                            )
                            parked = True
                    if parked:
                        st.success("Demo check-in successful. Your space is now marked occupied.")
                        st.rerun()
                    else:
                        st.error(result_message)
    if not available_lanes:
        st.warning("All approved auto-parking zones are currently full.")

    st.caption("Fair sharing: available spaces are visible to all drivers. Time limits or priority rules should only be enabled under an approved municipal policy.")


def render_auto_lane_admin() -> None:
    st.markdown("### 🛺 Smart Auto-Parking Zone Allocation")
    st.write(
        "Record a lane for assessment. A suitability suggestion is only a screening aid; "
        "the lane remains unavailable to drivers until the relevant authority approves it."
    )
    with st.form("auto_lane_assessment", clear_on_submit=True):
        lane_name = st.text_input("Lane / location name", placeholder="Example: Side lane near Sitabuldi")
        address = st.text_input("Address / landmark", value="Sitabuldi, Nagpur")
        c1, c2, c3 = st.columns(3)
        with c1:
            length_m = st.number_input("Usable length (metres)", min_value=1.0, max_value=1000.0, value=45.0)
        with c2:
            width_m = st.number_input("Usable width (metres)", min_value=1.0, max_value=100.0, value=6.0)
        with c3:
            existing_autos = st.number_input("Autos already using lane", min_value=0, max_value=500, value=0)
        c4, c5 = st.columns(2)
        with c4:
            traffic = st.selectbox("Traffic level", ["Low", "Medium", "High"])
        with c5:
            capacity = st.number_input("Proposed total capacity", min_value=1, max_value=100, value=12)
        lat, lon = st.columns(2)
        with lat:
            lane_lat = st.number_input("Latitude", value=21.1458, format="%.6f")
        with lon:
            lane_lon = st.number_input("Longitude", value=79.0882, format="%.6f")
        notes = st.text_area("Access, pedestrian safety, obstruction or other observations")
        submitted = st.form_submit_button("Assess and submit lane for verification", type="primary")

    if submitted:
        if not lane_name.strip() or not address.strip():
            st.error("Enter a lane name and address.")
        elif existing_autos > capacity:
            st.error("Existing auto count cannot exceed the proposed capacity.")
        else:
            # Deliberately conservative screening rule; authority review is mandatory.
            physically_plausible = length_m >= capacity * 3.0 and width_m >= 3.0
            if traffic == "High" or not physically_plausible:
                suggestion = "Potentially unsuitable / needs redesign"
            elif traffic == "Medium":
                suggestion = "Needs detailed traffic and safety review"
            else:
                suggestion = "Potentially suitable — authority review required"
            run_query(
                """INSERT INTO auto_lanes
                   (lane_name, address, lat, lon, length_m, width_m, capacity,
                    existing_autos, traffic_level, suitability, notes, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?)""",
                (lane_name.strip(), address.strip(), lane_lat, lane_lon, float(length_m),
                 float(width_m), int(capacity), int(existing_autos), traffic, suggestion,
                 notes.strip(), current_timestamp()),
            )
            st.success(f"Submitted for verification. Initial screening: {suggestion}. No public parking permission is created.")
            st.rerun()

    pending = fetch_all("SELECT * FROM auto_lanes WHERE status = 'Pending' ORDER BY id DESC")
    st.markdown("#### Lanes awaiting authority verification")
    if not pending:
        st.caption("No lanes are awaiting review.")
    for lane in pending:
        with st.container(border=True):
            st.markdown(f"**{lane['lane_name']}** · {lane['address']}")
            st.write(
                f"Dimensions: {lane['length_m']} m × {lane['width_m']} m · "
                f"Proposed capacity: {lane['capacity']} · Existing autos: {lane['existing_autos']}"
            )
            st.write(f"Traffic: {lane['traffic_level']} · Screening: **{lane['suitability']}**")
            if lane["notes"]:
                st.caption(lane["notes"])
            a, b = st.columns(2)
            with a:
                if st.button("Approve as auto-parking zone", key=f"approve_lane_{lane['id']}", type="primary"):
                    run_query("UPDATE auto_lanes SET status = 'Approved' WHERE id = ?", (int(lane["id"]),))
                    st.success("Lane approved and made visible to auto drivers.")
                    st.rerun()
            with b:
                if st.button("Reject / do not publish", key=f"reject_lane_{lane['id']}"):
                    run_query("UPDATE auto_lanes SET status = 'Rejected' WHERE id = ?", (int(lane["id"]),))
                    st.warning("Lane marked as rejected.")
                    st.rerun()

    st.markdown("#### 📨 Public lane applications — NMC review")
    review_apps = fetch_all("SELECT * FROM auto_lane_applications ORDER BY id DESC")
    if not review_apps:
        st.caption("No public lane applications yet.")
    for application in review_apps:
        streak = consecutive_observation_streak(int(application["id"]))
        with st.container(border=True):
            st.markdown(f"**{application['lane_name']}** · {application['address']}")
            st.caption(f"Applicant: {application['applicant_name']} · Contact: {application['contact']}")
            st.write(f"Manually entered map point: {application['lat']:.6f}, {application['lon']:.6f} · Dimensions: {application['length_m']} m × {application['width_m']} m")
            st.write(f"Suggested capacity: {application['proposed_capacity']} · Existing autos: {application['existing_autos']} · Traffic: {application['traffic_level']}")
            st.progress(min(streak / 7, 1.0), text=f"{streak}/7 consecutive manual observation days")
            if application["notes"]:
                st.caption(application["notes"])
            if streak >= 7 and application["status"] == "Observation in progress":
                run_query("UPDATE auto_lane_applications SET status = 'Ready for NMC review' WHERE id = ?", (int(application["id"]),))
                application = fetch_one("SELECT * FROM auto_lane_applications WHERE id = ?", (int(application["id"]),))
            if application["status"] == "Ready for NMC review":
                st.warning("Ready for authority assessment. Check the physical site and applicable road/traffic rules before approval.")
                r1, r2 = st.columns(2)
                with r1:
                    if st.button("Approve and register zone", key=f"approve_public_lane_{application['id']}", type="primary"):
                        suggestion = "NMC reviewed — approved"
                        run_query(
                            """INSERT INTO auto_lanes (lane_name, address, lat, lon, length_m, width_m, capacity, existing_autos, traffic_level, suitability, notes, status, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Approved', ?)""",
                            (application["lane_name"], application["address"], application["lat"], application["lon"], application["length_m"], application["width_m"], application["proposed_capacity"], application["existing_autos"], application["traffic_level"], suggestion, application["notes"], current_timestamp()),
                        )
                        run_query("UPDATE auto_lane_applications SET status = 'Approved', reviewed_at = ? WHERE id = ?", (current_timestamp(), int(application["id"])))
                        st.success("Approved zone registered and visible to auto drivers.")
                        st.rerun()
                with r2:
                    if st.button("Reject application", key=f"reject_public_lane_{application['id']}"):
                        run_query("UPDATE auto_lane_applications SET status = 'Rejected', reviewed_at = ? WHERE id = ?", (current_timestamp(), int(application["id"])))
                        st.rerun()
            else:
                st.caption(f"Application status: {application['status']}")

    all_lanes = fetch_all("SELECT * FROM auto_lanes ORDER BY id DESC")
    if all_lanes:
        st.markdown("#### Auto-parking zone occupancy")
        rows = []
        for lane in all_lanes:
            occupied = int(lane["existing_autos"]) + auto_lane_occupied(int(lane["id"]))
            rows.append({
                "Lane": lane["lane_name"], "Traffic": lane["traffic_level"],
                "Capacity": lane["capacity"], "Existing autos": lane["existing_autos"],
                "Checked-in autos": auto_lane_occupied(int(lane["id"])),
                "Available": max(0, int(lane["capacity"]) - occupied),
                "Status": lane["status"], "Screening": lane["suitability"],
            })
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)


# ---------------------------------------------------------------------------
# User interface helpers
# ---------------------------------------------------------------------------
def show_table(records: list[sqlite3.Row], *, hide_index: bool = True) -> None:
    """Display database rows as a Streamlit table."""
    if records:
        st.dataframe(
            pd.DataFrame([dict(record) for record in records]),
            use_container_width=True,
            hide_index=hide_index,
        )


def build_parking_map(
    user_latitude: float,
    user_longitude: float,
    spaces: list[sqlite3.Row],
) -> folium.Map:
    """Build an OpenStreetMap view with the user's point and listed spaces."""
    parking_map = folium.Map(
        location=[user_latitude, user_longitude],
        zoom_start=14,
        control_scale=True,
    )
    folium.Marker(
        [user_latitude, user_longitude],
        tooltip="Your entered location",
        icon=folium.Icon(color="blue", icon="user"),
    ).add_to(parking_map)

    for space in spaces:
        free_spaces = available_capacity(space)
        marker_colour = "green" if free_spaces else "red"
        folium.Marker(
            [space["lat"], space["lon"]],
            tooltip=f"{html.escape(str(space['name']))} · {free_spaces} free",
            popup=(
                f"{html.escape(str(space['address']))}<br>"
                f"Available: {free_spaces}/{space['capacity']}<br>"
                f"Type: {html.escape(str(space['host_type']))}"
            ),
            icon=folium.Icon(color=marker_colour, icon="parking", prefix="fa"),
        ).add_to(parking_map)

    # Show only authority-approved auto-parking zones to public map users.
    approved_auto_lanes = fetch_all(
        "SELECT * FROM auto_lanes WHERE status = 'Approved' ORDER BY id"
    )
    for lane in approved_auto_lanes:
        free = auto_lane_available(lane)
        folium.Marker(
            [lane["lat"], lane["lon"]],
            tooltip=f"Auto zone: {html.escape(str(lane['lane_name']))} · {free} free",
            popup=(
                f"<b>{html.escape(str(lane['lane_name']))}</b><br>"
                f"{html.escape(str(lane['address']))}<br>"
                f"Auto spaces available: {free}/{lane['capacity']}"
            ),
            icon=folium.Icon(color="purple" if free else "red", icon="taxi", prefix="fa"),
        ).add_to(parking_map)
    return parking_map


def render_driver_page() -> None:
    st.header("Find and use parking")
    left_column, right_column = st.columns(2)

    with left_column:
        driver_name = st.text_input(
            "Driver display name (demo only)",
            value="Demo Driver",
            help="This prototype does not yet have individual driver accounts. "
                 "Do not enter real personal information."
        ).strip()
        if len(driver_name) > 60:
            st.error("Please use a display name under 60 characters.")
            driver_name = ""
        vehicle_type = st.selectbox("Vehicle type", ["Car", "Two-wheeler"])
    with right_column:
        st.metric("Your reward points", points_balance(driver_name) if driver_name else 0)
        st.info(
            "No GPS is used. Enter approximate coordinates manually for map display and distance sorting only."
        )

    with st.expander("Enter an approximate map location manually", expanded=True):
        latitude_column, longitude_column = st.columns(2)
        with latitude_column:
            user_latitude = st.number_input(
                "Latitude", value=DEFAULT_CENTER[0], min_value=-90.0, max_value=90.0, format="%.6f"
            )
        with longitude_column:
            user_longitude = st.number_input(
                "Longitude", value=DEFAULT_CENTER[1], min_value=-180.0, max_value=180.0, format="%.6f"
            )

    approved_spaces = fetch_all(
        "SELECT * FROM spaces WHERE approved = 1 AND active = 1 ORDER BY id"
    )
    matching_spaces: list[tuple[sqlite3.Row, int, float]] = []
    for space in approved_spaces:
        free_spaces = available_capacity(space)
        if free_spaces and vehicle_is_supported(vehicle_type, space["vehicle_type"]):
            distance = distance_in_kilometres(
                user_latitude, user_longitude, space["lat"], space["lon"]
            )
            matching_spaces.append((space, free_spaces, distance))

    st.subheader("Nearby approved parking")
    if approved_spaces:
        parking_map = build_parking_map(
            user_latitude, user_longitude, approved_spaces
        )
        st_folium(
            parking_map,
            height=390,
            use_container_width=True,
            returned_objects=[],
        )

    if not matching_spaces:
        st.info("No available approved spaces match this vehicle type right now.")
    elif not driver_name:
        st.warning("Enter your name before starting a demo parking session.")
    else:
        sorted_spaces = sorted(matching_spaces, key=lambda item: item[2])
        options = {
            f"{space['name']} — {free} free — {distance:.2f} km — {space['host_type']}": space
            for space, free, distance in sorted_spaces
        }
        selected_label = st.selectbox("Select a parking space", list(options))
        selected_space = options[selected_label]
        st.caption(
            f"Address: {selected_space['address']} · Hours: {selected_space['hours']} · "
            f"Host: {selected_space['host_name']}"
        )

        existing_sessions = fetch_all(
            "SELECT * FROM sessions WHERE driver_name = ? AND status = 'ACTIVE' ORDER BY id DESC",
            (driver_name,),
        )
        if existing_sessions:
            st.warning("You already have an active parking session under this name.")
            if st.button("End parking session", type="primary"):
                end_session(int(existing_sessions[0]["id"]))
                st.success("Session ended. The demo availability count has been updated.")
                st.rerun()
        elif st.button("Confirm parking (demo verification)", type="primary"):
            if available_capacity(selected_space) <= 0:
                st.error("This listing has just become full. Please choose another.")
            else:
                created, host_name = create_parking_session(
                    int(selected_space["id"]), driver_name, vehicle_type
                )
                if not created:
                    st.error(host_name)
                else:
                    award_points(
                        driver_name, "Driver", 10,
                        f"Demo parking use: {selected_space['name']}"
                    )
                    if host_name:
                        award_points(
                            host_name, "Host", 5,
                            f"Demo parking use: {selected_space['name']}"
                        )
                    st.success(
                        "Demo parking session started. Points are limited to one "
                        "reward per display name and role per day."
                    )
                    st.rerun()

    st.subheader("Your recent parking activity")
    if driver_name:
        history = fetch_all(
            """SELECT sessions.id, spaces.name AS parking_space,
                      sessions.vehicle_type, sessions.start_time,
                      sessions.end_time, sessions.status
               FROM sessions JOIN spaces ON spaces.id = sessions.space_id
               WHERE sessions.driver_name = ?
               ORDER BY sessions.id DESC LIMIT 10""",
            (driver_name,),
        )
        show_table(history)
        reward_history = fetch_all(
            """SELECT points, reason, created_at FROM points
               WHERE person_name = ? ORDER BY id DESC LIMIT 10""",
            (driver_name,),
        )
        if reward_history:
            st.caption("Recent reward activity")
            show_table(reward_history)


def render_host_page() -> None:
    st.header("Register an unused parking space")
    host_name = st.text_input(
        "Host display name (demo only)",
        value="Demo Property Owner",
        help="This prototype does not yet verify host identity. Do not enter "
             "real personal information."
    ).strip()

    with st.form("host_registration"):
        listing_name = st.text_input(
            "Parking listing name", placeholder="For example: Shop building rear parking"
        )
        address = st.text_input("Address", value="Dharampeth, Nagpur")
        first_column, second_column = st.columns(2)
        with first_column:
            latitude = st.number_input("Latitude", value=21.1394, format="%.6f")
            capacity = st.number_input(
                "Number of spaces", min_value=1, max_value=200, value=2
            )
        with second_column:
            longitude = st.number_input("Longitude", value=79.0650, format="%.6f")
            vehicle_type = st.selectbox(
                "Vehicle types", ["Car", "Two-wheeler", "Car / Two-wheeler"]
            )
        operating_hours = st.text_input("Available hours", value="09:00–18:00")
        submitted = st.form_submit_button(
            "Submit parking space for approval", type="primary"
        )

    if submitted:
        if not host_name or not listing_name.strip() or not address.strip():
            st.error("Please complete the host name, listing name and address.")
        elif len(host_name) > 60 or len(listing_name.strip()) > 80 or len(address.strip()) > 160:
            st.error("Please keep names under 60 characters, listing names under 80, and addresses under 160.")
        elif not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            st.error("Enter valid latitude and longitude values.")
        else:
            run_query(
                """INSERT INTO spaces
                   (name, host_type, address, lat, lon, capacity, vehicle_type,
                    hours, approved, active, host_name)
                   VALUES (?, 'Private', ?, ?, ?, ?, ?, ?, 0, 1, ?)""",
                (
                    listing_name.strip(),
                    address.strip(),
                    latitude,
                    longitude,
                    int(capacity),
                    vehicle_type,
                    operating_hours.strip(),
                    host_name,
                ),
            )
            st.success("Submitted. The listing will appear after admin approval.")

    st.metric("Host reward points", points_balance(host_name) if host_name else 0)
    st.subheader("Your submitted spaces")
    if host_name:
        host_listings = fetch_all(
            "SELECT name, address, capacity, vehicle_type, hours, approved, active "
            "FROM spaces WHERE host_name = ? ORDER BY id DESC",
            (host_name,),
        )
        if host_listings:
            display_rows = [
                {
                    **dict(listing),
                    "approval_status": "Approved" if listing["approved"] else "Pending",
                    "listing_status": "Active" if listing["active"] else "Inactive",
                }
                for listing in host_listings
            ]
            st.dataframe(pd.DataFrame(display_rows), use_container_width=True, hide_index=True)
        else:
            st.caption("No spaces are registered under this host name yet.")

    st.caption(
        "Prototype only: ownership documents and property permissions are not verified."
    )


def render_admin_page() -> None:
    st.header("NMC administration dashboard")
    st.warning(
        "Prototype admin screen. Password protection is enabled, but this is not "
        "a complete staff identity system. Use individual staff accounts and audit "
        "logging before a real municipal deployment."
    )

    render_auto_lane_admin()
    st.divider()

    pending_listings = fetch_all(
        "SELECT * FROM spaces WHERE approved = 0 AND active = 1 ORDER BY id"
    )
    st.subheader("Pending parking approvals")
    if not pending_listings:
        st.success("There are no pending listings.")
    else:
        for listing in pending_listings:
            with st.container(border=True):
                st.write(f"{listing['name']} · {listing['host_name']}")
                st.write(
                    f"{listing['address']} · Capacity: {listing['capacity']} · "
                    f"Vehicles: {listing['vehicle_type']}"
                )
                approve_column, reject_column = st.columns(2)
                with approve_column:
                    if st.button("Approve listing", key=f"approve_{listing['id']}"):
                        run_query(
                            "UPDATE spaces SET approved = 1 WHERE id = ?",
                            (listing["id"],),
                        )
                        st.success("Listing approved.")
                        st.rerun()
                with reject_column:
                    if st.button("Deactivate listing", key=f"deactivate_{listing['id']}"):
                        run_query(
                            "UPDATE spaces SET active = 0 WHERE id = ?",
                            (listing["id"],),
                        )
                        st.warning("Listing deactivated.")
                        st.rerun()

    all_listings = fetch_all("SELECT * FROM spaces ORDER BY id")
    active_sessions = fetch_all(
        """SELECT sessions.id, sessions.driver_name, sessions.vehicle_type,
                  sessions.start_time, spaces.name AS parking_space
           FROM sessions JOIN spaces ON spaces.id = sessions.space_id
           WHERE sessions.status = 'ACTIVE' ORDER BY sessions.id DESC"""
    )
    completed_count_row = fetch_one(
        "SELECT COUNT(*) AS total FROM sessions WHERE status = 'COMPLETED'"
    )

    approved_active = [
        listing for listing in all_listings
        if listing["approved"] and listing["active"]
    ]
    total_capacity = sum(int(listing["capacity"]) for listing in approved_active)
    occupied_spaces = sum(active_session_count(int(listing["id"])) for listing in approved_active)

    metric_columns = st.columns(4)
    metric_columns[0].metric("Approved listings", len(approved_active))
    metric_columns[1].metric("Total capacity", total_capacity)
    metric_columns[2].metric("Currently occupied", occupied_spaces)
    metric_columns[3].metric(
        "Completed sessions", int(completed_count_row["total"] if completed_count_row else 0)
    )

    st.subheader("Parking inventory")
    if all_listings:
        inventory = []
        for listing in all_listings:
            occupied = active_session_count(int(listing["id"]))
            inventory.append(
                {
                    "ID": listing["id"],
                    "Name": listing["name"],
                    "Host type": listing["host_type"],
                    "Address": listing["address"],
                    "Capacity": listing["capacity"],
                    "Occupied": occupied,
                    "Available": max(0, int(listing["capacity"]) - occupied),
                    "Approval": "Approved" if listing["approved"] else "Pending",
                    "Active": "Yes" if listing["active"] else "No",
                }
            )
        st.dataframe(pd.DataFrame(inventory), use_container_width=True, hide_index=True)

    st.subheader("Active parking sessions")
    show_table(active_sessions)

    st.subheader("Reward leaderboard")
    leaderboard = fetch_all(
        """SELECT person_name, role, SUM(points) AS total_points
           FROM points GROUP BY person_name, role
           ORDER BY total_points DESC, person_name"""
    )
    show_table(leaderboard)



# ---------------------------------------------------------------------------
# Admin access protection
# ---------------------------------------------------------------------------
def admin_password_is_valid(password: str) -> bool:
    """Compare against a password stored only in Streamlit Secrets."""
    configured_password = str(st.secrets.get("admin_password", ""))
    return bool(configured_password) and hmac.compare_digest(
        password.encode("utf-8"), configured_password.encode("utf-8")
    )

def render_admin_login() -> bool:
    """Require a configured secret before showing the NMC administration page."""
    if st.session_state.get("admin_authenticated", False):
        return True

    attempts = int(st.session_state.get("admin_login_attempts", 0))
    if attempts >= 5:
        st.error("Too many attempts in this browser session. Refreshing the app will reset this demo limit; use this only for a local demonstration.")
        return False

    st.subheader("NMC administrator sign-in")
    st.info(
        "Admin access is protected by a password configured in Streamlit Secrets. "
        "Do not share this password."
    )
    with st.form("admin_sign_in"):
        password = st.text_input("Admin password", type="password")
        submitted = st.form_submit_button("Sign in", type="primary")

    if submitted:
        if admin_password_is_valid(password):
            st.session_state["admin_authenticated"] = True
            st.session_state["admin_login_attempts"] = 0
            st.rerun()
        else:
            st.session_state["admin_login_attempts"] = attempts + 1
            st.error("Admin sign-in failed. Check the password and try again.")

    return False


# ---------------------------------------------------------------------------
# Main page
# ---------------------------------------------------------------------------
def main() -> None:
    initialise_database()

    st.markdown(
        """
        <style>
        :root {
          --canvas: #F6F7F8;
          --surface: #FFFFFF;
          --line: #E2E6EA;
          --ink: #0F172A;
          --muted: #64748B;
          --civic: #0F5257;
          --civic-hover: #0B3F43;
          --civic-soft: #EBF3F3;
          --nagpur: #C2610C;
          --approved: #15803D;
        }
        .stApp {background: var(--canvas); color: var(--ink);}
        [data-testid="stHeader"] {background: rgba(246,247,248,.88);}
        [data-testid="stSidebar"] {
          background: #FFFFFF;
          border-right: 1px solid var(--line);
        }
        [data-testid="stSidebar"] * {color: var(--ink);}
        [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p {
          color: var(--muted);
        }
        .block-container {padding-top: 1.6rem; padding-bottom: 3rem; max-width: 1440px;}
        .hero {
          padding: 1.55rem 1.8rem; border-radius: 18px; color: white;
          background: linear-gradient(115deg,#0F5257 0%,#176B70 58%,#2B7A70 100%);
          box-shadow: 0 8px 24px rgba(15,82,87,.12); margin-bottom: 1.1rem;
          border: 1px solid rgba(255,255,255,.15);
        }
        .hero h1 {font-size:2.15rem; margin:0; color:white; letter-spacing:-.045em; font-weight:800;}
        .hero p {font-size:.96rem; margin:.4rem 0 0; color:#E5F3F1;}
        h1,h2,h3,h4 {color:var(--ink); letter-spacing:-.025em;}
        h2 {font-size:1.55rem;}
        h3 {font-size:1.18rem;}
        p, label, .stCaption {color:var(--ink);}
        [data-testid="stMetric"] {
          background:var(--surface); padding:15px 16px; border:1px solid var(--line);
          border-radius:13px; box-shadow:0 2px 8px rgba(15,23,42,.035);
        }
        [data-testid="stMetricLabel"] {color:var(--muted);}
        [data-testid="stMetricValue"] {color:var(--ink); font-weight:750;}
        [data-testid="stVerticalBlockBorderWrapper"] {
          border-color:var(--line) !important; border-radius:13px !important;
          background:rgba(255,255,255,.82);
        }
        div.stButton > button, div.stFormSubmitButton > button {
          border-radius:9px; font-weight:650; min-height:2.55rem;
          border:1px solid #D5DEE2; transition:all .16s ease;
        }
        div.stButton > button[kind="primary"], div.stFormSubmitButton > button[kind="primary"] {
          background:var(--civic); color:#FFFFFF; border-color:var(--civic);
        }
        div.stButton > button[kind="primary"]:hover, div.stFormSubmitButton > button[kind="primary"]:hover {
          background:var(--civic-hover); border-color:var(--civic-hover); color:#FFFFFF;
          transform:translateY(-1px);
        }
        div.stButton > button:hover {border-color:var(--civic); color:var(--civic);}
        [data-testid="stTextInput"] input, [data-testid="stNumberInput"] input,
        [data-testid="stTextArea"] textarea, [data-testid="stSelectbox"] div[data-baseweb="select"] {
          border-radius:9px;
        }
        [data-testid="stExpander"] {border-radius:12px; border:1px solid var(--line); background:white;}
        [data-testid="stProgressBar"] > div > div {background:var(--civic);}
        [data-testid="stAlert"] {border-radius:11px;}
        [data-testid="stDataFrame"] {border:1px solid var(--line); border-radius:11px; overflow:hidden;}
        [data-testid="stRadio"] label {font-weight:600;}
        [data-testid="stSidebar"] [data-testid="stRadio"] > div {gap:.3rem;}
        [data-testid="stSidebar"] [data-testid="stRadio"] label {
          padding:.45rem .55rem; border-radius:8px;
        }
        [data-testid="stSidebar"] [data-testid="stRadio"] label:hover {background:var(--civic-soft);}
        .st-key-urbanslot_apply_button {
          position:fixed !important; right:22px !important; bottom:22px !important;
          z-index:999999 !important; width:auto !important;
          max-width:calc(100vw - 32px) !important;
        }
        .st-key-urbanslot_apply_button button {
          border-radius:999px !important; min-height:47px !important;
          padding:0 18px !important; font-weight:750 !important; color:white !important;
          background:var(--civic) !important; border:1px solid rgba(255,255,255,.45) !important;
          box-shadow:0 7px 22px rgba(15,23,42,.18) !important; white-space:nowrap !important;
        }
        .st-key-urbanslot_apply_button button:hover {
          background:var(--civic-hover) !important; transform:translateY(-2px);
        }
        @media (max-width:640px) {
          .block-container {padding-left:1rem; padding-right:1rem;}
          .hero {padding:1.2rem; border-radius:14px;}
          .hero h1 {font-size:1.8rem;}
          .st-key-urbanslot_apply_button {right:12px !important; bottom:12px !important;}
          .st-key-urbanslot_apply_button button {min-height:43px !important; padding:0 14px !important;}
        }
        </style>
        <div class="hero">
          <h1>🅿️ UrbanSlot</h1>
          <p>Smart Parking, Shared Spaces, Better Cities.</p>
          <p>Discover available parking, share unused spaces and organise auto-parking zones.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.caption("NAGPUR CITY PROTOTYPE  ·  COMMUNITY PARKING  ·  AUTHORITY-REVIEWED ZONES")

    # A dedicated application page is opened through the small fixed corner link.
    # Query parameters keep this compatible with a simple single-file Streamlit app.
    current_page = st.query_params.get("page", "home")
    if current_page == "apply":
        st.markdown("<div id='application-page'></div>", unsafe_allow_html=True)
        if st.button("← Back to UrbanSlot", key="back_from_application"):
            st.query_params.clear()
            st.rerun()
        st.markdown("## Public Auto-Parking Lane Application")
        st.caption("Submit a lane for a 7-day manual observation process and NMC review. No AI or GPS is used.")
        render_public_auto_lane_application()
        st.divider()
        st.caption("After completing seven consecutive daily confirmations, the application becomes ready for NMC review. NMC makes the final decision after physical verification.")
        return

    # Functional floating shortcut. A native Streamlit button is used instead
    # of an HTML anchor so navigation works reliably on Streamlit Community Cloud.
    st.markdown(
        """<style>
        .st-key-urbanslot_apply_button {
          position: fixed !important;
          right: 22px !important;
          bottom: 22px !important;
          z-index: 999999 !important;
          width: auto !important;
          max-width: calc(100vw - 32px) !important;
        }
        .st-key-urbanslot_apply_button button {
          border-radius: 999px !important;
          min-height: 48px !important;
          padding: 0 19px !important;
          font-weight: 750 !important;
          color: white !important;
          background: linear-gradient(120deg,#176b87,#21a179) !important;
          border: 1px solid rgba(255,255,255,.45) !important;
          box-shadow: 0 7px 22px rgba(16,35,63,.28) !important;
          white-space: nowrap !important;
        }
        .st-key-urbanslot_apply_button button:hover {
          filter: brightness(1.08);
          transform: translateY(-2px);
        }
        @media (max-width: 640px) {
          .st-key-urbanslot_apply_button {
            right: 12px !important;
            bottom: 12px !important;
          }
          .st-key-urbanslot_apply_button button {
            min-height: 44px !important;
            padding: 0 14px !important;
          }
        }
        </style>""",
        unsafe_allow_html=True,
    )
    if st.button("＋ Apply for Auto Parking", key="urbanslot_apply_button", type="primary"):
        st.query_params["page"] = "apply"
        st.rerun()

    with st.sidebar:
        st.header("🚦 UrbanSlot menu")
        selected_role = st.radio(
            "I am a", ["Driver", "Parking Host", "NMC Admin"],
            label_visibility="collapsed",
        )
        st.divider()
        st.caption("Prototype · Nagpur, Maharashtra")

    if selected_role == "Driver":
        render_driver_page()
        st.divider()
        render_auto_lane_recommendations()
    elif selected_role == "Parking Host":
        render_host_page()
    else:
        if render_admin_login():
            with st.sidebar:
                if st.button("Admin sign out"):
                    st.session_state["admin_authenticated"] = False
                    st.rerun()
            render_admin_page()

    st.divider()
    st.caption(
        "Prototype limitation: lane locations and daily observations are entered or confirmed manually and are not independently verified. The app does not confirm that a vehicle physically occupies a bay, grant legal parking "
        "permission, or provide challan/property-tax discounts. These require "
        "device integration, physical verification and formal municipal approval."
    )


if __name__ == "__main__":
    main()
