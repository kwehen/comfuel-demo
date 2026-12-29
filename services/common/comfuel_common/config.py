"""Environment helpers and the fixed plant/line/OEM vocabulary.

Keeping these values in one place keeps metric tag cardinality bounded.
"""
import os
from datetime import datetime

SERVICE = os.getenv("DD_SERVICE", "comfuel")
ENV = os.getenv("DD_ENV", "demo")
VERSION = os.getenv("DD_VERSION", "0.0.0")

ALL_PLANTS = ("toledo", "fort-wayne", "kalamazoo")
ALL_LINES = ("line-1", "line-2")
OEMS = ("ford", "gm", "stellantis")  # demo customers (was oem-a, oem-b, oem-c before Dec 29)
PART_NUMBERS = {
    "ford": ("PN-A-1100", "PN-A-1250"),
    "gm": ("PN-B-2040", "PN-B-2075"),
    "stellantis": ("PN-C-3300", "PN-C-3310"),
}
SHIFTS = ("shift-1", "shift-2", "shift-3")
PLANT_CODES = {"toledo": "TOL", "fort-wayne": "FTW", "kalamazoo": "KAL"}


def env_str(name: str, default: str) -> str:
    return os.getenv(name, default)


def env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def env_float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def env_list(name: str, default) -> list:
    raw = os.getenv(name)
    if not raw:
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


PLANTS = env_list("PLANTS", ALL_PLANTS)
LINES = env_list("LINES", ALL_LINES)


def shift_for(moment: datetime) -> str:
    """Shift 1 runs 06:00-14:00, shift 2 14:00-22:00, shift 3 overnight."""
    hour = moment.hour
    if 6 <= hour < 14:
        return "shift-1"
    if 14 <= hour < 22:
        return "shift-2"
    return "shift-3"


def bounded(value, allowed, fallback: str = "other") -> str:
    """Return value if it is in the allowed set, otherwise a fixed fallback."""
    return value if value in allowed else fallback


def db_conninfo() -> dict:
    """psycopg connection kwargs built from environment variables."""
    return {
        "host": env_str("POSTGRES_HOST", "postgres"),
        "port": env_int("POSTGRES_PORT", 5432),
        "dbname": env_str("POSTGRES_DB", "comfuel"),
        "user": env_str("POSTGRES_USER", "comfuel"),
        "password": env_str("POSTGRES_PASSWORD", ""),
        "application_name": SERVICE,
        "connect_timeout": 5,
    }
