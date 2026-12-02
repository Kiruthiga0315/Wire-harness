from pathlib import Path

import cv2
import numpy as np
import pytest

from app.services.golden_inspection_service import GoldenInspectionService
from app.services.harness_graph_service import HarnessGraphService
from app.services.harness_segmentation_service import HarnessSegmentationService
from app.services.image_preprocessing_service import ImagePreprocessingService


ROOT = Path(__file__).resolve().parents[2]
BOARD = ROOT / "images_001/001/001_01_board_crop.png"
JPEG = ROOT / "data/test_images/harness_sample_01.jpeg"


def read(path):
    if path == JPEG and not path.is_file():
        pytest.skip("Optional local landscape JPEG not distributed")
    result = cv2.imread(str(path))
    assert result is not None
    return result


def test_visible_diagonal_ridge_is_recovered_in_the_board_crop():
    # Witness locations are inside the visible right-hand breakout. Use a crop to
    # rule out a connection by way of the trunk or board markings elsewhere.
    image = ImagePreprocessingService().preprocess(read(BOARD)).preprocessed_image
    control = HarnessSegmentationService(recover_visible_ridges=False).segment(image)
    repaired = HarnessSegmentationService().segment(image)
    ys, xs = slice(252, 351), slice(1325, 1460)
    positions = ((5, 95), (128, 8))
    for mask, expected in ((control.binary_mask, False), (repaired.binary_mask, True),
                           (repaired.skeleton_image, True)):
        _, labels = cv2.connectedComponents(mask[ys, xs], connectivity=8)
        a, b = (labels[y-2:y+3, x-2:x+3] for x, y in positions)
        common = (set(a.ravel()) & set(b.ravel())) - {0}
        assert bool(common) is expected


def test_jpeg_preserves_visible_trunk_without_frame_growth():
    image = ImagePreprocessingService().preprocess(read(JPEG)).preprocessed_image
    control = HarnessSegmentationService(recover_visible_ridges=False).segment(image)
    repaired = HarnessSegmentationService().segment(image)
    assert np.all(repaired.binary_mask[control.binary_mask > 0] == 255)
    assert not np.any(repaired.recovered_pixels[:18])
    assert not np.any(repaired.recovered_pixels[-18:])
    assert np.count_nonzero(repaired.recovered_pixels) < 0.01 * np.count_nonzero(control.binary_mask)
    for x, y in [(319, 338), (888, 326), (1471, 337)]:
        assert np.any(repaired.binary_mask[y-6:y+7, x-6:x+7])


@pytest.mark.parametrize("scale", (1, 2))
def test_ridge_completion_requires_observed_pixels_in_the_gap(scale):
    service = HarnessSegmentationService()
    h, w = 300 * scale, 480 * scale
    mask = np.zeros((h, w), np.uint8)
    y = 145 * scale
    cv2.line(mask, (40 * scale, y), (165 * scale, y), 255, 2 * scale)
    cv2.line(mask, (225 * scale, y), (390 * scale, y), 255, 2 * scale)

    observed = np.full_like(mask, 226)
    observed[mask != 0] = 50
    # The interruption in the strong mask still has a real, weak bilateral ridge.
    cv2.line(observed, (165 * scale, y), (225 * scale, y), 199, max(1, scale))
    traced = service._recover_visible_ridges(mask, observed, min(h, w) / 500)
    assert np.any(traced[y, 190 * scale:210 * scale])

    missing = observed.copy()
    missing[:, 185 * scale:210 * scale] = 226
    assert np.array_equal(service._recover_visible_ridges(mask, missing, min(h, w) / 500), mask)


