import copy
import cv2
import numpy as np
import pytest

from app.services.golden_reference_service import golden_reference_service
from app.services.golden_inspection_service import golden_inspection_service


def test_golden_reference_configuration_and_unconfirmed():
    """Verify configuration loads cleanly with valid 34 specification checkpoints."""
    config = golden_reference_service.get_configuration()
    checkpoints = config.get("checkpoints", [])
    
    assert len(checkpoints) >= 34, f"Expected at least 34 checkpoints, found {len(checkpoints)}"
    assert config.get("image_width") == 1800
    assert config.get("image_height") == 560
    
    # Check that confirmed checkpoints have valid parameters
    for cp in checkpoints[:10]:
        assert cp["checkpoint_id"].startswith("CP-")
        assert cp["status"] in ("CONFIRMED", "NEEDS_CONFIRMATION")
        assert cp["reference_x"] >= 0 and cp["reference_y"] >= 0


def test_golden_image_baseline_self_inspection():
    """Test golden reference image against itself as a baseline."""
    golden_img = cv2.imread(str(golden_reference_service.golden_image_path))
    assert golden_img is not None, "Golden reference image could not be read"
    
    result = golden_inspection_service.inspect_image(golden_img)
    
    assert result.total_checkpoints == len(golden_reference_service.get_configuration()["checkpoints"])
    assert result.alignment_confidence >= 0.90
    assert result.passed_count == 0
    assert result.overall_status in ("REVIEW", "PASS")
    assert result.marked_image_data_url.startswith("data:image/png;base64,")


def test_nominal_change_cannot_generate_a_measurement():
    """A nominal change supplies no evidence about the captured part."""
    golden_img = cv2.imread(str(golden_reference_service.golden_image_path))
    assert golden_img is not None
    
    config = golden_reference_service.get_inspection_configuration()
    config["checkpoints"][0]["expected_value"] = 999.0
    result = golden_inspection_service.inspect_image(golden_img, config=config)
    assert result.results[0].expected_value == 999.0
    assert result.results[0].detected_value is None
    assert result.results[0].status == "REVIEW"


def test_missing_component_detection():
    blank = np.full((1024,459,3),250,dtype=np.uint8)
    result = golden_inspection_service.inspect_image(blank)
    assert result.overall_status == "REVIEW"
    assert result.failed_count == result.passed_count == 0
    assert all(r.detected_value is None for r in result.results)


def test_report_export_format():
    """Test CSV export contains correct headers and valid values."""
    csv_text = golden_reference_service.export_csv()
    lines = csv_text.strip().split("\n")
    headers = [h.strip() for h in lines[0].split(",")]
    
    required_cols = [
        "checkpoint_id", "type", "terminal_id", "node_id", "branch_id",
        "measurement_type", "expected_value", "unit", "tolerance", "confidence", "status"
    ]
    for col in required_cols:
        assert col in headers, f"Missing required column {col} in CSV export"
    
    assert len(lines) >= 35, f"Expected at least 34 data rows in CSV, got {len(lines)-1}"
