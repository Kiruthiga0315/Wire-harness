from __future__ import annotations

import csv
import io
from dataclasses import asdict
from typing import Any

import cv2
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from app.services.active_image_service import active_image_service
from app.services.cloud_io import decode_uploaded_image
from app.services.wire_tracing_service import wire_tracing_service

router = APIRouter(prefix="/wire-tracing", tags=["Wire Length Tracing"])


class GoldenCalibrationPayload(BaseModel):
    pixels_per_mm: float | None = None
    known_distance_mm: float | None = None
    pixel_distance: float | None = None


class PresetRequest(BaseModel):
    preset: str = "reference_board.jpg"
    pixels_per_mm: float | None = None


class CompareActiveRequest(BaseModel):
    pixels_per_mm: float | None = None
    tolerance_mm: float = 15.0
    tolerance_pct: float = 10.0


class TracePairRequest(BaseModel):
    from_terminal: str
    to_terminal: str
    target: str = "golden"  # "golden" or "active"
    pixels_per_mm: float | None = None


@router.get("/golden", summary="Get Golden Reference Wire Length Database")
def get_golden_wire_database() -> dict[str, Any]:
    try:
        return wire_tracing_service.get_golden_database()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load golden wire database: {exc}") from exc


@router.post("/golden/build", summary="Build Golden Reference Wire Length Database from uploaded or active image")
async def build_golden_wire_database(
    file: UploadFile | None = File(default=None),
    use_active_image: bool = Form(default=False),
    pixels_per_mm: float | None = Form(default=None),
    known_distance_mm: float | None = Form(default=None),
    pixel_distance: float | None = Form(default=None),
    use_checkpoint_ground_truth: bool = Form(default=True),
) -> dict[str, Any]:
    resolved_ppm = pixels_per_mm
    if resolved_ppm is None and known_distance_mm and pixel_distance:
        if known_distance_mm <= 0 or pixel_distance <= 0:
            raise HTTPException(status_code=400, detail="known_distance_mm and pixel_distance must be positive")
        resolved_ppm = round(pixel_distance / known_distance_mm, 5)

    if file is not None:
        contents = await file.read()
        bgr_image = decode_uploaded_image(
            contents,
            filename=file.filename or "golden_reference.png",
            content_type=file.content_type,
        )
        image_name = file.filename or "golden_reference.png"
    elif use_active_image:
        active = active_image_service.get_active_image()
        if active is None or active.bgr_image is None:
            raise HTTPException(status_code=400, detail="No active image is loaded.")
        bgr_image = active.bgr_image
        image_name = active.filename
    else:
        raise HTTPException(status_code=400, detail="Provide an uploaded image or set use_active_image=true.")

    try:
        return wire_tracing_service.build_golden_database(
            bgr_image,
            image_name=image_name,
            override_pixels_per_mm=resolved_ppm,
            use_checkpoint_ground_truth=use_checkpoint_ground_truth,
            save_reference_image=True,
        )
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Failed to build golden wire database: {exc}") from exc


@router.post("/golden/use-preset", summary="Switch Golden Reference Wire Length DB to a built-in reference image")
def use_golden_preset(payload: PresetRequest) -> dict[str, Any]:
    allowed = {"reference_board.jpg", "golden_harness.png"}
    if payload.preset not in allowed:
        raise HTTPException(status_code=400, detail=f"Unsupported preset '{payload.preset}'. Allowed: {sorted(allowed)}")
    path = wire_tracing_service.data_dir / payload.preset
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"Preset image '{payload.preset}' not found")
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(status_code=422, detail=f"Unable to decode '{payload.preset}'")
    derived_ppm = payload.pixels_per_mm
    if derived_ppm is None and payload.preset == "reference_board.jpg":
        derived_ppm = wire_tracing_service._derive_reference_board_calibration(img)
    return wire_tracing_service.build_golden_database(
        img,
        image_name=payload.preset,
        override_pixels_per_mm=derived_ppm,
    )


@router.post("/golden/calibration", summary="Update Golden Reference calibration and recompute mm lengths")
def update_golden_wire_calibration(payload: GoldenCalibrationPayload) -> dict[str, Any]:
    ppm = payload.pixels_per_mm
    if ppm is None and payload.known_distance_mm and payload.pixel_distance:
        if payload.known_distance_mm <= 0 or payload.pixel_distance <= 0:
            raise HTTPException(status_code=400, detail="Calibration distances must be positive")
        ppm = round(payload.pixel_distance / payload.known_distance_mm, 5)
    if ppm is None or ppm <= 0:
        raise HTTPException(status_code=400, detail="Provide positive pixels_per_mm or known_distance_mm + pixel_distance")
    try:
        return wire_tracing_service.update_golden_calibration(ppm)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/analyze", summary="Trace actual terminal-to-terminal wire lengths on any uploaded or active image")
