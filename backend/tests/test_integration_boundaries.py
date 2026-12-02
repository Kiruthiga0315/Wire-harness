import hashlib

import cv2
import numpy as np
from fastapi.testclient import TestClient

from app.api.routes.engineering import _get_feature_cache_key
from app.main import app
from app.schemas.feature_extraction import FeatureExtractionRequest
from app.services.active_image_service import ActiveImageService
from app.services.golden_reference_service import GoldenReferenceService


def test_production_fails_closed_and_demo_routes_require_demo(monkeypatch):
    client = TestClient(app)
    for mode, code in (("PRODUCTION", 503), ("ENGINEERING", 403)):
        monkeypatch.setenv("OPERATING_MODE", mode)
        response = client.post("/api/inspections/demo/process")
        assert response.status_code == code
        assert response.json()["production_release_eligible"] is False
        assert response.headers["X-Operating-Mode"] == mode
        assert client.get("/api/health").json()["camera_mode"] == "UNAVAILABLE"
    monkeypatch.setenv("OPERATING_MODE", "PRODUCTION")
    assert client.post("/api/rules/evaluate", json={}).status_code == 503


def test_full_image_and_every_feature_setting_change_cache_key():
    image = np.zeros((300, 300, 3), dtype=np.uint8)
    defaults = FeatureExtractionRequest()
    key = _get_feature_cache_key(image, defaults)
    changed = image.copy()
    changed[-1, -1] = 255
    assert _get_feature_cache_key(changed, defaults) != key
    for field, value in {
        "canny_low_threshold": 51, "canny_high_threshold": 151, "min_contour_area": 31,
        "curvature_window": 9, "generate_visualizations": False,
    }.items():
        assert _get_feature_cache_key(image, defaults.model_copy(update={field: value})) != key


def test_analysis_rejects_stale_hash_and_preserves_partial_diagnostics(monkeypatch):
    from app.api.routes import engineering, images

    monkeypatch.setenv("OPERATING_MODE", "ENGINEERING")
    service = ActiveImageService()
    monkeypatch.setattr(service, "_persist_cache", lambda record: None)
    monkeypatch.setattr(engineering, "active_image_service", service)
    monkeypatch.setattr(images, "active_image_service", service)
    client = TestClient(app)
    wire = np.full((240, 500, 3), 245, dtype=np.uint8)
    cv2.line(wire, (40, 120), (440, 120), (15, 15, 15), 8)
    blank = np.full_like(wire, 245)
    path = "/api/engineering/feature-extraction"

    def upload(image):
        raw = cv2.imencode(".png", image)[1].tobytes()
        response = client.post("/api/test-images/active", files={"file": ("workpiece.png", raw, "image/png")})
        assert response.status_code == 200
        assert response.json()["image_sha256"] == hashlib.sha256(raw).hexdigest()
        return response.json()["image_sha256"]

    first = upload(wire)
    result = client.post(path, params={"expected_image_sha256": first}).json()
    assert result["skeleton_features"]["skeleton_pixel_count"] > 0
    second = upload(blank)
    assert first != second
    assert client.post(path, params={"expected_image_sha256": first}).status_code == 409
    empty = client.post(path, params={"expected_image_sha256": second}).json()
    assert empty["analysis_id"] != result["analysis_id"]
    assert empty["processing_state"] == "FAILED"
    assert empty["visualizations"]["preprocessed_image"]
    assert empty["skeleton_features"]["skeleton_pixel_count"] == 0
    assert empty["production_release_eligible"] is False


def test_missing_and_corrupt_reference_do_not_create_baseline(tmp_path):
    import pytest

    service = GoldenReferenceService(tmp_path)
    with pytest.raises(FileNotFoundError):
        service.get_configuration()
    service.json_path.write_text("{broken")
    with pytest.raises(ValueError):
        service.get_configuration()
    assert service.json_path.read_text() == "{broken"


