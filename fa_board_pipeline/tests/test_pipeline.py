import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from pipeline import Pipeline, Reject  # noqa: E402


@pytest.fixture(scope="module")
def pipe():
    required = ("alignment.json", "outline.json", "golden.png", "harness_mask.png")
    if not all((ROOT / "golden" / name).is_file() for name in required):
        pytest.skip("Optional offline fixture bundle not distributed")
    return Pipeline()


def test_reference_image_runs(pipe, tmp_path):
    rep = pipe.run(ROOT / "golden" / "golden.png", tmp_path)
    assert rep["coverage"] > 0.95
    assert list(tmp_path.rglob("2_highlight.png"))


def test_blank_image_is_rejected(pipe, tmp_path):
    path = tmp_path / "blank.png"
    cv2.imwrite(str(path), np.full((800, 1200, 3), 128, np.uint8))
    with pytest.raises(Reject):
        pipe.run(path, tmp_path)