def test_compact_node_absorbs_internal_branches_and_preserves_disconnected_wire():
    mask = np.zeros((200, 260), np.uint8)
    compact = np.zeros_like(mask)
    compact[76:105, 102:140] = 255
    mask[compact > 0] = 255
    cv2.line(mask, (25, 90), (125, 90), 255, 7)
    cv2.line(mask, (158, 90), (230, 90), 255, 7)
    raw = np.zeros_like(mask)
    cv2.line(raw, (25, 90), (130, 90), 255, 1)
    cv2.line(raw, (115, 80), (115, 101), 255, 1)
    cv2.line(raw, (158, 90), (230, 90), 255, 1)
    result = HarnessGraphService().analyse(mask, computational_skeleton=raw, compact_components=compact)
    assert result.connected_components == 2
    assert len([node for node in result.nodes if node.node_type == "COMPONENT_CANDIDATE"]) == 1
    assert not result.junctions
    assert len(result.branches) == 2
    nodes = {item.node_id: item for item in result.nodes}
    for branch in result.branches:
        assert nodes[branch.source_node_id].capture_component == nodes[branch.target_node_id].capture_component
        assert all(raw[y, x] for x, y in branch.points)
        assert all(max(abs(x - u), abs(y - v)) == 1 for (x, y), (u, v) in zip(branch.points, branch.points[1:]))


def test_registration_rejects_local_consensus_and_recovers_distributed_warp():
    service = GoldenInspectionService()
    board = read(BOARD)
    jpeg = read(JPEG)
    result = service.register_images(board, jpeg, (1800, 560))
    assert result.matrix is None and result.inlier_fraction == 0
    assert any("cover the board" in reason for attempt in result.attempts for reason in attempt["reasons"])

    transform = np.float32([[1, .018, 6], [.004, 1, 8], [.000003, -.000025, 1]])
    warped = cv2.warpPerspective(board, transform, (1800, 560))
    result = service.register_images(board, warped, (1800, 560))
    assert result.matrix is not None
    assert result.attempts[-1]["holdout_inliers"] >= 5
    control = np.float32([[[160, 95], [910, 220], [1530, 432]]])
    expected = cv2.perspectiveTransform(control, transform)
    detected = cv2.perspectiveTransform(control, result.matrix)
    assert np.max(np.linalg.norm(expected - detected, axis=2)) < 3


def test_localized_exact_correspondences_never_authorize_projection():
    service = GoldenInspectionService()
    matches = [((x, y), (x + 2, y + 5)) for x in range(100, 300, 24) for y in range(80, 180, 20)]
    result, diagnostics = service._validate_alignment(matches, (560, 1800), (560, 1800))
    assert result is None
    assert any("cover the board" in reason for reason in diagnostics["reasons"])


def test_accuracy_scorer_ignores_uncertain_pixels_and_refuses_unreviewed_raster():
    from scripts.score_cv_annotations import score_masks

    labels = np.array([[255, 255, 0], [0, 128, 0]], dtype=np.uint8)
    prediction = np.array([[255, 0, 255], [0, 255, 0]], dtype=np.uint8)
    thin = np.array([[255, 0, 0], [0, 0, 0]], dtype=np.uint8)
    result = score_masks(labels, prediction, thin)
    assert result["iou"] == pytest.approx(1 / 3)
    assert result["dice"] == .5
    assert result["thin_wire_recall"] == 1
    assert result["ignored_pixels"] == 1
    with pytest.raises(ValueError, match="definite foreground"):
        score_masks(np.full_like(labels, 128), prediction, None)


def test_topology_scorer_uses_one_to_one_association():
    from scripts.score_cv_annotations import score_graph

    label = np.zeros((12, 12), dtype=np.uint8)
    reviewed = {
        "endpoints": [{"id": "A", "x": 2, "y": 4}, {"id": "B", "x": 9, "y": 4}],
        "junction_candidates": [], "component_candidates": [], "visual_crossings": [],
        "branch_connections": [{"start": "A", "end": "B"}],
    }
    predicted = {
        "nodes": [
            {"id": "t1", "type": "END_TERMINAL", "x": 2, "y": 4},
            {"id": "t2", "type": "END_TERMINAL", "x": 9, "y": 5},
            {"id": "t3", "type": "END_TERMINAL", "x": 2, "y": 5},
        ],
        "branches": [{"start": "t1", "end": "t2"}, {"start": "t1", "end": "t3"}],
    }
    result = score_graph(label, reviewed, predicted, 2)
    assert result["nodes"]["END_TERMINAL"] == {
        "matched": 2, "missed": 0, "false": 1, "median_localization_error_px": .5,
    }
    assert result["matched_branches"] == result["false_branches"] == 1
    assert result["missed_branches"] == 0
    assert result["visual_connectivity_accuracy"] == 1
