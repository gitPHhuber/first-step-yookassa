import os
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent
PROFILES = APP_DIR / "clinics.json"


def db_path() -> Path:
    location = os.environ.get("CLINIC_DB_PATH") or os.environ.get("DATABASE_PATH", "data/first-step.sqlite3")
    return APP_DIR / location
