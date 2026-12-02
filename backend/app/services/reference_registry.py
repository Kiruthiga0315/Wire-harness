"""Append-only engineering reference revisions. Registration does not authorize release."""

import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import DateTime, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ReferenceRevision(Base):
    __tablename__ = "reference_revisions"

    product: Mapped[str] = mapped_column(String(80), primary_key=True)
    part_number: Mapped[str] = mapped_column(String(80), primary_key=True)
    drawing_revision: Mapped[str] = mapped_column(String(80), primary_key=True)
    reference_revision: Mapped[str] = mapped_column(String(80), primary_key=True)
    snapshot_hash: Mapped[str] = mapped_column(String(64))
    image_hash: Mapped[str] = mapped_column(String(64))
    image_bytes: Mapped[bytes] = mapped_column(LargeBinary)
    configuration_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(80))
    approval_state: Mapped[str] = mapped_column(String(30))


def prepare_revision(identity, specification, active):
    image_hash = hashlib.sha256(active.data).hexdigest()
    configuration = {
        **identity, **specification,
        "coordinate_frame": "decoded_source_pixels",
        "image_width": active.width,
        "image_height": active.height,
        "acquisition_source": active.source,
        "source_filename": active.filename,
        "image_sha256": image_hash,
    }
    content = json.dumps(configuration, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {
        **identity,
        "image_sha256": image_hash,
        "image_width": active.width,
        "image_height": active.height,
        "checkpoint_count": len(specification["checkpoints"]),
        "preview_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "approval_state": "PENDING_APPROVAL",
        "production_release_eligible": False,
    }, content


def build_revision(identity, active, preview, content, actor):
    return ReferenceRevision(
        **identity,
        snapshot_hash=preview["preview_sha256"],
        image_hash=preview["image_sha256"],
        image_bytes=active.data,
        configuration_json=content,
        created_at=datetime.now(UTC),
        created_by=actor,
        approval_state="PENDING_APPROVAL",
    )


def verified_configuration(row: ReferenceRevision) -> dict:
    if (
        hashlib.sha256(row.configuration_json.encode()).hexdigest() != row.snapshot_hash
        or hashlib.sha256(row.image_bytes).hexdigest() != row.image_hash
    ):
        raise ValueError("Reference revision integrity check failed")
    return json.loads(row.configuration_json)


def inspection_configuration(row: ReferenceRevision) -> dict:
    snapshot = verified_configuration(row)
    if "legacy_configuration" in snapshot:
        config = dict(snapshot["legacy_configuration"])
    else:
        config = dict(snapshot)
        config["checkpoints"] = [
            {
                **cp["specification"],
                "checkpoint_id": cp["checkpoint_id"],
                "reference_x": cp["reference_x"],
                "reference_y": cp["reference_y"],
            }
            for cp in snapshot["checkpoints"]
        ]
    # Reviewed draft metadata is descriptive. Verified station calibration and
    # controlled factory specifications have independent authorization paths.
    config["registry_snapshot_sha256"] = row.snapshot_hash
    config["registry_approval_state"] = row.approval_state
    config["registry_reference"] = [row.product, row.part_number, row.drawing_revision, row.reference_revision]
    return config
