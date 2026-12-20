"""ParkNagpur: a Streamlit prototype for community parking discovery.

This prototype uses SQLite for local development. It is not a production
access-control system: add verified authentication before exposing admin or
personal information to the public.
"""

from __future__ import annotations

import math
import hmac
import html
import sqlite3
from contextlib import contextmanager
from datetime import datetime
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
GEOFENCE_RADIUS_METRES = 150

st.set_page_config(
    page_title="ParkNagpur",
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
            "This demo uses coordinates entered below. It does not access live or background phone GPS."
        )

    with st.expander("Set your current location", expanded=True):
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
            distance_metres = distance_in_kilometres(
                user_latitude,
                user_longitude,
                selected_space["lat"],
                selected_space["lon"],
            ) * 1000

            if distance_metres > GEOFENCE_RADIUS_METRES:
                st.error(
                    f"The entered point is {distance_metres:.0f} m away. "
                    f"For this demo, it must be within {GEOFENCE_RADIUS_METRES} m."
                )
            elif available_capacity(selected_space) <= 0:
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

    st.title("🅿️ ParkNagpur")
    st.subheader("Park smart. Park free. Earn rewards. Reduce congestion.")
    st.caption(
        "A community parking prototype using OpenStreetMap, Streamlit and SQLite."
    )

    with st.sidebar:
        st.header("Choose your role")
        selected_role = st.radio(
            "I am a", ["Driver", "Parking Host", "NMC Admin"],
            label_visibility="collapsed",
        )
        st.divider()
        st.caption("Prototype · Nagpur, Maharashtra")

    if selected_role == "Driver":
        render_driver_page()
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
        "Prototype limitation: the app does not read background phone GPS, "
        "confirm that a vehicle physically occupies a bay, grant legal parking "
        "permission, or provide challan/property-tax discounts. These require "
        "device integration, physical verification and formal municipal approval."
    )


if __name__ == "__main__":
    main()
