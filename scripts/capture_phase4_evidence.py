"""Generate clearly synthetic Phase 4 registration and checkpoint evidence."""

import argparse
import base64
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np

from app.schemas.board_registration import BoardRegistrationConfig, CaptureRegistration, DICTIONARY_SIZE
from app.services.golden_inspection_service import GoldenInspectionService


BOARD_PATH = Path("images_001/001/001_01_board_crop.png")
JPEG_PATH = Path("data/test_images/harness_sample_01.jpeg")
WARP = np.array([[1, .008, 6], [.004, 1, 8], [-7e-6, 9e-6, 1]], dtype=np.float32)


def png(image):
    ok, encoded = cv2.imencode(".png", image)
    if not ok:
        raise ValueError("PNG encoding failed")
    return encoded.tobytes()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def synthetic_board(dictionary="DICT_4X4_50", *, omit_id=None, replace_id=None):
    image = np.full((600, 960, 3), 248, np.uint8)
    cv2.line(image, (270, 300), (690, 300), (30, 30, 30), 8)
    cv2.putText(image, "SYNTHETIC BOARD", (350, 215), cv2.FONT_HERSHEY_SIMPLEX, .65, (130, 130, 130), 1)
    aruco = cv2.aruco
    codebook = aruco.getPredefinedDictionary(getattr(aruco, dictionary))
    positions = [(75, 62), (828, 62), (75, 488), (828, 488), (245, 140), (667, 412)]
    for index, (x, y) in enumerate(positions, 1):
        if index == omit_id:
            continue
        marker_id = DICTIONARY_SIZE[dictionary] - 1 if index == replace_id else index
        marker = aruco.generateImageMarker(codebook, marker_id, 56)
        image[y:y+56, x:x+56] = marker[:, :, None]
    return image


def fixture(dictionary="DICT_4X4_50"):
    service = GoldenInspectionService()
    reference = synthetic_board(dictionary)
    raw = png(reference)
    markers = service._detect_markers(reference, dictionary)
    layout = BoardRegistrationConfig(
        board_id="SYNTHETIC-BOARD", revision="S1", reference_sha256=digest(raw),
        coordinate_frame="decoded_source_pixels", method="fiducial", dictionary=dictionary,
        markers=[{"marker_id": identifier, "role": "fit" if identifier <= 4 else "check",
                  "corners": group[0].tolist()} for identifier, group in sorted(markers.items())],
    )
    frame = cv2.warpPerspective(reference, WARP, (960, 600), borderValue=(248, 248, 248))
    config = {
        "image_width": 960, "image_height": 600, "image_sha256": layout.reference_sha256,
        "coordinate_frame": "decoded_source_pixels", "source_filename": "synthetic-reference.png",
        "registry_reference": ["Synthetic", "SYNTHETIC", "D1", "R1"],
        "board_registration": layout.model_dump(mode="json"),
        "calibration_record": {
            "calibration_id": "DECLARED-DEMO-CAL", "reference_sha256": layout.reference_sha256,
            "board_id": layout.board_id, "board_revision": layout.revision,
        },
        "checkpoints": [
            {"checkpoint_id": "WIRE-WIDTH", "reference_x": 440, "reference_y": 300,
             "wire_probe": {"kind": "wire_width_px", "segment": [[440, 280], [440, 320]]}},
            {"checkpoint_id": "WIRE-PRESENCE", "reference_x": 500, "reference_y": 300,
             "wire_probe": {"kind": "wire_presence", "segment": [[500, 280], [500, 320]]}},
            {"checkpoint_id": "UNSUPPORTED", "reference_x": 460, "reference_y": 300, "expected_value": 85.0},
            {"checkpoint_id": "OUTSIDE-CONTROLS", "reference_x": 8, "reference_y": 8},
        ],
    }
    return reference, raw, frame, layout, config


