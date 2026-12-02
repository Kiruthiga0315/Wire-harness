import json
from uuid import uuid4

import cv2
from fastapi.testclient import TestClient
import numpy as np
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.routes import reference_revisions, rules
from app.core.database import Base, get_db
from app.main import app
from app.schemas.board_registration import BoardRegistrationConfig
from app.services.active_image_service import ActiveImageService
from app.services.golden_inspection_service import GoldenInspectionService, measure_wire_probe
from scripts.capture_phase4_evidence import WARP, digest, fixture, manual_layout, png, synthetic_board


@pytest.mark.parametrize("dictionary", ("DICT_4X4_50", "DICT_APRILTAG_36h11"))
def test_distributed_marker_registration_and_checkpoint_projection(dictionary):
    service = GoldenInspectionService()
    reference, raw, frame, layout, config = fixture(dictionary)
    registration = service.register_images(reference, frame, (960, 600), layout=layout)
    assert registration.method == "fiducial"
    assert registration.attempts[-1]["holdout_inliers"] == 8
    points = np.float32([[[420, 270], [640, 390]]])
    actual = cv2.perspectiveTransform(points, registration.matrix)
    expected = cv2.perspectiveTransform(points, WARP)
    assert np.max(np.linalg.norm(actual - expected, axis=2)) < 1.5

    sha = digest(png(frame))
    result = service.inspect_image(frame, config=config, reference_bytes=raw, capture_sha256=sha)
    width, presence, unsupported = result.results
    assert width.pixel_observation["units"] == "px" and 6 <= width.pixel_observation["value"] <= 12
    assert width.pixel_observation["measurement_uncertainty_px"] is None
    assert width.detected_value is None
    assert presence.pixel_observation["value"] is True
    assert unsupported.expected_value == 85 and unsupported.detected_value is None
    assert unsupported.pixel_observation is None
    assert width.projection["calibration_status"] == "UNVERIFIED_DRAFT"
    transform = result.topology_summary["transformation"]
    assert width.projection["transform_id"] == transform["transform_id"]
    assert transform["workpiece_sha256"] == sha
    assert result.topology_summary["projection_rejections"][0]["checkpoint_id"] == "OUTSIDE-CONTROLS"


@pytest.mark.parametrize("damage,missing,unexpected", [({"omit_id": 4}, [4], []), ({"replace_id": 4}, [4], [49])])
def test_incomplete_or_incorrect_marker_layout_has_no_fallback(damage, missing, unexpected):
    reference, raw, _, layout, config = fixture()
    service = GoldenInspectionService()
    workpiece = synthetic_board(**damage)
    result = service.inspect_image(workpiece, config=config, reference_bytes=raw)
    assert not result.results and not result.marked_image_data_url and not result.topology_summary["transformation"]
    attempt = result.topology_summary["registration_diagnostics"]["attempts"][0]
    assert attempt["missing_workpiece_markers"] == missing and attempt["unexpected_workpiece_markers"] == unexpected


def test_degenerate_marker_geometry_and_wrong_board_are_rejected():
    reference, _, frame, layout, _ = fixture()
    service = GoldenInspectionService()
    bad = layout.model_dump(mode="json")
    bad["markers"][0]["corners"] = [[2, 2], [3, 3], [4, 4], [5, 5]]
    with pytest.raises(ValueError, match="nondegenerate"):
        BoardRegistrationConfig.model_validate(bad)
    raw_hash = digest(png(frame))
    _, capture = manual_layout(layout.reference_sha256, raw_hash)
    capture = capture.model_copy(update={"board_id": "OTHER-BOARD", "landmarks": {}})
    result = service.register_images(reference, frame, (960, 600), layout=layout, capture=capture, capture_sha256=raw_hash)
    assert result.matrix is None and "board identity" in result.attempts[-1]["reasons"][0]


def test_manual_layout_holds_on_bad_check_or_stale_capture_and_preserves_calibration_mismatch():
    reference, raw, frame, _, config = fixture()
    service = GoldenInspectionService()
    sha = digest(png(frame))
    layout, capture = manual_layout(digest(raw), sha)
    config["board_registration"] = layout.model_dump(mode="json")
    capture = capture.model_copy(update={"calibration_id": "DIFFERENT-CALIBRATION"})
    result = service.inspect_image(frame, config=config, reference_bytes=raw,
                                   capture_registration=capture, capture_sha256=sha, capture_actor="reviewer")
    assert result.topology_summary["calibration"]["status"] == "IDENTITY_MISMATCH"
    assert not result.topology_summary["calibration"]["metric_conversion_applied"]
    assert result.results[0].pixel_observation["units"] == "px"
    assert result.pixels_per_mm == 0
    assert service.register_images(reference, frame, (960, 600), layout=layout,
                                   capture=capture, capture_sha256="0" * 64).matrix is None
    bad = capture.model_copy(update={"landmarks": {**capture.landmarks, "L6": (310, 350)}})
    assert service.register_images(reference, frame, (960, 600), layout=layout,
                                   capture=bad, capture_sha256=sha).matrix is None


