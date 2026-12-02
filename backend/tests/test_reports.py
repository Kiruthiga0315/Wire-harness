import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.mark.parametrize("suffix", ["", "/export.csv", "/export.pdf"])
def test_retired_demo_exports_cannot_rerun_synthetic_inspection(suffix):
    response = TestClient(app).get(f"/api/reports/demo{suffix}")
    assert response.status_code == 410
    assert response.json()["production_release_eligible"] is False
