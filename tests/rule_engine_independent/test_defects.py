"""Failing regression checks for observed software defects.

The trusted fixture exercises disposition without activating a station provider.
"""

import pytest

from app.services.rules.families.msil import evaluate_dimension
from app.services.rules.loader import RulePackLoader, RulePackValidationError
from conftest import observation


def test_required_dimension_cannot_be_excluded_by_evaluator(engine, context, monkeypatch):
    original = engine.registry.get("msil_tolerances")

    def evaluator(ctx, pack):
        rows = original(ctx, pack)
        rows[0].status = "NOT_APPLICABLE"
        return rows

    context.observations.pop("MSIL-TOL-D0")
    monkeypatch.setitem(engine.registry._evaluators, "msil_tolerances", evaluator)
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "HOLD", verdict.reasons


def test_invalid_calibration_cannot_contribute_to_accept(engine, context):
    # Calibration arrives from a mutable adapter after the context is constructed.
    context.vision.pixels_per_mm = float("inf")
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "HOLD", verdict.reasons


def test_override_overflow_cannot_produce_pass(engine, context):
    from app.services.rules.specification import DrawingTolerance

    dim = context.specification.dimensions[0]
    dim.nominal_mm = 1e308
    dim.override = DrawingTolerance(approved=True, part_no="SYNTH", drawing_revision="R1",
        checkpoint_id="D0", nominal_mm=1e308, positive_mm=1e308, negative_mm=0,
        source="synthetic drawing")
    context.observations["MSIL-TOL-D0"] = observation(1e308)
    row = evaluate_dimension(context, engine.loader.get_pack("msil_tolerances"), dim)
    assert row.status == "REVIEW", row.dimension


def test_huge_integer_yields_safe_rule_result(dimension_case):
    assert dimension_case("main_trunk", 350, 10**400).status == "NOT_EVALUATED"


def test_duplicate_rule_pack_keys_rejected(tmp_path):
    (tmp_path / "msil_tolerances.yaml").write_text(
        "version: first\nversion: second\nnominal_classes: []\nsubject_column_mapping: {}\n"
    )
    with pytest.raises(RulePackValidationError):
        RulePackLoader(tmp_path).get_pack("msil_tolerances")


def test_visual_clamp_cannot_use_ocr_as_physical_evidence(engine, context):
    check = next(c for c in context.specification.visual_checks
                 if "CLAMP" in c.rule_id and c.rule_id in context.observations)
    context.observations[check.rule_id] = observation(True, source="ocr")
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "HOLD", verdict.reasons


def test_frm19_required_item_cannot_be_downgraded(engine, context, monkeypatch):
    from copy import deepcopy

    get_pack = engine.loader.get_pack
    pack = deepcopy(get_pack("final_assembly_frm19"))
    check = next(item for item in pack["check_items"] if item.get("mandatory", True))
    check["mandatory"] = False
    context.operator.check_sheet.checks.pop(check["id"])
    monkeypatch.setattr(engine.loader, "get_pack",
        lambda name: pack if name == "final_assembly_frm19" else get_pack(name))
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "HOLD", verdict.reasons


def test_frm19_unverified_ocr_disagreement_cannot_authorize_reject(engine, context):
    context.specification.reject_on_failure = ["FRM19-PART-MATCH"]
    context.vision.sticker_data = {"text": "unverified OCR token"}
    verdict = engine.evaluate_context(context)
    assert verdict.verdict != "REJECT", verdict.reasons
