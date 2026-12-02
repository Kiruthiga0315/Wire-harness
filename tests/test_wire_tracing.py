from __future__ import annotations

import math
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.services.calibration_service import validate_calibration_for_image
from app.services.wire_tracing_service import WireTracingService


def _make_curved_wire_image(width: int = 420, height: int = 280, dark_bg: bool = False) -> np.ndarray:
    bg = (25, 25, 25) if dark_bg else (240, 240, 240)
    fg = (230, 230, 230) if dark_bg else (25, 25, 25)
    img = np.full((height, width, 3), bg, dtype=np.uint8)
    # Draw an S-shaped multi-bend wire between two terminals (60, 140) and (360, 140)
    pts = np.array(
        [[60, 140], [130, 140], [150, 60], [270, 60], [290, 220], [360, 140]],
        dtype=np.int32,
    )
    cv2.polylines(img, [pts], isClosed=False, color=fg, thickness=8, lineType=cv2.LINE_AA)
    return img


def test_curved_wire_traces_actual_path_not_euclidean(tmp_path: Path) -> None:
    svc = WireTracingService(data_dir=tmp_path)
    img = _make_curved_wire_image()
    res = svc.analyze_image(img)

    assert len(res.terminals) == 2
    assert len(res.connections) == 1
    conn = res.connections[0]

    # Straight distance between (60,140) and (360,140) is ~300 px; actual S-bend route is > 550 px
    assert conn.straight_distance_px < 320.0
    assert conn.actual_path_length_px > 520.0
    assert conn.tortuosity > 1.6
    assert conn.bend_count >= 2
    # Uncalibrated image must NOT fabricate mm values
    assert res.calibration["calibrated"] is False
    assert conn.mm_available is False
    assert conn.actual_length_mm is None


def test_explicit_calibration_converts_traced_px_to_mm(tmp_path: Path) -> None:
    svc = WireTracingService(data_dir=tmp_path)
    img = _make_curved_wire_image()
    res = svc.analyze_image(img, override_pixels_per_mm=2.0)

    assert res.calibration["calibrated"] is True
    assert res.calibration["pixels_per_mm"] == 2.0
    conn = res.connections[0]
    assert conn.mm_available is True
    assert conn.actual_length_mm == round(conn.actual_path_length_px / 2.0, 2)


def test_calibration_does_not_blindly_assume_1_961_for_different_resolution() -> None:
    img = np.full((325, 1024, 3), 230, dtype=np.uint8)
    stale_cfg = {
        "image_width": 1800,
        "image_height": 560,
        "calibration": {"calibrated": True, "pixels_per_mm": 1.9608, "method": "manual_calibration"},
    }
    cal = validate_calibration_for_image(img, config=stale_cfg)
    assert cal["calibrated"] is False
    assert cal["mm_available"] is False
    assert cal["pixels_per_mm"] is None


def test_dark_background_wire_tracing_works(tmp_path: Path) -> None:
    svc = WireTracingService(data_dir=tmp_path)
    img = _make_curved_wire_image(dark_bg=True)
    res = svc.analyze_image(img)

    assert len(res.terminals) == 2
    assert len(res.connections) == 1
    assert res.connections[0].actual_path_length_px > 500.0


def test_rotated_and_scaled_image_registers_and_compares_accurately(tmp_path: Path) -> None:
    svc = WireTracingService(data_dir=tmp_path)
    rng = np.random.default_rng(7)
    board = rng.integers(190, 235, (400, 640, 3), dtype=np.uint8)
    # Add rich corner/fiduciary markers on the board so SIFT registers cleanly across rotation & scale
    for rx, ry in ((45, 45), (585, 45), (45, 345), (585, 345), (310, 45), (310, 345)):
        cv2.rectangle(board, (rx - 14, ry - 14), (rx + 14, ry + 14), (165, 165, 165), 2)
        cv2.line(board, (rx - 10, ry), (rx + 10, ry), (150, 150, 150), 2)
    pts = np.array([[120, 210], [220, 210], [260, 120], [400, 120], [440, 260], [520, 210]], dtype=np.int32)
    cv2.polylines(board, [pts], isClosed=False, color=(20, 20, 20), thickness=8, lineType=cv2.LINE_AA)

    svc.build_golden_database(
        board,
        image_name="synthetic_board.png",
        override_pixels_per_mm=2.0,
        use_checkpoint_ground_truth=False,
    )

    # Rotate +10 degrees and scale by 0.80x
    rot_mat = cv2.getRotationMatrix2D((320, 200), 10.0, 0.80)
    transformed = cv2.warpAffine(board, rot_mat, (640, 400), borderValue=(220, 220, 220))

    cmp = svc.compare_with_golden(transformed, test_filename="rotated_scaled.png", tolerance_mm=20.0)
    assert cmp["registration"]["method"] == "sift_ransac_homography"
    assert cmp["calibration"]["calibrated"] is True
    assert abs(cmp["calibration"]["pixels_per_mm"] - 1.60) < 0.15
    assert cmp["summary"]["total_connections"] == 1
    row = cmp["comparison_table"][0]
    assert row["status"] == "PASS"
    assert row["mm_available"] is True
    assert abs(row["difference_mm"]) <= 20.0


def test_reference_board_image_builds_valid_golden_db(tmp_path: Path) -> None:
    ref_path = Path(__file__).resolve().parents[1] / "data" / "golden_reference" / "reference_board.jpg"
    if not ref_path.is_file():
        pytest.skip("Optional commissioned upstream board image not distributed")
    img = cv2.imread(str(ref_path), cv2.IMREAD_COLOR)
    assert img is not None

    svc = WireTracingService(data_dir=tmp_path)
    db = svc.build_golden_database(img, image_name="reference_board.jpg", override_pixels_per_mm=0.877)
    assert len(db["terminals"]) >= 20
    assert len(db["connections"]) >= 15
    assert all(c["actual_path_length_px"] > 0 for c in db["connections"])
    assert all(c["actual_length_mm"] is not None for c in db["connections"])


def test_different_images_produce_different_pixel_traced_checkpoints(tmp_path: Path) -> None:
    from app.services.golden_reference_service import GoldenReferenceService

    grs = GoldenReferenceService(data_dir=tmp_path)

    img_a = _make_curved_wire_image(width=420, height=280)
    img_b = np.full((320, 500, 3), 240, dtype=np.uint8)
    pts_b = np.array([[50, 70], [150, 70], [180, 160], [280, 160]], dtype=np.int32)
    cv2.polylines(img_b, [pts_b], isClosed=False, color=(20, 20, 20), thickness=8, lineType=cv2.LINE_AA)

    res_a = grs.generate_pixel_checkpoints(img_a, image_name="img_a.png", save_as_golden=False)
    res_b = grs.generate_pixel_checkpoints(img_b, image_name="img_b.png", save_as_golden=False)

    assert len(res_a["checkpoints"]) == 2
    assert len(res_b["checkpoints"]) == 2
    coords_a = {(c["reference_x"], c["reference_y"]) for c in res_a["checkpoints"]}
    coords_b = {(c["reference_x"], c["reference_y"]) for c in res_b["checkpoints"]}
    assert coords_a != coords_b
    assert res_a["checkpoints"][0]["length_px"] > 500.0
    assert 250.0 < res_b["checkpoints"][0]["length_px"] < 350.0
    assert abs(res_a["checkpoints"][0]["length_px"] - res_b["checkpoints"][0]["length_px"]) > 150.0