def test_reference_creation_requires_matching_preview_and_persists_immutable_bytes(monkeypatch, tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.api.routes import reference_revisions
    from app.core.database import Base, get_db

    monkeypatch.setenv("OPERATING_MODE", "ENGINEERING")
    monkeypatch.setenv("REFERENCE_EDITOR_TOKEN", "test-only")
    monkeypatch.setenv("REFERENCE_EDITOR_ID", "validation-editor")
    service = ActiveImageService()
    monkeypatch.setattr(service, "_persist_cache", lambda record: None)
    monkeypatch.setattr(reference_revisions, "active_image_service", service)
    raw = cv2.imencode(".png", np.full((300, 500, 3), 245, dtype=np.uint8))[1].tobytes()
    service.set_uploaded_image(raw, filename="engineering.png", content_type="image/png")
    engine = create_engine(f"sqlite:///{tmp_path / 'references.db'}")
    Base.metadata.create_all(engine)

    def database():
        with Session(engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-only"}
    draft = {
        "product": "Harness", "part_number": "P1", "drawing_revision": "D1",
        "reference_revision": "R1", "image_sha256": hashlib.sha256(raw).hexdigest(),
        "tolerance_source": "drawing D1", "checkpoints": [
            {"checkpoint_id": "CP1", "reference_x": 20, "reference_y": 25, "specification": {}},
        ],
    }
    url = "/api/reference-revisions"
    assert client.post(f"{url}/preview", json=draft).status_code == 403
    preview = client.post(f"{url}/preview", headers=headers, json=draft)
    assert preview.status_code == 200
    create = {**draft, "preview_sha256": preview.json()["preview_sha256"]}
    assert client.post(url, headers=headers, json={**create, "tolerance_source": "Other"}).status_code == 409
    assert client.post(url, headers=headers, json=create).status_code == 201
    assert client.post(url, headers=headers, json=create).status_code == 409
    read = client.get(f"{url}/Harness/P1/D1/R1", headers=headers).json()
    assert read["configuration"]["image_sha256"] == draft["image_sha256"]
    assert read["approval_state"] == "PENDING_APPROVAL"
    assert read["production_release_eligible"] is False

def test_registry_inspection_is_idempotent_and_reports_read_the_saved_evidence(monkeypatch, tmp_path):
    from uuid import uuid4

    from sqlalchemy import create_engine, func, select
    from sqlalchemy.orm import Session

    from app.api.routes import reference_revisions, rules
    from app.core.database import Base, get_db
    from app.models.rule_verdict import RuleVerdictRecord
    from app.services.reference_registry import ReferenceRevision

    monkeypatch.setenv("OPERATING_MODE", "ENGINEERING")
    monkeypatch.setenv("REFERENCE_EDITOR_TOKEN", "test-only")
    monkeypatch.setenv("REFERENCE_EDITOR_ID", "validation-editor")
    engine = create_engine(f"sqlite:///{tmp_path / 'registry-inspection.db'}")
    Base.metadata.create_all(engine)

    def database():
        with Session(engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    service = ActiveImageService()
    monkeypatch.setattr(service, "_persist_cache", lambda record: None)
    monkeypatch.setattr(reference_revisions, "active_image_service", service)

    image = np.full((260, 530, 3), 240, np.uint8)
    cv2.line(image, (50, 130), (470, 130), (20, 20, 20), 9)
    raw = cv2.imencode(".png", image)[1].tobytes()
    service.set_uploaded_image(raw, filename="reference.png", content_type="image/png")
    draft = {
        "product": "Harness", "part_number": "YH200502", "drawing_revision": "D1",
        "reference_revision": "R1", "image_sha256": hashlib.sha256(raw).hexdigest(),
        "tolerance_source": "drawing D1", "checkpoints": [
            {"checkpoint_id": "CP1", "reference_x": 130, "reference_y": 130,
             "specification": {"expected_value": 30, "unit": "mm"}},
        ],
    }
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-only"}
    path = "/api/reference-revisions"
    preview = client.post(path + "/preview", json=draft, headers=headers)
    assert preview.status_code == 200
    assert client.post(path, json={**draft, "preview_sha256": preview.json()["preview_sha256"]}, headers=headers).status_code == 201
    assert client.get(path).json()[0]["reference_revision"] == "R1"
    assert client.get(path + "/Harness/YH200502/D1/R1/image").content == raw
    params = {
        "registry_product": "Harness", "registry_part": "YH200502", "registry_drawing": "D1",
        "registry_revision": "R1", "job_id": str(uuid4()),
    }

    def inspect(content, fields=params):
        return client.post("/api/rules/evaluate/upload", data=fields, files={"file": ("workpiece.png", content, "image/png")})

    result = inspect(raw)
    assert result.status_code == 200, result.text
    verdict = result.json()
    assert verdict["verdict"] == "HOLD"
    assert verdict["production_release_eligible"] is False
    assert verdict["persistence_status"] == "saved"
    assert verdict["checkpoint_evidence"]["registration"] == "registered"
    observation = verdict["checkpoint_evidence"]["observations"][0]
    assert observation["expected_value"] == 30
    assert observation["detected_value"] is None
    assert observation["status"] == "NOT_EVALUATED"
    assert observation["foreground_pixels"] > 0

    blank = cv2.imencode(".png", np.full_like(image, 240))[1].tobytes()
    assert inspect(blank).status_code == 409
    blank_result = inspect(blank, {**params, "job_id": str(uuid4())}).json()
    assert blank_result["verdict"] == "HOLD"
    assert blank_result["checkpoint_evidence"]["observations"] == []
    assert blank_result["checkpoint_evidence"]["mask_occupied_percentage"] is None

    def unexpected_evaluation(*args, **kwargs):
        raise AssertionError("Saved job/report must never rerun the engine")

    monkeypatch.setattr(rules.rule_engine, "evaluate_image", unexpected_evaluation)
    assert inspect(raw).json() == verdict
    assert client.get(f"/api/reports/verdict/{verdict['verdict_id']}.json").json() == verdict
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(RuleVerdictRecord)) == 2
        assert db.scalar(select(func.count()).select_from(ReferenceRevision)) == 1
        assert db.get(ReferenceRevision, ("Harness", "YH200502", "D1", "R1")).image_bytes == raw
    engine.dispose()


def test_analysis_layer_identity_and_skeleton_rendering():
    import base64

    from app.services.feature_extraction_service import FeatureExtractionService

    image = np.full((500, 260, 3), 235, dtype=np.uint8)
    cv2.line(image, (120, 50), (120, 450), (20, 35, 45), 12)
    result = FeatureExtractionService().extract_features(image)

    def load(url, flag):
        return cv2.imdecode(np.frombuffer(base64.b64decode(url.split(",", 1)[1]), np.uint8), flag)

    visualizations = result.visualizations
    mask = load(visualizations.binary_mask, cv2.IMREAD_GRAYSCALE)
    raw = load(visualizations.computational_skeleton, cv2.IMREAD_GRAYSCALE)
    display = load(visualizations.skeleton_visualization, cv2.IMREAD_COLOR)
    isolate = load(visualizations.isolated_harness, cv2.IMREAD_COLOR)
    assert result.rotation_applied_deg == 90
    assert result.mask_sha256 == hashlib.sha256(b"260x500:" + mask.tobytes()).hexdigest()
    assert set(np.unique(raw)) == {0, 255}
    assert result.skeleton_features.skeleton_pixel_count == np.count_nonzero(raw)
    assert np.count_nonzero(display[:, :, 2] > 200) > np.count_nonzero(raw)
    assert not np.any((raw > 0) & (mask == 0))
    rotated = cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)
    assert np.array_equal(isolate[mask > 0], rotated[mask > 0])
    assert np.all(isolate[mask == 0] == 255)
