import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///" + str(BASE_DIR / "kalibr.db"))
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data")).resolve()

SECRET = os.environ.get("SECRET", "dev-secret-change-me")
SESSION_DAYS = 7

WORKER_TOKEN = os.environ.get("WORKER_TOKEN", "dev-worker-token")
WORKER_TIMEOUT_MIN = int(os.environ.get("WORKER_TIMEOUT_MIN", "30"))

MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "2048"))
