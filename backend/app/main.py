from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

# Ensure the backend directory is in sys.path so 'import app...' works
# whether started from backend/, the repository root, or cloud hosts like Render.
_backend_root = Path(__file__).resolve().parent.parent
if str(_backend_root) not in sys.path:
    sys.path.insert(0, str(_backend_root))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_router
from app.core.database import check_database_connection, initialize_database
from app.core.operating_mode import operating_mode_boundary
from app.core.logging_config import configure_logging
from app.core.settings import get_settings

settings = get_settings()
settings.ensure_directories()
configure_logging(settings.project_root / "logs", settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("Application startup | environment=%s", settings.environment)
    database_ok, database_status = check_database_connection()
    if database_ok:
        initialize_database()
        logger.info("Database connection ready | %s", database_status)
    else:
        logger.error("Database unavailable | %s", database_status)
    yield
    logger.info("Application shutdown")


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="Production-oriented API foundation for automotive wire harness inspection.",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

app.middleware("http")(operating_mode_boundary)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(api_router)


@app.get("/", tags=["System"])
def root() -> dict[str, str]:
    return {
        "service": settings.app_name,
        "status": "online",
        "documentation": "/docs",
    }