def test_recovered_line_and_ambiguous_silhouette_cannot_measure_wire_width():
    mask = np.zeros((80, 80), np.uint8)
    mask[35:44, 10:71] = 255
    probe = np.float32([[40, 20], [40, 60]])
    assert measure_wire_probe("wire_width_px", probe, mask, None)["value"] == 9
    recovered = np.zeros_like(mask)
    recovered[39, 39:42] = 255
    assert measure_wire_probe("wire_width_px", probe, mask, recovered) is None
    mask[25:29, 10:71] = 255
    assert measure_wire_probe("wire_width_px", probe, mask, None) is None


def test_authorized_manual_inspection_persists_exact_observation_and_report(monkeypatch, tmp_path):
    monkeypatch.setenv("OPERATING_MODE", "ENGINEERING")
    monkeypatch.setenv("REFERENCE_EDITOR_TOKEN", "test-editor")
    monkeypatch.setenv("REFERENCE_EDITOR_ID", "synthetic-author")
    engine = create_engine(f"sqlite:///{tmp_path / 'inspection.db'}")
    Base.metadata.create_all(engine)

    def database():
        with Session(engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    reference, raw, frame, _, config = fixture()
    workpiece = png(frame)
    layout, capture = manual_layout(digest(raw), digest(workpiece))
    service = ActiveImageService()
    monkeypatch.setattr(service, "_persist_cache", lambda *_: None)
    service.set_uploaded_image(raw, filename="synthetic.png", content_type="image/png")
    monkeypatch.setattr(reference_revisions, "active_image_service", service)
    draft = {
        "product": "Synthetic", "part_number": "SYNTHETIC", "drawing_revision": "D1", "reference_revision": "R1",
        "image_sha256": digest(raw), "tolerance_source": "Synthetic pixel probe", "board_registration": layout.model_dump(mode="json"),
        "checkpoints": [{
            "checkpoint_id": "WIDTH", "reference_x": 440, "reference_y": 300,
            "specification": {"wire_probe": config["checkpoints"][0]["wire_probe"]},
        }],
    }
    headers = {"Authorization": "Bearer test-editor"}
    with TestClient(app) as client:
        preview = client.post("/api/reference-revisions/preview", json=draft, headers=headers)
        assert preview.status_code == 200, preview.text
        assert client.post("/api/reference-revisions", headers=headers,
                           json={**draft, "preview_sha256": preview.json()["preview_sha256"]}).status_code == 201
        form = dict(registry_product="Synthetic", registry_part="SYNTHETIC", registry_drawing="D1",
                    registry_revision="R1", job_id=str(uuid4()), capture_registration_json=capture.model_dump_json())
        files = {"file": ("workpiece.png", workpiece, "image/png")}
        assert client.post("/api/rules/evaluate/upload", data=form, files=files).status_code == 403
        response = client.post("/api/rules/evaluate/upload", data=form, files=files, headers=headers)
        assert response.status_code == 200, response.text
        saved = response.json()
        evidence = saved["checkpoint_evidence"]
        assert evidence["capture_registration_actor"] == "synthetic-author"
        assert evidence["observations"][0]["pixel_observation"]["units"] == "px"
        assert evidence["observations"][0]["status"] == "OBSERVED"
        assert saved["verdict"] == "HOLD" and not saved["production_release_eligible"]

        def fail_on_recompute(*args, **kwargs):
            pytest.fail("Saved evidence must not be recomputed")

        monkeypatch.setattr(rules.rule_engine, "evaluate_image", fail_on_recompute)
        saved_id = saved["verdict_id"]
        assert client.get(f"/api/reports/verdict/{saved_id}.json").json() == saved
        assert client.post("/api/rules/evaluate/upload", data=form, files=files, headers=headers).json() == saved
        altered = json.loads(form["capture_registration_json"])
        altered["landmarks"]["L0"] = [100, 100]
        assert client.post("/api/rules/evaluate/upload", data={**form, "capture_registration_json": json.dumps(altered)},
                           files=files, headers=headers).status_code == 409
    engine.dispose()


def test_engineering_previews_preserve_native_masks_and_detection_identity():
    import base64

    from app.api.routes.engineering import _get_feature_cache_key
    from app.schemas.feature_extraction import FeatureExtractionRequest
    from app.services.feature_extraction_service import FeatureExtractionService

    image = np.full((380, 600, 3), 245, np.uint8)
    cv2.line(image, (50, 190), (540, 190), (12, 12, 12), 9)
    engine = FeatureExtractionService()
    config = FeatureExtractionRequest(preview_max_edge=300, include_evidence_masks=True)
    preview = engine.extract_features(image, config=config)
    native = engine.extract_features(image)
    assert preview.mask_sha256 == native.mask_sha256
    assert preview.skeleton_features == native.skeleton_features
    assert _get_feature_cache_key(image, config) != _get_feature_cache_key(image, FeatureExtractionRequest())

    def decode(value):
        return cv2.imdecode(np.frombuffer(base64.b64decode(value.split(",", 1)[1]), np.uint8), cv2.IMREAD_UNCHANGED)

    assert decode(preview.visualizations.skeleton_visualization).shape[:2] == (190, 300)
    for layer in ("binary_mask", "raw_skeleton", "computational_skeleton", "directly_segmented_foreground", "recovered_ridges"):
        assert decode(getattr(preview.visualizations, layer)).shape == image.shape[:2]
    assert not np.any(decode(preview.visualizations.recovered_ridges))