async def analyze_wire_image(
    file: UploadFile | None = File(default=None),
    use_active_image: bool = Form(default=False),
    pixels_per_mm: float | None = Form(default=None),
    known_distance_mm: float | None = Form(default=None),
    pixel_distance: float | None = Form(default=None),
) -> dict[str, Any]:
    resolved_ppm = pixels_per_mm
    if resolved_ppm is None and known_distance_mm and pixel_distance:
        if known_distance_mm <= 0 or pixel_distance <= 0:
            raise HTTPException(status_code=400, detail="Calibration distances must be positive")
        resolved_ppm = round(pixel_distance / known_distance_mm, 5)

    if file is not None:
        contents = await file.read()
        bgr_image = decode_uploaded_image(
            contents,
            filename=file.filename or "harness.png",
            content_type=file.content_type,
        )
        filename = file.filename or "harness.png"
    elif use_active_image:
        active = active_image_service.get_active_image()
        if active is None or active.bgr_image is None:
            raise HTTPException(status_code=400, detail="No active image is loaded.")
        bgr_image = active.bgr_image
        filename = active.filename
    else:
        raise HTTPException(status_code=400, detail="Upload an image or set use_active_image=true.")

    try:
        res = wire_tracing_service.analyze_image(
            bgr_image,
            override_pixels_per_mm=resolved_ppm,
        )
        return {
            "filename": filename,
            "image_width": res.image_width,
            "image_height": res.image_height,
            "image_sha256": res.image_sha256,
            "calibration": res.calibration,
            "registration": res.registration,
            "graph_metrics": res.graph_metrics,
            "terminals": [asdict(t) for t in res.terminals],
            "connections": [asdict(c) for c in res.connections],
            "annotated_image_data_url": res.annotated_image_data_url,
            "skeleton_image_data_url": res.skeleton_image_data_url,
            "mask_image_data_url": res.mask_image_data_url,
        }
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Wire tracing analysis failed: {exc}") from exc


@router.post("/compare", summary="Upload any wire harness image and compare actual traced lengths vs Golden Reference")
async def compare_uploaded_wire_image(
    file: UploadFile = File(...),
    pixels_per_mm: float | None = Form(default=None),
    known_distance_mm: float | None = Form(default=None),
    pixel_distance: float | None = Form(default=None),
    tolerance_mm: float = Form(default=15.0),
    tolerance_pct: float = Form(default=10.0),
) -> dict[str, Any]:
    resolved_ppm = pixels_per_mm
    if resolved_ppm is None and known_distance_mm and pixel_distance:
        if known_distance_mm <= 0 or pixel_distance <= 0:
            raise HTTPException(status_code=400, detail="Calibration distances must be positive")
        resolved_ppm = round(pixel_distance / known_distance_mm, 5)

    contents = await file.read()
    try:
        bgr_image = decode_uploaded_image(
            contents,
            filename=file.filename or "upload.png",
            content_type=file.content_type,
        )
        return wire_tracing_service.compare_with_golden(
            bgr_image,
            test_filename=file.filename or "upload.png",
            override_pixels_per_mm=resolved_ppm,
            tolerance_mm=tolerance_mm,
            tolerance_pct=tolerance_pct,
        )
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Comparison failed: {exc}") from exc


@router.post("/compare-active", summary="Compare current active test image against Golden Reference Wire Length DB")
def compare_active_wire_image(payload: CompareActiveRequest | None = None) -> dict[str, Any]:
    req = payload or CompareActiveRequest()
    active = active_image_service.get_active_image()
    if active is None or active.bgr_image is None:
        raise HTTPException(status_code=400, detail="No active image is loaded.")
    try:
        return wire_tracing_service.compare_with_golden(
            active.bgr_image,
            test_filename=active.filename,
            override_pixels_per_mm=req.pixels_per_mm,
            tolerance_mm=req.tolerance_mm,
            tolerance_pct=req.tolerance_pct,
        )
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Comparison failed: {exc}") from exc


@router.post("/trace-pair", summary="Trace actual skeleton route between any two specific terminal IDs")
def trace_specific_pair(payload: TracePairRequest) -> dict[str, Any]:
    if payload.target == "golden":
        db = wire_tracing_service.get_golden_database()
        img_path = wire_tracing_service.data_dir / str(db.get("stored_image_file", "wire_tracing_golden.png"))
        bgr_image = cv2.imread(str(img_path), cv2.IMREAD_COLOR)
        if bgr_image is None:
            raise HTTPException(status_code=404, detail="Golden wire tracing image not found")
        gt_terminals = db.get("terminals", [])
        ppm = payload.pixels_per_mm or db.get("calibration", {}).get("pixels_per_mm")
        res = wire_tracing_service.analyze_image(
            bgr_image,
            override_pixels_per_mm=float(ppm) if ppm else None,
            golden_terminals=gt_terminals if gt_terminals else None,
            preferred_connections=[(payload.from_terminal, payload.to_terminal)],
        )
    else:
        active = active_image_service.get_active_image()
        if active is None or active.bgr_image is None:
            raise HTTPException(status_code=400, detail="No active image is loaded.")
        res = wire_tracing_service.analyze_image(
            active.bgr_image,
            override_pixels_per_mm=payload.pixels_per_mm,
            preferred_connections=[(payload.from_terminal, payload.to_terminal)],
        )

    return {
        "from_terminal": payload.from_terminal,
        "to_terminal": payload.to_terminal,
        "calibration": res.calibration,
        "connections": [asdict(c) for c in res.connections],
        "annotated_image_data_url": res.annotated_image_data_url,
    }


@router.get("/golden/export.csv", summary="Export Golden Reference Wire Length Database as CSV")
def export_golden_wire_csv() -> PlainTextResponse:
    db = wire_tracing_service.get_golden_database()
    output = io.StringIO()
    fieldnames = [
        "connection_id",
        "from_terminal",
        "to_terminal",
        "actual_path_length_px",
        "straight_distance_px",
        "tortuosity",
        "bend_count",
        "actual_length_mm",
        "mm_available",
        "confirmed_manual_mm",
        "manual_disagreement_mm",
        "needs_engineer_review",
        "status",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for conn in db.get("connections", []):
        writer.writerow({k: conn.get(k, "") for k in fieldnames})
    return PlainTextResponse(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="golden_wire_lengths.csv"'},
    )
