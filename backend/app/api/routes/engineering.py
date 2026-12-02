from __future__ import annotations

import base64
import hashlib
from collections import OrderedDict
from threading import Lock

from app.core.settings import get_settings

import cv2
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import Checkpoint
from app.schemas.wire_color import WireColorIdentificationResponse
from app.schemas.feature_extraction import (
    FeatureExtractionRequest,
    FeatureExtractionResponse,
)
from app.schemas.color_inspection import (
    ColorInspectionRequest,
    ColorInspectionResponse,
    ColourVector,
    ROIInformation,
)
from app.schemas.segmentation import (
    SegmentationImages,
    SegmentationMetrics,
    SegmentationResponse,
)
from app.services.active_image_service import (
    active_image_service,
)
from app.services.color_inspection_service import ColorInspectionService
from app.services.harness_graph_service import HarnessGraphService
from app.services.harness_segmentation_service import HarnessSegmentationService, ImageArray

router = APIRouter(prefix="/engineering", tags=["Engineering"])
segmentation_service = HarnessSegmentationService()
color_inspection_service = ColorInspectionService()
harness_graph_service = HarnessGraphService()
from app.services.wire_color_service import WireColorIdentificationService
from app.services.feature_extraction_service import FeatureExtractionService

wire_color_service = WireColorIdentificationService(segmentation_service=segmentation_service)
feature_extraction_service = FeatureExtractionService(
    segmentation_service=segmentation_service,
    graph_service=harness_graph_service,
)
PROCESSING_VERSION = "engineering-cv-5"
_feature_cache: OrderedDict[tuple[str, str], FeatureExtractionResponse] = OrderedDict()
_feature_cache_lock = Lock()
_FEATURE_CACHE_LIMIT = 4


def _get_feature_cache_key(image: ImageArray, req: FeatureExtractionRequest) -> str:
    digest = hashlib.sha256()
    digest.update(f"{PROCESSING_VERSION}:{image.shape}:{image.dtype}:".encode())
    digest.update(memoryview(image) if image.flags.c_contiguous else image.tobytes())
    digest.update(req.model_dump_json().encode())
    digest.update(segmentation_service.model_identity.encode())
    return digest.hexdigest()


def _analyse_record(active, config: FeatureExtractionRequest, expected_hash: str | None):
    image_hash = hashlib.sha256(active.data).hexdigest()
    if expected_hash is not None and image_hash != expected_hash:
        raise HTTPException(409, "Active image changed before processing")
    mode = get_settings().operating_mode
    key = (_get_feature_cache_key(active.bgr_image, config), image_hash)
    # The engine instance and its loaded model are fixed for this process. Include
    # provenance outside the cached CV result so equal pixels cannot reuse metadata.
    with _feature_cache_lock:
        if key not in _feature_cache:
            try:
                _feature_cache[key] = feature_extraction_service.extract_features(
                    active.bgr_image, config=config,
                )
            except (ValueError, RuntimeError, cv2.error) as exc:
                raise HTTPException(422, f"Feature extraction failed: {exc}") from exc
            if len(_feature_cache) > _FEATURE_CACHE_LIMIT:
                _feature_cache.popitem(last=False)
        _feature_cache.move_to_end(key)
        result = _feature_cache[key]
    analysis_id = hashlib.sha256(
        repr((key, active.filename, active.source, mode, result.model_status)).encode()
    ).hexdigest()
    return result.model_copy(update={
        "analysis_id": analysis_id, "image_sha256": image_hash,
        "source_filename": active.filename, "acquisition_source": active.source,
        "processing_version": PROCESSING_VERSION, "operating_mode": mode,
        "model_identity": segmentation_service.model_identity if result.model_status.startswith("YOLO_") else None,
    })


def _png_data_url(image: ImageArray) -> str:
    encoded, png = cv2.imencode(".png", image)
    if not encoded:
        raise RuntimeError("OpenCV could not encode a segmentation output")
    payload = base64.b64encode(png.tobytes()).decode("ascii")
    return f"data:image/png;base64,{payload}"


@router.post(
    "/segmentation/demo",
    response_model=SegmentationResponse,
    summary="Run experimental segmentation on the configured harness image",
)
def segment_demo_image() -> SegmentationResponse:
    active = active_image_service.get_active_image()
    try:
        result = segmentation_service.segment(active.bgr_image, filename=active.filename)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail=f"Segmentation failed: {exc}") from exc

    return SegmentationResponse(
        source_image=active.filename,
        method=result.model_status,
        production_ready=False,
        disclaimer=(
            "Engineering feasibility output only. This is not the final production "
            "segmentation algorithm and has not been validated for inspection decisions."
        ),
        metrics=SegmentationMetrics(
            harness_occupied_percentage=result.occupied_percentage,
            contour_count=result.contour_count,
            otsu_threshold=result.otsu_threshold,
            removed_component_count=result.removed_component_count,
            excluded_border_component_count=result.excluded_border_component_count,
            image_width=result.image_width,
            image_height=result.image_height,
        ),
        images=SegmentationImages(
            binary_mask=_png_data_url(result.binary_mask),
            contour_image=_png_data_url(result.contour_image),
            skeleton_image=_png_data_url(result.skeleton_image),
            isolated_harness=_png_data_url(result.isolated_harness_image) if result.isolated_harness_image is not None else None,
        ),
    )


@router.post(
    "/color-inspection",
    response_model=ColorInspectionResponse,
    summary="Inspect colour within a configured checkpoint ROI",
)
def inspect_checkpoint_colour(
    payload: ColorInspectionRequest,
    db: Session = Depends(get_db),
) -> ColorInspectionResponse:
    checkpoint = db.scalar(
        select(Checkpoint).where(
            Checkpoint.model_id == payload.model_id,
            Checkpoint.checkpoint_id == payload.checkpoint_id,
        )
    )
    if checkpoint is None:
        raise HTTPException(status_code=404, detail="Checkpoint not found")
    expected_col = payload.expected_colour
    if not expected_col:
        val = (checkpoint.expected_value or "").strip().upper()
        if val in ("BLACK", "WHITE", "BLUE", "RED", "GREEN", "YELLOW", "ORANGE", "GREY", "GRAY"):
            expected_col = val
        else:
            raise HTTPException(422, "An explicit expected colour is required for this checkpoint")

    active = active_image_service.get_active_image()
    image = active.bgr_image

    try:
        result = color_inspection_service.inspect(
            image,
            expected_colour=expected_col,
            center_x=checkpoint.reference_x,
            center_y=checkpoint.reference_y,
            roi_width=checkpoint.roi_width,
            roi_height=checkpoint.roi_height,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return ColorInspectionResponse(
        model_id=checkpoint.model_id,
        checkpoint_id=checkpoint.checkpoint_id,
        checkpoint_name=checkpoint.checkpoint_name,
        expected_colour=result.expected_colour,
        detected_colour=result.detected_colour,
        mean_hsv=ColourVector(
            channel_1=result.mean_hsv[0],
            channel_2=result.mean_hsv[1],
            channel_3=result.mean_hsv[2],
        ),
        mean_lab=ColourVector(
            channel_1=result.mean_lab[0],
            channel_2=result.mean_lab[1],
            channel_3=result.mean_lab[2],
        ),
        confidence=result.confidence,
        status=result.status,
        roi=ROIInformation(
            x=result.roi.x,
            y=result.roi.y,
            width=result.roi.width,
            height=result.roi.height,
        ),
        debug_roi_image=_png_data_url(result.roi.image) if payload.debug else None,
        disclaimer=(
            "Development colour feasibility result only. Production use requires controlled "
            "lighting, camera colour calibration, and validated model-specific thresholds."
        ),
    )


@router.post(
    "/wire-color-identification",
    response_model=WireColorIdentificationResponse,
    summary="Identify dark blue, black, and green wire sections on the active workpiece",
)
def identify_wire_colors() -> WireColorIdentificationResponse:
    active = active_image_service.get_active_image()
    try:
        return wire_color_service.identify_colors(
            active.bgr_image,
            source_filename=active.filename,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail=f"Wire colour identification failed: {exc}") from exc


@router.post(
    "/feature-extraction",
    response_model=FeatureExtractionResponse,
    summary="Extract visual and geometric features from the active wire harness image",
)
def extract_active_image_features(
    payload: FeatureExtractionRequest | None = None,
    expected_image_sha256: str | None = None,
) -> FeatureExtractionResponse:
    try:
        active = active_image_service.get_active_image()
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    return _analyse_record(active, payload or FeatureExtractionRequest(), expected_image_sha256)


@router.post("/feature-extraction/demo", response_model=FeatureExtractionResponse)
def extract_demo_image_features(payload: FeatureExtractionRequest | None = None):
    try:
        active = active_image_service.load_demo_image()
    except (FileNotFoundError, RuntimeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return _analyse_record(active, payload or FeatureExtractionRequest(), None)
