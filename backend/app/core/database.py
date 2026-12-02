from __future__ import annotations

import logging
from collections.abc import Generator

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.settings import get_settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


settings = get_settings()
connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}

engine = create_engine(
    settings.database_url,
    connect_args=connect_args,
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def check_database_connection() -> tuple[bool, str]:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True, "connected"
    except Exception as exc:  # pragma: no cover - depends on external database state
        return False, f"unavailable: {exc.__class__.__name__}"


def initialize_database() -> None:
    from app.models import Checkpoint, ProductModel  # noqa: F401

    Base.metadata.create_all(bind=engine)

    if settings.operating_mode == "DEMO":
        with SessionLocal() as session:
            seed_demo_data(session)

    if settings.database_url.startswith("sqlite"):
        with engine.begin() as connection:
            connection.execute(text("PRAGMA optimize"))


def seed_demo_data(session: Session) -> None:
    from app.models import Checkpoint, ProductModel

    model_id = "DEMO-HARNESS-001"
    demo_model = session.query(ProductModel).filter_by(model_id=model_id).one_or_none()
    if demo_model is not None:
        return
    session.add(ProductModel(
        model_id=model_id, model_name="Client Wire Harness Sample",
        description="Deterministic inspection demonstration fixture.",
        revision="V1.0", active=True,
    ))

    checkpoint_specs = [
        ("CP-001", "Upper End Terminal Presence", "Terminal", "Presence", "Present", None, 108, 42, 80, 70),
        ("CP-002", "Upper Connector Presence", "Connector", "Presence", "Present", None, 149, 139, 100, 100),
        ("CP-003", "Main Junction Position", "Junction", "Position", "X 457 / Y 267", 20.0, 457, 267, 130, 120),
        ("CP-004", "Branch Connector Orientation", "Orientation", "Orientation", "90 degrees", 5.0, 357, 349, 100, 100),
        ("CP-005", "Right Connector Presence", "Connector", "Presence", "Present", None, 524, 392, 90, 80),
        ("CP-006", "Upper Clip Presence", "Clip", "Presence", "Present", None, 334, 482, 90, 80),
        ("CP-007", "Main Sleeve Presence", "Sleeve", "Presence", "Present", None, 466, 690, 120, 150),
        ("CP-008", "Tape T1 Colour", "Tape", "Colour", "Blue", None, 365, 440, 100, 100),
        ("CP-009", "Lower Connector Presence", "Connector", "Presence", "Present", None, 120, 966, 100, 110),
        ("CP-010", "Overall Harness Routing", "Routing", "Routing", "Within reference route", 25.0, 356, 1115, 260, 180),
        ("CP-011", "Branch B2 Length", "Dimension", "Length", "750 mm", 10.0, 393, 1331, 220, 180),
        ("CP-012", "Lower End Terminal Presence", "Terminal", "Presence", "Present", None, 126, 1452, 90, 100),
    ]

    # Seed once. An existing recipe may contain intentional edits or deletions.
    for cid, name, cat, itype, exp, tol, x, y, rw, rh in checkpoint_specs:
        session.add(Checkpoint(
            checkpoint_id=cid, model_id=model_id, checkpoint_name=name,
            category=cat, inspection_type=itype, expected_value=exp, tolerance=tol,
            reference_x=x, reference_y=y, roi_width=rw, roi_height=rh, enabled=True,
        ))
    session.commit()
