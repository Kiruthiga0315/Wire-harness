from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse

from app.services.golden_reference_service import golden_reference_service

router = APIRouter(prefix="/golden-reference", tags=["Legacy reference evidence"])


@router.get("", summary="Get golden reference configuration and checkpoints")
def get_golden_reference() -> dict[str, Any]:
    try:
        return golden_reference_service.get_configuration()
    except (ValueError, OSError) as exc:
        raise HTTPException(503, "Golden reference configuration unavailable") from exc


@router.get("/export/csv", summary="Export golden reference as CSV")
def export_csv() -> PlainTextResponse:
    csv_text = golden_reference_service.export_csv()
    return PlainTextResponse(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="golden_measurements.csv"'},
    )


@router.get("/export/json", summary="Export golden reference as JSON")
def export_json() -> dict[str, Any]:
    return golden_reference_service.get_configuration()


@router.get("/images/{image_name}", summary="Get golden reference image assets")
def get_golden_image(image_name: str) -> FileResponse:
    allowed = {
        "golden_harness.png": golden_reference_service.golden_image_path,
        "measurement_sheet.png": golden_reference_service.sheet_image_path,
    }
    path = allowed.get(image_name)
    if path is None or not path.exists():
        raise HTTPException(status_code=404, detail=f"Image asset '{image_name}' not found")
    media_type = "image/png" if path.suffix == ".png" else "image/jpeg"
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )
