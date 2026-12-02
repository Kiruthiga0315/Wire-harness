"""Independent cases from the MSIL and WI79 photographs and local label fixtures."""
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.services.rules.families.msil import evaluate_dimension
from app.services.sticker_inspection_service import StickerInspectionService
from test_factory_requirements import PACK, ctx, measure  # noqa: F401


@pytest.mark.parametrize(
    "actual,general,unresolved,confirmed",
    [
        (54, "FAIL", "FAIL", "FAIL"),
        (55, "PASS", "REVIEW", "FAIL"),
        (56, "PASS", "REVIEW", "FAIL"),
        (59.9, "PASS", "REVIEW", "FAIL"),
        (60, "PASS", "PASS", "PASS"),
        (65, "PASS", "PASS", "PASS"),
        (65.1, "FAIL", "FAIL", "FAIL"),
    ],
)
def test_wi79_photograph_example(ctx, actual, general, unresolved, confirmed):
    dimension = ctx.specification.dimensions[0]
    dimension.nominal_mm = 60
    dimension.subject = "Protector to Clip"
    for policy, expected in (
        ("general_applies", general),
        ("unresolved", unresolved),
        ("no_negative", confirmed),
    ):
        dimension.wi79_policy = policy
        dimension.wi79_approval = "Synthetic policy resolution"
        assert measure(ctx, actual).status == expected


@pytest.mark.parametrize("subject", ["branch_wire", "single_wire"])
def test_one_tenth_millimetre_short(ctx, subject):
    ctx.specification.dimensions[0].subject = subject
    assert measure(ctx, 349.9).status == "FAIL"


@pytest.mark.parametrize(
    "subject,actual,uncertainty,status",
    [
        ("main_trunk", 5075.499, 0, "PASS"),
        ("main_trunk", 5075.501, 0, "FAIL"),
        ("main_trunk", 5075.499, 0.002, "REVIEW"),
        ("main_trunk", 4925.501, 0.002, "REVIEW"),
        ("branch_wire", 5000.5, 0, "REVIEW"),
        ("single_wire", 5000.5, 0, "REVIEW"),
        ("clamp_to_clamp", 5000.5, 0, "REVIEW"),
    ],
)
def test_fraction_above_last_band(ctx, subject, actual, uncertainty, status):
    dimension = ctx.specification.dimensions[0]
    dimension.nominal_mm, dimension.subject = 5000.5, subject
    assert measure(ctx, actual, uncertainty).status == status


def test_ocr_token_is_not_dimensional_evidence(ctx):
    measure(ctx, 350)
    ctx.observations["MSIL-TOL-C"].source = "ocr"
    row = evaluate_dimension(ctx, PACK, ctx.specification.dimensions[0])
    assert row.status == "NOT_EVALUATED"


def test_real_data_matrix_and_blank_label():
    zxingcpp = pytest.importorskip("zxingcpp")
    service = StickerInspectionService()
    closeup = Path(__file__).resolve().parents[1] / "data" / "reference_sticker_closeup.jpg"
    if not closeup.is_file():
        pytest.skip("Optional real Data Matrix close-up not distributed")
    image = cv2.imread(str(closeup))
    assert image is not None
    decoded, = zxingcpp.read_barcodes(image)
    assert decoded.format == zxingcpp.BarcodeFormat.DataMatrix
    label = service.inspect(image)
    assert label.present and label.fields.barcode_payload == decoded.text
    assert label.confidence is None
    blank = service.inspect(np.full((200, 200, 3), 127, dtype=np.uint8))
    assert not blank.present and blank.fields.barcode_payload is None
    assert blank.confidence is None
