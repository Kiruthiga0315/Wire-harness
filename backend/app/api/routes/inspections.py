from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import Checkpoint, ProductModel
from app.schemas.inspection import MockInspectionRequest, MockInspectionResponse
from app.services.active_image_service import active_image_service
from app.services.mock_inspection_service import MockInspectionService

router = APIRouter(prefix="/inspections", tags=["Inspections"])
logger = logging.getLogger(__name__)
mock_inspection_service = MockInspectionService()
DEMO_PROCESSING_SECONDS = 1.0


@router.post(
    "/demo/process",
    response_model=MockInspectionResponse,
    summary="Run deterministic mock inspection",
)
async def process_demo_inspection(
    payload: MockInspectionRequest,
    db: Session = Depends(get_db),
) -> MockInspectionResponse:
    model = db.scalar(select(ProductModel).where(ProductModel.model_id == payload.model_id))
    if model is None:
        raise HTTPException(status_code=404, detail="Product model not found")

    checkpoints = list(
        db.scalars(
            select(Checkpoint)
            .where(
                Checkpoint.model_id == payload.model_id,
                Checkpoint.enabled.is_(True),
                Checkpoint.checkpoint_id.like("CP-%"),
            )
            .order_by(Checkpoint.id)
        )
    )
    if not checkpoints:
        raise HTTPException(status_code=422, detail="No enabled checkpoints are configured")

    logger.info("Mock inspection started | model=%s", payload.model_id)
    await asyncio.sleep(DEMO_PROCESSING_SECONDS)
    try:
        active_rec = active_image_service.get_active_image()
        img_width = active_rec.width
        img_height = active_rec.height
        if img_width == 1800 and img_height == 560:
            table_box = None
        else:
            from app.api.routes.images import detect_table_box
            table_box = detect_table_box(active_rec.bgr_image)
    except Exception:
        img_width = None
        img_height = None
        table_box = None

    response = mock_inspection_service.evaluate(
        model,
        checkpoints,
        cycle_time_seconds=DEMO_PROCESSING_SECONDS,
        image_width=img_width,
        image_height=img_height,
        table_crop=table_box,
    )

    result_response = MockInspectionResponse(
        inspection_id=response.inspection_id,
        model_id=response.model_id,
        model_name=response.model_name,
        state=response.state,
        total_checkpoints=response.total_checkpoints,
        passed=response.passed,
        failed=response.failed,
        warnings=response.warnings,
        cycle_time_seconds=response.cycle_time_seconds,
        timestamp=response.timestamp,
        results=response.results,
    )

    logger.info(
        "Mock inspection completed | model=%s | result=%s",
        payload.model_id,
        result_response.state,
    )
    return result_response