def manual_layout(reference_digest, frame_digest):
    fit = [(80, 70), (860, 75), (78, 530), (860, 528), (480, 100), (470, 500)]
    checks = [(260, 160), (700, 185), (235, 420), (730, 430)]
    controls = fit + checks
    destinations = cv2.perspectiveTransform(np.float32([controls]), WARP)[0].tolist()
    layout = BoardRegistrationConfig(
        board_id="SYNTHETIC-BOARD", revision="S1", reference_sha256=reference_digest,
        coordinate_frame="decoded_source_pixels", method="manual",
        landmarks=[
            {"landmark_id": f"L{i}", "role": "fit" if i < len(fit) else "check", "kind": "fixture", "point": point}
            for i, point in enumerate(controls)
        ],
    )
    capture = CaptureRegistration(
        board_id=layout.board_id, revision=layout.revision, image_sha256=frame_digest,
        coordinate_frame=layout.coordinate_frame, landmarks={f"L{i}": point for i, point in enumerate(destinations)},
    )
    return layout, capture


def draw_matches(reference, frame, result, title):
    height = max(reference.shape[0], frame.shape[0])
    width = reference.shape[1]
    raster = np.full((height + 35, width + frame.shape[1], 3), 248, np.uint8)
    raster[35:35+reference.shape[0], :width] = reference
    raster[35:35+frame.shape[0], width:] = frame
    cv2.putText(raster, title, (14, 23), cv2.FONT_HERSHEY_SIMPLEX, .65, (40, 40, 40), 1, cv2.LINE_AA)
    for item in result.attempts[-1].get("matches", []) if result.attempts else []:
        a = tuple(np.rint(item["reference"]).astype(int) + [0, 35])
        b = tuple(np.rint(item["workpiece"]).astype(int) + [width, 35])
        color = (0, 150, 240) if item["held_out"] else (120, 150, 45)
        if not item["supported"]:
            color = (90, 75, 205)
        cv2.line(raster, a, b, color, 1, cv2.LINE_AA)
        cv2.circle(raster, a, 3, color, -1)
        cv2.circle(raster, b, 3, color, -1)
    return png(raster)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    service = GoldenInspectionService()
    reference, raw, frame, layout, configuration = fixture()
    frame_digest = digest(png(frame))
    registration = service.register_images(reference, frame, (960, 600), layout=layout)
    inspection = service.inspect_image(frame, config=configuration, reference_bytes=raw, capture_sha256=frame_digest)
    assert registration.matrix is not None and inspection.results[0].pixel_observation is not None
    (args.output / "synthetic-board-registration.png").write_bytes(draw_matches(
        reference, frame, registration, "Synthetic ArUco board   /   Fit green   /   Independent check orange",
    ))
    marked = base64.b64decode(inspection.marked_image_data_url.split(",", 1)[1])
    (args.output / "synthetic-checkpoint-projection.png").write_bytes(marked)
    from dataclasses import asdict
    (args.output / "synthetic-inspection.json").write_text(json.dumps({
        "synthetic": True, "registration": registration.summary(),
        "transformation": inspection.topology_summary["transformation"],
        "calibration": inspection.topology_summary["calibration"],
        "observations": [asdict(item) for item in inspection.results],
        "projection_rejections": inspection.topology_summary["projection_rejections"],
    }, indent=2, allow_nan=False))
    board, jpeg = (cv2.imread(str(path)) for path in (BOARD_PATH, JPEG_PATH))
    result = service.register_images(board, jpeg, (board.shape[1], board.shape[0]))
    assert result.matrix is None
    (args.output / "real-rejected-registration.png").write_bytes(draw_matches(
        board, jpeg, result, "Real JPEG / board crop   /   Candidate fit rejected",
    ))
    marker_census = {
        name: {dictionary: sorted(service._detect_markers(image, dictionary)) for dictionary in DICTIONARY_SIZE}
        for name, image in (("board", board), ("jpeg", jpeg))
    }
    (args.output / "real-registration.json").write_text(json.dumps({
        "accepted": result.matrix is not None, "method": result.method, "attempts": result.attempts,
        "decoded_dimensions": {"board": list(board.shape[:2][::-1]), "jpeg": list(jpeg.shape[:2][::-1])},
        "marker_census": marker_census,
    }, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
