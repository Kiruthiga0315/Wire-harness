import hashlib
import os
from hmac import compare_digest
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.settings import get_settings
from app.schemas.board_registration import BoardRegistrationConfig, WireProbe
from app.services.active_image_service import active_image_service
from app.services.reference_registry import ReferenceRevision, build_revision, prepare_revision, verified_configuration

router = APIRouter(prefix="/reference-revisions", tags=["Reference registry"])
Identifier = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.-]+$")]
SHA256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class ReferenceCheckpoint(BaseModel):
    checkpoint_id: Identifier
    reference_x: int = Field(ge=0)
    reference_y: int = Field(ge=0)
    specification: dict[str, Any]


class ReferenceDraft(BaseModel):
    product: Identifier
    part_number: Identifier
    drawing_revision: Identifier
    reference_revision: Identifier
    image_sha256: SHA256
    tolerance_source: str = Field(min_length=1, max_length=512)
    calibration_record: dict[str, Any] | None = None
    board_registration: BoardRegistrationConfig | None = None
    checkpoints: list[ReferenceCheckpoint] = Field(min_length=1, max_length=1000)


class ReferenceCreate(ReferenceDraft):
    preview_sha256: SHA256


def authorize_editor(authorization: Annotated[str | None, Header()] = None) -> str:
    token = os.getenv("REFERENCE_EDITOR_TOKEN")
    actor = os.getenv("REFERENCE_EDITOR_ID")
    if get_settings().operating_mode != "ENGINEERING" or not token or not actor:
        raise HTTPException(503, "Engineering reference editor is unavailable")
    if not authorization or not compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(403, "Reference editor authorization required")
    return actor


def _prepare(draft: ReferenceDraft):
    try:
        image = active_image_service.get_active_image()
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    digest = hashlib.sha256(image.data).hexdigest()
    if image.source != "upload" or not compare_digest(digest, draft.image_sha256):
        raise HTTPException(409, "Selected engineering upload has changed")
    ids = {cp.checkpoint_id for cp in draft.checkpoints}
    if len(ids) != len(draft.checkpoints) or any(
        cp.reference_x >= image.width or cp.reference_y >= image.height for cp in draft.checkpoints
    ):
        raise HTTPException(422, "Checkpoint IDs must be unique and coordinates must be inside the decoded image")
    identity_fields = {"product", "part_number", "drawing_revision", "reference_revision"}
    identity = draft.model_dump(include=identity_fields)
    specification = draft.model_dump(exclude=identity_fields | {"image_sha256", "preview_sha256"})
    try:
        if draft.board_registration is not None:
            draft.board_registration.check_reference_frame(digest, image.width, image.height)
        for checkpoint in draft.checkpoints:
            if "wire_probe" in checkpoint.specification:
                WireProbe.model_validate(checkpoint.specification["wire_probe"]).check_frame(image.width, image.height)
        preview, content = prepare_revision(identity, specification, image)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, f"Invalid reference specification: {exc}") from exc
    return identity, image, preview, content


@router.post("/preview")
def preview_revision(draft: ReferenceDraft, _: str = Depends(authorize_editor)):
    return _prepare(draft)[2]


@router.post("", status_code=201)
def create_revision(
    draft: ReferenceCreate, actor: str = Depends(authorize_editor), db: Session = Depends(get_db),
):
    identity, image, preview, content = _prepare(draft)
    if not compare_digest(draft.preview_sha256, preview["preview_sha256"]):
        raise HTTPException(409, "Reference differs from the validated preview")
    try:
        db.add(build_revision(identity, image, preview, content, actor))
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Reference revision already exists") from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(503, "Reference and its audit record could not be saved") from exc
    return preview


@router.get("")
def list_revisions(db: Session = Depends(get_db)):
    columns = (
        ReferenceRevision.product, ReferenceRevision.part_number,
        ReferenceRevision.drawing_revision, ReferenceRevision.reference_revision,
        ReferenceRevision.approval_state,
    )
    return [dict(row._mapping) for row in db.execute(select(*columns).order_by(*columns[:4]))]


def _read_verified(db, identity):
    row = db.get(ReferenceRevision, identity)
    if row is None:
        raise HTTPException(404, "Reference revision unavailable")
    try:
        return row, verified_configuration(row)
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.get("/{product}/{part_number}/{drawing_revision}/{reference_revision}/image")
def read_revision_image(
    product: Identifier, part_number: Identifier, drawing_revision: Identifier,
    reference_revision: Identifier, db: Session = Depends(get_db),
):
    row, _ = _read_verified(db, (product, part_number, drawing_revision, reference_revision))
    raw = row.image_bytes
    media_type = "image/jpeg" if raw.startswith(b"\xff\xd8") else "image/bmp" if raw.startswith(b"BM") else "image/png"
    return Response(raw, media_type=media_type, headers={"X-Content-Type-Options": "nosniff", "ETag": f'"{row.image_hash}"'})


@router.get("/{product}/{part_number}/{drawing_revision}/{reference_revision}")
def read_revision(
    product: Identifier, part_number: Identifier, drawing_revision: Identifier,
    reference_revision: Identifier, db: Session = Depends(get_db),
):
    row, configuration = _read_verified(db, (product, part_number, drawing_revision, reference_revision))
    return {
        "configuration": configuration,
        "snapshot_sha256": row.snapshot_hash,
        "approval_state": row.approval_state,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "production_release_eligible": False,
    }
