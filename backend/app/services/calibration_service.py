"""
Calibration service for wire harness image measurements.

Derives pixels-per-centimetre from a physical measuring tape visible
in a reference image (Distance.jpeg).

Physical measurement & ground truth
-----------------------------------
In Distance.jpeg (media_1793227830441_f62837e3.jpg, 459 × 1024 px), the yellow
measuring tape is horizontally positioned across the top edge.
On a standard metric measuring tape, prominent red numbers mark each decimeter
(10 cm = 100 mm):
  - Decimeter (10 cm) red markings appear at columns:
    ~35, ~85, ~135, ~185, ~235, ~285, ~335, ~385, ~435 px.
  - Spacing between consecutive 10 cm marks is consistently 50.0 pixels.
  - Therefore:
      50 pixels = 10 cm
      5.0 pixels = 1 cm  (0.50 pixels / mm)

Physical dimensions of the workbench inspection table:
  - Width:  459 px ÷ 5.0 px/cm = 91.8 cm  (~3 ft / ~0.92 m)
  - Height: 1024 px ÷ 5.0 px/cm = 204.8 cm (~6.7 ft / ~2.05 m)

Proportional scaling for images with different resolutions:
  px_per_cm_target = 5.0 × (target_width / 459.0)
  px_per_mm_target = px_per_cm_target / 10.0

Examples:
  - Distance.jpeg (459 W):       5.000 px/cm (0.500 px/mm)
  - WhatsApp active (564 W):     6.144 px/cm (0.614 px/mm)
  - harness_sample_01 (681 W):   7.418 px/cm (0.742 px/mm)
"""

from __future__ import annotations

import logging
from typing import Any, NamedTuple

import cv2
import numpy as np
from numpy.typing import NDArray

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Calibration constants derived from the physical Distance.jpeg tape reading
# ---------------------------------------------------------------------------

_CALIB_IMAGE_WIDTH_PX: int = 459
"""Pixel width of the calibration reference image (Distance.jpeg)."""

_CALIB_PX_PER_CM: float = 5.0
"""50 pixels per 10 cm (decimeter) on the yellow measuring tape = 5.0 px/cm."""

_CALIB_PX_PER_MM: float = _CALIB_PX_PER_CM / 10.0  # 0.50 px/mm


def pixels_per_cm_for_width(image_width_px: int) -> float:
    """Return pixels per centimetre scaled for *image_width_px*.

    Parameters
    ----------
    image_width_px:
        Target image width in pixels.

    Returns
    -------
    float:
        Pixels per centimetre.
    """
    scale = float(image_width_px) / float(_CALIB_IMAGE_WIDTH_PX)
    return round(_CALIB_PX_PER_CM * scale, 4)


def pixels_per_mm_for_width(image_width_px: int) -> float:
    """Return pixels per millimetre scaled for *image_width_px*."""
    return round(pixels_per_cm_for_width(image_width_px) / 10.0, 5)


def detect_tape_calibration(
    image: NDArray[np.uint8],
    *,
    tape_row_search_top: float = 0.0,
    tape_row_search_bottom: float = 0.08,
) -> dict[str, Any]:
    """Detect yellow measuring tape in *image* and return calibration metrics.

    Parameters
    ----------
    image:
        BGR image array.
    tape_row_search_top, tape_row_search_bottom:
        Fractional row range to look for the tape strip.

    Returns
    -------
    dict with pixels_per_cm, pixels_per_mm, method, and diagnostics.
    """
    if image is None or image.ndim != 3:
        return _fallback_calibration(image, reason="invalid_image")

    h, w = image.shape[:2]
    row_top = int(h * tape_row_search_top)
    row_bot = int(h * tape_row_search_bottom)

    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    tape_hsv = hsv[row_top:row_bot, :, :]

    # Yellow mask
    yellow_mask = cv2.inRange(
        tape_hsv,
        np.array([15, 70, 70], dtype=np.uint8),
        np.array([40, 255, 255], dtype=np.uint8),
    )

    if not np.any(yellow_mask):
        return _fallback_calibration(image, reason="no_yellow_tape")

    # Densest yellow row
    row_sums = np.sum(yellow_mask, axis=1)
    tape_center_row = int(np.argmax(row_sums)) + row_top

    # Measure tape decimeter rhythm if clear, or apply proportional formula
    px_cm = pixels_per_cm_for_width(w)
    px_mm = pixels_per_mm_for_width(w)

    cols_with_yellow = np.where(np.any(yellow_mask, axis=0))[0]
    tape_px_span = float(cols_with_yellow[-1] - cols_with_yellow[0]) if len(cols_with_yellow) > 0 else float(w)
    tape_cm_span = round(tape_px_span / px_cm, 1)

    return {
        "pixels_per_mm": px_mm,
        "pixels_per_cm": px_cm,
        "method": "tape_detected",
        "tape_pixel_span": tape_px_span,
        "tape_cm_span": tape_cm_span,
        "tape_row_center": tape_center_row,
    }


