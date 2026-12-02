from __future__ import annotations

import base64
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from uuid import UUID
from typing import Literal
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile, status

from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.routes.reference_revisions import authorize_editor
from app.core.database import get_db
from app.core.settings import get_settings
from app.models.rule_verdict import RuleVerdictRecord
from app.schemas.board_registration import CaptureRegistration
from app.services.active_image_service import active_image_service
from app.services.cloud_io import MAX_UPLOAD_BYTES, decode_uploaded_image
from app.services.golden_reference_service import golden_reference_service
from app.services.reference_registry import ReferenceRevision, inspection_configuration
from app.services.rules.engine import rule_engine
from app.services.rules.loader import rule_pack_loader
from app.services.rules.schemas import (
    HarnessVerdict,
    OperatorInput,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/rules", tags=["rules"])


def _results_dir() -> Path:
    res_dir = get_settings().project_root / "data" / "inspection_results"
    res_dir.mkdir(parents=True, exist_ok=True)
    return res_dir


def _persist_verdict(verdict: HarnessVerdict, operator_input: OperatorInput | None, db: Session) -> None:
    """Commit the complete audit snapshot and search index in one DB transaction."""
    snapshot = verdict.model_dump()
    snapshot["persistence_status"] = "saved"
    try:
        record = RuleVerdictRecord(
            verdict_id=verdict.verdict_id,
            verdict=verdict.verdict,
            variant=verdict.variant,
            part_no=verdict.part_no,
            rule_pack_version=verdict.rule_pack_version,
            calibration_provenance=verdict.calibration_provenance,
            image_hash=verdict.image_hash,
            total_rules=verdict.summary.get("TOTAL", len(verdict.rule_results)),
            passed_count=verdict.summary.get("PASS", 0),
            failed_count=verdict.summary.get("FAIL", 0),
            review_count=verdict.summary.get("REVIEW", 0),
            not_evaluated_count=verdict.summary.get("NOT_EVALUATED", 0),
            reaction_plan=verdict.reaction_plan,
            results_json=snapshot,
            summary_json=verdict.summary,
            reasons_json=verdict.reasons,
            operator_input_json=operator_input.model_dump() if operator_input else {},
        )
        db.add(record)
        db.commit()
        verdict.persistence_status = "saved"
    except IntegrityError:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.exception("Failed to persist rule inspection")
        verdict.persistence_status = "failed"
        raise HTTPException(503, detail={"message": "Inspection audit could not be saved", "inspection": verdict.model_dump()}) from exc


class RuleEvaluationRequest(BaseModel):
    variant: str = "YH200502"
    part_no: str = "YH200502"
    use_active_image: bool = True
    config_name: Literal["active", "confirmed"] = "active"
    drawing_revision: str | None = None
    image_base64: str | None = Field(None, max_length=4*((MAX_UPLOAD_BYTES+2)//3))
    operator_input: OperatorInput | None = None


def _evaluate(db, image, variant, part_no, operator, name, revision, override=None, mode="inspection"):
    try:
        cfg = golden_reference_service.get_inspection_configuration(name)
        if revision and revision != (cfg.get("factory_specification") or {}).get("drawing_revision"):
            raise ValueError("Drawing revision does not match selected configuration")
        verdict = rule_engine.evaluate_image(image, operator, variant, part_no, cfg, override, mode)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise HTTPException(422, detail=f"Invalid inspection configuration: {exc}") from exc
    verdict.operating_mode = get_settings().operating_mode
    _persist_verdict(verdict, verdict.operator_input, db)
    return verdict


def _existing_job(db: Session, job_id: str, fingerprint: str) -> HarnessVerdict | None:
    row = db.query(RuleVerdictRecord).filter_by(verdict_id=job_id).first()
    if row is None:
        return None
    if not isinstance(row.results_json, dict) or row.results_json.get("request_fingerprint") != fingerprint:
        raise HTTPException(409, "Inspection job already belongs to different evidence")
    return HarnessVerdict.model_validate(row.results_json)


def _evaluate_registered(db, identity, job_id, image, content, operator, mode, capture=None, actor=None):
    capture_digest = hashlib.sha256(content).hexdigest()
    evidence = [identity, capture_digest, operator.model_dump(mode="json") if operator else None, mode]
    if capture is not None:
        evidence.extend((capture.model_dump(mode="json"), actor))
    fingerprint = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    if existing := _existing_job(db, job_id, fingerprint):
        return existing
    row = db.get(ReferenceRevision, identity)
    if row is None:
        raise HTTPException(404, "Reference revision unavailable")
    try:
        config = inspection_configuration(row)
        spec = config.get("factory_specification") or {}
        variant = spec.get("variant", row.part_number)
        verdict = rule_engine.evaluate_image(
            image, operator, variant, row.part_number, config,
            execution_mode=mode, reference_bytes=row.image_bytes, capture_sha256=capture_digest,
            capture_registration=capture, capture_actor=actor,
        )
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise HTTPException(422, detail=f"Invalid inspection configuration: {exc}") from exc
    verdict.verdict_id = job_id
    verdict.request_fingerprint = fingerprint
    verdict.operating_mode = get_settings().operating_mode
    try:
        _persist_verdict(verdict, verdict.operator_input, db)
    except IntegrityError as exc:
        if existing := _existing_job(db, job_id, fingerprint):
            return existing
        raise HTTPException(503, "Inspection audit could not be saved") from exc
    return verdict


@router.post("/evaluate", response_model=HarnessVerdict)
def evaluate_rules(
    request: RuleEvaluationRequest,
    db: Session = Depends(get_db),
) -> HarnessVerdict:
    """Deterministic evaluation of harness quality rules against vision evidence and operator inputs."""
    # 1. Acquire Image
    mode = "uploaded_preview"
    if request.image_base64 is not None:
        try:
            raw_bytes = base64.b64decode(request.image_base64, validate=True)
            suffix = "jpg" if raw_bytes.startswith(b"\xff\xd8") else "bmp" if raw_bytes.startswith(b"BM") else "png"
            bgr_image = decode_uploaded_image(
                raw_bytes,
                filename=f"upload.{suffix}",
                content_type=None,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unable to decode base64 image: {exc}",
            ) from exc
    elif request.use_active_image:
        try:
            active_rec = active_image_service.get_active_image()
            mode = "demo" if active_rec.source == "demo" else "shared_preview"
            bgr_image = active_rec.bgr_image
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unable to load active inspection image: {exc}",
            ) from exc
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Must either provide image_base64 or set use_active_image=True",
        )

    return _evaluate(db, bgr_image, request.variant, request.part_no, request.operator_input,
                     request.config_name, request.drawing_revision, mode=mode)


@router.post("/evaluate/upload", response_model=HarnessVerdict)
def evaluate_uploaded_image(
    file: UploadFile | None = File(None),
    variant: str = Form("YH200502"),
    part_no: str = Form("YH200502"),
    operator_inputs_json: str | None = Form(None),
    config_name: Literal["active", "confirmed"] = Form("active"),
    drawing_revision: str | None = Form(None),
    override_pixels_per_mm: float | None = Form(None, gt=0, allow_inf_nan=False),
    registry_product: str | None = Form(None),
    registry_part: str | None = Form(None),
    registry_drawing: str | None = Form(None),
    registry_revision: str | None = Form(None),
    job_id: UUID | None = Form(None),
    demo_sample: bool = Form(False),
    capture_registration_json: str | None = Form(None, max_length=32_768),
    authorization: str | None = Header(None),
    db: Session = Depends(get_db),
) -> HarnessVerdict:
    """Evaluate an uploaded image file with optional JSON-encoded operator inputs."""
    identity = (registry_product, registry_part, registry_drawing, registry_revision)
    registered = all(identity) and job_id is not None
    if (any(identity) or job_id is not None) and not registered:
        raise HTTPException(422, "Provide the full reference identity and inspection job ID")
    if demo_sample and (file is not None or not registered or get_settings().operating_mode != "DEMO"):
        raise HTTPException(422, "Select a registered recipe and use the demo sample in DEMO mode")
    if not demo_sample and file is None:
        raise HTTPException(422, "An inspection image is required")
    try:
        if demo_sample:
            sample = active_image_service.load_demo_image()
            content, bgr_image = sample.data, sample.bgr_image
        else:
            content = file.file.read(MAX_UPLOAD_BYTES + 1)
            bgr_image = decode_uploaded_image(
                content,
                filename=file.filename or "upload.png",
                content_type=file.content_type or "image/jpeg",
            )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid image file upload: {exc}",
        ) from exc

    op_input = None
    if operator_inputs_json:
        try:
            data = json.loads(operator_inputs_json)
            op_input = OperatorInput.model_validate(data)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Malformed operator_inputs_json: {exc}",
            ) from exc

    capture = None
    actor = None
    if capture_registration_json is not None:
        if not registered or demo_sample:
            raise HTTPException(422, "Capture registration metadata requires an uploaded image and selected reference")
        try:
            capture = CaptureRegistration.model_validate_json(capture_registration_json)
        except ValueError as exc:
            raise HTTPException(422, "Invalid capture registration metadata") from exc
        if capture.landmarks:
            actor = authorize_editor(authorization)
    if registered:
        if override_pixels_per_mm is not None:
            raise HTTPException(422, "Registry inspections use the reference calibration record")
        return _evaluate_registered(db, identity, str(job_id), bgr_image, content, op_input,
                                    "demo" if demo_sample else "uploaded_preview", capture, actor)
    return _evaluate(db, bgr_image, variant, part_no, op_input, config_name, drawing_revision, override_pixels_per_mm, mode="uploaded_preview")


@router.get("/pack")
def get_rule_packs(
    pack_id: str | None = Query(None, description="Specific rule pack ID, or all if omitted"),
) -> dict[str, Any]:
    """Retrieve versioned rule pack configurations."""
    if pack_id:
        try:
            return rule_pack_loader.get_pack(pack_id)
        except FileNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Rule pack '{pack_id}' not found",
            )
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return rule_pack_loader.load_all_packs()


@router.get("/verdicts/{verdict_id}", response_model=dict[str, Any])
def get_verdict_by_id(
    verdict_id: UUID,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Retrieve historical rule inspection verdict by ID."""
    verdict_id = str(verdict_id)
    # Check DB first
    record = db.query(RuleVerdictRecord).filter_by(verdict_id=verdict_id).first()
    if record:
        if isinstance(record.results_json, dict) and "rule_results" in record.results_json:
            return {**record.results_json, "production_release_eligible": False}
        return {
            "verdict_id": record.verdict_id,
            "timestamp": record.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "verdict": record.verdict,
            "variant": record.variant,
            "part_no": record.part_no,
            "rule_pack_version": record.rule_pack_version,
            "calibration_provenance": record.calibration_provenance,
            "image_hash": record.image_hash,
            "summary": record.summary_json,
            "reaction_plan": record.reaction_plan,
            "reasons": record.reasons_json,
            "rule_results": record.results_json,
            "production_release_eligible": False,
            "operator_input": record.operator_input_json,
        }

    # Check filesystem snapshot
    json_path = _results_dir() / f"{verdict_id}.json"
    if json_path.is_file():
        try:
            return {**json.loads(json_path.read_text(encoding="utf-8")),
                    "production_release_eligible": False, "persistence_status": "legacy_snapshot"}
        except Exception as exc:
            logger.warning("Error reading verdict JSON file %s: %s", json_path, exc)

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Verdict '{verdict_id}' not found",
    )


@router.get("/verdicts", response_model=list[dict[str, Any]])
def list_verdicts(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    """List recent inspection verdicts with summary metrics."""
    records = (
        db.query(RuleVerdictRecord)
        .order_by(RuleVerdictRecord.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [
        {
            "verdict_id": r.verdict_id,
            "timestamp": r.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "verdict": r.verdict,
            "production_release_eligible": False,
            "operating_mode": (r.results_json or {}).get("operating_mode") if isinstance(r.results_json, dict) else None,
            "variant": r.variant,
            "part_no": r.part_no,
            "rule_pack_version": r.rule_pack_version,
            "calibration_provenance": r.calibration_provenance,
            "total_rules": r.total_rules,
            "passed_count": r.passed_count,
            "failed_count": r.failed_count,
            "review_count": r.review_count,
            "not_evaluated_count": r.not_evaluated_count,
            "reaction_plan": r.reaction_plan,
        }
        for r in records
    ]
