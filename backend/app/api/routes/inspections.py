from __future__ import annotations


from fastapi import APIRouter, HTTPException
from app.schemas.sticker import StickerFieldData, StickerInspectionReport
from app.services.active_image_service import active_image_service
from app.services.sticker_inspection_service import StickerInspectionService

router = APIRouter(prefix="/inspections", tags=["Inspections"])
sticker_service = StickerInspectionService()


def _build_sticker_report(active=None) -> StickerInspectionReport:
    active = active if active is not None else active_image_service.get_active_image()
    outcome = sticker_service.inspect(active.bgr_image)
    return StickerInspectionReport(
        present=outcome.present,
        status=outcome.status,
        notification=outcome.notification,
        confidence=outcome.confidence,
        fields=StickerFieldData(
            harness_code=outcome.fields.harness_code,
            part_number=outcome.fields.part_number,
            description=outcome.fields.description,
            drawing_number=outcome.fields.drawing_number,
            serial_number=outcome.fields.serial_number,
            barcode_payload=outcome.fields.barcode_payload,
            supplier=outcome.fields.supplier,
            batch_code=outcome.fields.batch_code,
        ),
        thumbnail=outcome.thumbnail_data_url,
    )


@router.get(
    "/sticker",
    response_model=StickerInspectionReport,
    summary="Inspect active image for specification sticker and extract details",
)
def get_active_sticker_inspection() -> StickerInspectionReport:
    try:
        return _build_sticker_report()
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Sticker inspection failed: {exc}") from exc


@router.post(
    "/sticker",
    response_model=StickerInspectionReport,
    summary="Inspect active image for specification sticker and extract details",
)
def inspect_active_sticker() -> StickerInspectionReport:
    try:
        return _build_sticker_report()
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Sticker inspection failed: {exc}") from exc