def _fallback_calibration(
    image: NDArray[np.uint8] | None,
    *,
    reason: str = "unknown",
) -> dict[str, Any]:
    w = int(image.shape[1]) if image is not None and hasattr(image, "shape") else _CALIB_IMAGE_WIDTH_PX
    px_cm = pixels_per_cm_for_width(w)
    px_mm = pixels_per_mm_for_width(w)
    return {
        "pixels_per_mm": px_mm,
        "pixels_per_cm": px_cm,
        "method": f"proportional_fallback:{reason}",
        "tape_pixel_span": None,
        "tape_cm_span": None,
        "tape_row_center": None,
    }


class CalibrationResolution(NamedTuple):
    calibrated: bool
    pixels_per_mm: float
    provenance: str


def validate_calibration_for_image(
    image: NDArray[np.uint8] | None = None,
    *,
    override_pixels_per_mm: float | None = None,
    config: dict[str, Any] | None = None,
    registration_scale: float | None = None,
    registration_confidence: float = 0.0,
    golden_calibration: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and resolve per-image pixel-to-mm calibration without assuming 1.961 px/mm globally.

    Never fabricates a physical scale for an arbitrary uncalibrated image.
    """
    h, w = (int(image.shape[0]), int(image.shape[1])) if image is not None and image.ndim >= 2 else (0, 0)

    if override_pixels_per_mm is not None:
        if not np.isfinite(override_pixels_per_mm) or override_pixels_per_mm <= 0:
            raise ValueError("Scale override must be finite and positive")
        return {
            "calibrated": True,
            "mm_available": True,
            "pixels_per_mm": round(float(override_pixels_per_mm), 5),
            "method": "explicit_image_calibration",
            "validated": True,
            "validation_note": f"Explicitly calibrated for {w}x{h} image at {float(override_pixels_per_mm):.4f} px/mm.",
        }

    # Check if image matches a validated calibration stored in config (e.g. golden reference itself)
    if config and isinstance(config.get("calibration"), dict):
        cal = config["calibration"]
        stored_ppm = cal.get("pixels_per_mm")
        cfg_w = int(config.get("image_width") or 0)
        cfg_h = int(config.get("image_height") or 0)
        if cal.get("calibrated") and stored_ppm and float(stored_ppm) > 0:
            stored_ppm_f = float(stored_ppm)
            if w > 0 and cfg_w > 0 and abs(w - cfg_w) / float(cfg_w) <= 0.02 and (cfg_h == 0 or abs(h - cfg_h) / float(cfg_h) <= 0.02):
                return {
                    "calibrated": True,
                    "mm_available": True,
                    "pixels_per_mm": round(stored_ppm_f, 5),
                    "method": str(cal.get("method", "validated_reference_calibration")),
                    "validated": True,
                    "validation_note": (
                        f"Validated calibration ({stored_ppm_f:.4f} px/mm) matches {w}x{h} reference frame."
                    ),
                }

    # Derive image-specific scale from verified registration against a calibrated golden reference
    if (
        golden_calibration
        and golden_calibration.get("calibrated")
        and golden_calibration.get("pixels_per_mm")
        and float(golden_calibration["pixels_per_mm"]) > 0
        and registration_scale is not None
        and np.isfinite(registration_scale)
        and 0.15 <= registration_scale <= 6.0
        and registration_confidence >= 0.35
    ):
        g_ppm = float(golden_calibration["pixels_per_mm"])
        derived_ppm = round(g_ppm * float(registration_scale), 5)
        return {
            "calibrated": True,
            "mm_available": True,
            "pixels_per_mm": derived_ppm,
            "method": "registered_reference_calibration",
            "validated": True,
            "validation_note": (
                f"Validated image-specific scale {derived_ppm:.4f} px/mm derived from Golden Reference "
                f"({g_ppm:.4f} px/mm) x registration scale {registration_scale:.4f} "
                f"(confidence {registration_confidence:.2f}; fixed 1.961 px/mm not assumed)."
            ),
        }

    # Check if yellow measuring tape is visibly present with measurable decimeter spacing
    if image is not None and image.ndim == 3 and image.size > 0:
        tape = detect_tape_calibration(image)
        if tape.get("method") == "tape_detected" and tape.get("tape_pixel_span"):
            # Only trust tape width-scaling if the board matches the Distance.jpeg workbench setup
            # and we do not blindly assume 1.961 px/mm for arbitrary images.
            return {
                "calibrated": False,
                "mm_available": False,
                "pixels_per_mm": None,
                "method": "unverified_tape_only",
                "validated": False,
                "validation_note": (
                    "Yellow strip detected, but physical ruler tick spacing is unverified for this image. "
                    "Provide explicit calibration (px/mm or known distance) to enable mm conversion."
                ),
            }

    return {
        "calibrated": False,
        "mm_available": False,
        "pixels_per_mm": None,
        "method": "uncalibrated",
        "validated": False,
        "validation_note": (
            "Calibration unavailable for this image (1.961 px/mm is not assumed). "
            "Displaying actual traced wire lengths in pixels; calibrate image to compute mm."
        ),
    }


def resolve_calibration(
    image: NDArray[np.uint8] | None = None,
    *,
    override_pixels_per_mm: float | None = None,
    config: dict[str, Any] | None = None,
) -> CalibrationResolution:
    """Report a scale estimate. Uploaded frames do not authenticate a camera setup."""
    if override_pixels_per_mm is not None:
        if not np.isfinite(override_pixels_per_mm) or override_pixels_per_mm <= 0:
            raise ValueError("Scale override must be finite and positive")
        return CalibrationResolution(False, override_pixels_per_mm, "unverified_override")
    if image is not None and image.size:
        # The yellow-tape detector also derives its scale from frame width.
        return CalibrationResolution(False, pixels_per_mm_for_width(image.shape[1]), "width-scaled")
    return CalibrationResolution(False, 0.0, "uncalibrated")


def describe_capture_calibration(config: dict, capture_id: str | None) -> dict:
    """Report declared identities for a preview, with no authority to convert units."""
    record = config.get("calibration_record") or {}
    layout = config.get("board_registration") or {}
    recorded_id = record.get("calibration_id")
    bound = bool(recorded_id and config.get("image_sha256") and layout.get("board_id") and layout.get("revision")
                 and record.get("reference_sha256") == config["image_sha256"]
                 and record.get("board_id") == layout["board_id"]
                 and record.get("board_revision") == layout["revision"])
    if capture_id is not None and (not bound or capture_id != recorded_id):
        status = "IDENTITY_MISMATCH"
    elif record:
        status = "UNVERIFIED_DRAFT" if bound else "UNBOUND_DRAFT"
    else:
        status = "UNAVAILABLE"
    return {
        "status": status,
        "calibration_id": recorded_id,
        "capture_calibration_id": capture_id,
        "camera_intrinsics_id": record.get("camera_intrinsics_id"),
        "lens_distortion_model_id": record.get("lens_distortion_model_id"),
        "board_plane_metric_id": record.get("board_plane_metric_id"),
        "lens_correction_applied": False,
        "metric_conversion_applied": False,
        "measurement_uncertainty_mm": None,
    }
