"""Regression coverage for acceptance boundaries and installed configuration integrity."""

from copy import deepcopy

import pytest
import yaml

from app.services.rules.engine import RuleEngine
from app.services.rules.families.msil import evaluate_dimension
from app.services.rules.families.ptdb import evaluate_ptdb_regression
from app.services.rules.loader import RulePackLoader, RulePackValidationError
from app.services.rules.validation import valid_number
from conftest import observation


def result(verdict, rule_id):
    return next(row for row in verdict.rule_results if row.rule_id == rule_id)


@pytest.mark.parametrize("fault", ["missing", "missing-result", "duplicate", "excluded", "optional", "unsupported"])
def test_inventory_msil_faults(engine, context, monkeypatch, fault):
    family = "msil_tolerances"
    original = engine.registry.get(family)

    def evaluator(ctx, pack):
        rows = original(ctx, pack)
        if fault == "missing-result":
            return rows[1:]
        if fault == "duplicate":
            return rows + rows[:1]
        if fault == "excluded":
            rows[0].status = "NOT_APPLICABLE"
        if fault == "optional":
            rows[0].mandatory = False
        return rows

    if fault == "missing":
        context.observations.pop("MSIL-TOL-D0")
    monkeypatch.setitem(engine.registry._evaluators, family,
                        None if fault == "unsupported" else evaluator)
    assert engine.evaluate_context(context).verdict == "HOLD"


@pytest.mark.parametrize("fault", [None, "part", "revision", "conflict"])
def test_scoped_visual_exclusion(engine, context, monkeypatch, fault):
    rid = "WI79-CLAMP-COUNT-POS"
    check = next(check for check in context.specification.visual_checks if check.rule_id == rid)
    check.applicable = False
    context.observations.pop(rid)
    if fault == "part":
        context.part_no = "OTHER"
    elif fault == "revision":
        # The active recipe has no exclusion from the unrelated drawing.
        context.specification.drawing_revision = "R2"
        context.specification.visual_checks.remove(check)
        context.observations["WI79-REVISION"].value = "R2"
    elif fault == "conflict":
        family = "visual_inspection_wi79"
        original = engine.registry.get(family)

        def evaluator(ctx, pack):
            rows = original(ctx, pack)
            next(row for row in rows if row.rule_id == rid).status = "PASS"
            return rows

        monkeypatch.setitem(engine.registry._evaluators, family, evaluator)
    verdict = engine.evaluate_context(context)
    if fault is None:
        assert verdict.verdict == "ACCEPT"
        assert result(verdict, rid).status == "NOT_APPLICABLE"
        assert "R1" in result(verdict, rid).reason
    else:
        assert verdict.verdict == "HOLD"


def test_optional_frm19_serial_review(engine, context):
    context.operator.check_sheet.total_production_qty = 2
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "ACCEPT"
    row = result(verdict, "FRM19-SERIAL-RECONCILIATION")
    assert (row.status, row.mandatory) == ("REVIEW", False)


@pytest.mark.parametrize("family,key", [
    ("final_assembly_frm19", "check_items"),
    ("visual_inspection_wi79", "rules"),
    ("ptdb_yh200502", "concerns"),
])
def test_pack_inventory_removal(engine, context, monkeypatch, family, key):
    original = engine.loader.get_pack
    modified = original(family)
    modified[key].pop()
    monkeypatch.setattr(engine.loader, "get_pack",
                        lambda name: modified if name == family else original(name))
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "HOLD"
    assert result(verdict, f"ERR-{family}").status == "NOT_EVALUATED"


@pytest.mark.parametrize("scale", [float("inf"), -float("inf"), float("nan"),
                                  0, -1, True, "1", 10**400, None])
def test_scale_mutation(engine, context, scale):
    context.vision.pixels_per_mm = scale
    assert engine.evaluate_context(context).verdict == "HOLD"
    row = evaluate_dimension(context, engine.loader.get_pack("msil_tolerances"),
                             context.specification.dimensions[0])
    assert row.status == "REVIEW"


@pytest.mark.parametrize("fault", ["record", "calibrated", "provenance", "alignment", "checkpoint"])
def test_context_metadata(engine, context, fault):
    if fault == "record":
        context.vision.features["calibration_record"] = " "
    elif fault == "calibrated":
        context.vision.calibrated = False
    elif fault == "provenance":
        context.vision.calibration_provenance = "width-scaled"
    elif fault == "alignment":
        context.vision.alignment_confidence = float("nan")
    else:
        context.vision.checkpoints = [{"checkpoint_id": "D0"}] * 2
    assert engine.evaluate_context(context).verdict == "HOLD"


@pytest.mark.parametrize("value", [10**400, -10**400, float("nan"), float("inf"), None,
                                   True, "2", [], {}])
def test_invalid_number(value):
    assert not valid_number(value)


@pytest.mark.parametrize("value", [0, 12, 0.25, 1e308])
def test_valid_number(value):
    assert valid_number(value)


@pytest.mark.parametrize("uncertainty,status", [(None, "unknown"), (0, "reported"), (0.1, "reported")])
def test_uncertainty_trace_and_release(engine, context, uncertainty, status):
    context.observations["MSIL-TOL-D0"].value = 355
    context.observations["MSIL-TOL-D0"].uncertainty_mm = uncertainty
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "ACCEPT"
    row = result(verdict, "MSIL-TOL-D0")
    assert row.dimension["measurement_uncertainty"] == uncertainty
    assert row.dimension["measurement_uncertainty_status"] == status
    assert row.dimension["general_msil_within_tolerance"] is True
    assert verdict.production_release_eligible is False
    assert verdict.production_uncertainty_policy == "unapproved"


@pytest.mark.parametrize("uncertainty", [-1, True, "0", float("inf"), 1e308])
def test_invalid_or_overflowing_uncertainty(engine, context, uncertainty):
    dim = context.specification.dimensions[0]
    context.observations["MSIL-TOL-D0"] = observation(1e308)
    context.observations["MSIL-TOL-D0"].uncertainty_mm = uncertainty
    row = evaluate_dimension(context, engine.loader.get_pack("msil_tolerances"), dim)
    assert row.status == "REVIEW"
    assert row.dimension["measurement_uncertainty_status"] == "invalid"
    assert engine.evaluate_context(context).verdict == "HOLD"


@pytest.mark.parametrize("source,status", [("ocr", "NOT_EVALUATED"), ("calibrated_path", "NOT_EVALUATED"),
                                           ("operator", "PASS"), ("in_process", "PASS"),
                                           ("validated_detector", "PASS")])
def test_physical_clamp_sources(engine, context, source, status):
    rid = "WI79-CLAMP-COUNT-POS"
    context.observations[rid] = observation(True, source=source)
    assert result(engine.evaluate_context(context), rid).status == status
    if source == "ocr":
        rid = "WI79-CONNECTOR-COLORS"
        check = next(check for check in context.specification.visual_checks if check.rule_id == rid)
        check.expected = "blue"
        context.observations[rid] = observation("blue", source="ocr")
        assert result(engine.evaluate_context(context), rid).status == "NOT_EVALUATED"


def test_qualified_ocr_identity_and_blank_reference(engine, context):
    rid = "WI79-PART-NUMBER"
    context.observations[rid] = observation("SYNTH", source="ocr")
    assert result(engine.evaluate_context(context), rid).status == "PASS"
    context.observations[rid].reference = " "
    assert result(engine.evaluate_context(context), rid).status == "NOT_EVALUATED"


@pytest.mark.parametrize("diagnostic,sheet,label,approve,physical,expected,status", [
    (None, "SYNTH", "SYNTH", True, False, "ACCEPT", "PASS"),
    ("SYNTH", "SYNTH", "SYNTH", True, False, "ACCEPT", "PASS"),
    ("OTHER", "SYNTH", "SYNTH", True, False, "HOLD", "REVIEW"),
    ("OTHER", "SYNTH", "SYNTH", True, True, "REJECT", "REVIEW"),
    (None, "OTHER", "SYNTH", True, False, "HOLD", "REVIEW"),
    (None, "OTHER", "OTHER", True, False, "REJECT", "FAIL"),
    (None, "OTHER", "OTHER", False, False, "HOLD", "FAIL"),
    (None, "", "SYNTH", True, False, "HOLD", "NOT_EVALUATED"),
])
def test_frm19_identity(engine, context, diagnostic, sheet, label, approve, physical, expected, status):
    context.specification.reject_on_failure = ["FRM19-PART-MATCH", "MSIL-TOL-D0"]
    if not approve:
        context.specification.disposition_approval = None
    context.vision.sticker_data = {"text": diagnostic}
    context.operator.check_sheet.part_no = sheet
    context.observations["WI79-PART-NUMBER"].value = label
    if physical:
        context.observations["MSIL-TOL-D0"].value = 50
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == expected
    assert result(verdict, "FRM19-PART-MATCH").status == status


@pytest.mark.parametrize("measured", [None, 350, float("inf"), 10**400, "350"])
def test_ptdb_unqualified_legacy_checkpoint(engine, context, measured):
    context.part_no = "YH200502"
    context.vision.checkpoints = [
        {"checkpoint_id": "CP-T08", "ptdb_verified": True,
         "status": "PASS", "measured_mm": measured},
    ]
    context.vision.colored_tapes = {"detections": [{"matches_spec": True}]}
    rows = evaluate_ptdb_regression(context, engine.loader.get_pack("ptdb_yh200502"))
    assert all(row.status == "NOT_EVALUATED" for row in rows)


def test_ptdb_authorized_operator_and_conflict(engine, context):
    pack = engine.loader.get_pack("ptdb_yh200502")
    first = pack["concerns"][0]
    rid = first["rule_id"]
    context.operator.attestations = context.operator.model_validate({"attestations": {
        rid: {"attested": True, "user_id": "operator", "user_name": "Operator"},
        first["ptdb_ref"]: {"attested": False, "user_id": "operator", "user_name": "Operator"},
    }}).attestations
    assert evaluate_ptdb_regression(context, pack)[0].status == "NOT_EVALUATED"
    context.part_no = "YH200502"
    assert evaluate_ptdb_regression(context, pack)[0].status == "REVIEW"
    context.operator.attestations.pop(first["ptdb_ref"])
    assert evaluate_ptdb_regression(context, pack)[0].status == "PASS"
    context.operator_verified = False
    assert evaluate_ptdb_regression(context, pack)[0].status == "NOT_EVALUATED"


@pytest.mark.parametrize("fault", ["duplicate-nested", "duplicate-band", "invalid-mapping",
                                   "version", "missing", "field-type", "malformed"])
def test_invalid_chart_replaces_neither_cache_nor_request(tmp_path, fault):
    pack = RulePackLoader().get_pack("msil_tolerances")
    path = tmp_path / "msil_tolerances.yaml"
    before = yaml.safe_dump(pack)
    path.write_text(before)
    loader = RulePackLoader(tmp_path)
    assert loader.get_pack("msil_tolerances") == pack
    bad = deepcopy(pack)
    if fault == "duplicate-band":
        bad["nominal_classes"].insert(0, bad["nominal_classes"][0])
    elif fault == "invalid-mapping":
        bad["subject_column_mapping"]["Clip-Branch wire"] = "invalid"
    elif fault == "version":
        bad["version"] = "0"
    elif fault == "missing":
        del bad["version"]
    elif fault == "field-type":
        bad["nominal_classes"][0]["main_trunk"]["tol_pos"] = True
    raw = {
        "duplicate-nested": before.replace("tol_pos: 5.0", "tol_pos: 6.0\n    tol_pos: 5.0", 1),
        "malformed": "version: [",
    }.get(fault, yaml.safe_dump(bad))
    path.write_text(raw)
    with pytest.raises(RulePackValidationError):
        loader.get_pack("msil_tolerances")
    path.write_text(before)
    assert loader.get_pack("msil_tolerances") == pack


@pytest.mark.parametrize("family,key", [
    ("final_assembly_frm19", "check_items"), ("visual_inspection_wi79", "rules"),
    ("ptdb_yh200502", "concerns"),
])
def test_duplicate_pack_rule(tmp_path, family, key):
    pack = RulePackLoader().get_pack(family)
    pack[key].append(pack[key][0])
    (tmp_path / f"{family}.yaml").write_text(yaml.safe_dump(pack))
    with pytest.raises(RulePackValidationError):
        RulePackLoader(tmp_path).get_pack(family)


def test_five_packs_and_unknown_family(tmp_path):
    loader = RulePackLoader()
    assert len(loader.load_all_packs()) == 5
    with pytest.raises(FileNotFoundError):
        loader.get_pack("unknown")
    (tmp_path / "unknown.yaml").write_text("version: '1.0.0'\n")
    with pytest.raises(RulePackValidationError):
        RulePackLoader(tmp_path).get_pack("unknown")
    assert RuleEngine().acquisition_provider is None


@pytest.mark.parametrize("fault", ["recipe", "capture", "checkpoint", "malformed", "operator-flag", "duplicate-input", "diagnostic-identity", None])
def test_final_adapter_boundary(engine, context, monkeypatch, fault):
    from importlib import import_module
    from types import SimpleNamespace

    import numpy as np

    module = import_module("app.services.rules.engine")
    monkeypatch.setattr(module, "evaluate_image_quality", lambda image: context.vision.image_quality)
    monkeypatch.setattr(module, "resolve_calibration", lambda *args, **kwargs:
                        SimpleNamespace(calibrated=False, pixels_per_mm=0, provenance="uncalibrated"))
    monkeypatch.setattr(module.golden_inspection_service, "inspect_image", lambda *args, **kwargs:
                        SimpleNamespace(topology_summary={"reference_hash": "0" * 64,
                                                           "graph_nodes": [{"id": "fixture"}],
                                                           "branches": []},
                                        sticker={"fields": {"part_number": "OTHER"}}
                                        if fault == "diagnostic-identity" else {},
                                        colored_tapes={}, alignment_confidence=1))

    def provider(target, submitted_operator):
        target.acquisition_verified = target.operator_verified = True
        target.vision.calibrated = True
        target.vision.pixels_per_mm = 1
        target.vision.calibration_provenance = "verified_physical"
        diagnostic_identity = target.observations.get("WI79-PART-NUMBER")
        target.observations = deepcopy(context.observations)
        if fault == "recipe":
            target.specification.dimensions.pop()
        elif fault == "capture":
            target.image_hash = "different capture"
        elif fault == "checkpoint":
            target.vision.checkpoints.pop()
        elif fault == "malformed":
            target.observations["MSIL-TOL-D0"] = {"value": []}
        elif fault == "operator-flag":
            target.operator_verified = "true"
        elif fault == "diagnostic-identity":
            target.observations["WI79-PART-NUMBER"] = diagnostic_identity

    engine.acquisition_provider = provider
    config = {"factory_specification": context.specification.model_dump(),
              "checkpoints": [{"checkpoint_id": "D0"}]}
    if fault == "duplicate-input":
        config["checkpoints"].append({"checkpoint_id": "D0"})
    verdict = engine.evaluate_image(np.zeros((2, 2, 3), dtype="uint8"), context.operator,
                                    part_no="SYNTH", variant="A", config=config)
    assert verdict.verdict == ("HOLD" if fault else "ACCEPT")
    assert verdict.production_release_eligible is False


def test_installed_pack_content_cannot_be_replaced(engine, context, monkeypatch, tmp_path):
    from importlib import import_module
    import shutil

    module = import_module("app.services.rules.engine")
    authority = module._inventory_loader
    for source in authority.rules_dir.glob("*.yaml"):
        shutil.copy2(source, tmp_path)
    monkeypatch.setattr(authority, "rules_dir", tmp_path)
    monkeypatch.setattr(engine.loader, "rules_dir", tmp_path)
    pack = engine.loader.get_pack("final_assembly_frm19")
    pack["check_items"].pop()
    (tmp_path / "final_assembly_frm19.yaml").write_text(yaml.safe_dump(pack))
    assert engine.evaluate_context(context).verdict == "HOLD"


@pytest.mark.parametrize("field,value", [
    ("rule_id", "WI79-PART-NUMBER"),
    ("rule_id", "GATE-CALIBRATION"),
    ("family", "ptdb_yh200502"),
    ("status", "UNCERTAIN"),
    ("severity", "INVALID"),
])
def test_malformed_evaluator_result(engine, context, monkeypatch, field, value):
    family = "msil_tolerances"
    original = engine.registry.get(family)

    def evaluator(ctx, pack):
        rows = original(ctx, pack)
        setattr(rows[0], field, value)
        return rows

    monkeypatch.setitem(engine.registry._evaluators, family, evaluator)
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "HOLD"
    assert result(verdict, f"ERR-{family}").status == "NOT_EVALUATED"


def test_preview_complete_evidence_still_holds(engine, context):
    context.execution_mode = "shared_preview"
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "HOLD"
    assert result(verdict, "GATE-MODE").status == "REVIEW"


def test_invalid_override_magnitude_at_direct_boundary(engine, context):
    from app.services.rules.specification import DrawingTolerance

    dim = context.specification.dimensions[0]
    dim.override = DrawingTolerance(
        approved=True, part_no="SYNTH", drawing_revision="R1", checkpoint_id="D0",
        nominal_mm=350, positive_mm=10, negative_mm=1, source="fixture",
    )
    dim.override.positive_mm = -2
    row = evaluate_dimension(context, engine.loader.get_pack("msil_tolerances"), dim)
    assert row.status == "REVIEW"
    assert row.dimension["upper_limit_mm"] is None


@pytest.mark.parametrize("fault", ["geometry", "overflow"])
def test_tape_extension_requires_qualified_finite_bounds(engine, context, fault):
    from app.services.rules.families.taping import evaluate_taping_standard

    stage = context.specification.tape_stages[0]
    stage.extension_mm = 30 if fault == "geometry" else 1e308
    stage.extension_tolerances = (1, 1) if fault == "geometry" else (1, 1e308)
    rid = "TAPE-S-extension_mm"
    context.observations[rid] = observation(
        stage.extension_mm, source="in_process",
        geometry="straight" if fault == "geometry" else "centreline",
    )
    pack = engine.loader.get_pack("taping_standard")
    row = next(row for row in evaluate_taping_standard(context, pack) if row.rule_id == rid)
    assert row.status == ("NOT_EVALUATED" if fault == "geometry" else "REVIEW")


def test_missing_or_invalid_capture_cannot_pass_quality_gate():
    import numpy as np

    from app.services.rules.families.gates import evaluate_pre_gates

    for image in (None, np.zeros((0, 0, 3), dtype="uint8")):
        rows = evaluate_pre_gates(
            image, calibrated=False, pixels_per_mm=0, alignment_confidence=0,
            occupied_percentage=0, variant_selected=None,
        )
        outcomes = {row.rule_id: row.status for row in rows}
        assert outcomes["GATE-IMAGE-QUALITY"] == "REVIEW"
        assert outcomes["GATE-SEGMENTATION"] == "FAIL"
        assert outcomes["GATE-VARIANT"] == "FAIL"


def test_ptdb_confirmed_attestation_defect(engine, context):
    pack = engine.loader.get_pack("ptdb_yh200502")
    context.part_no = "YH200502"
    context.operator.attestations = context.operator.model_validate({
        "attestations": {"PTDB-01": {
            "attested": False, "user_id": "operator", "user_name": "Operator",
        }},
    }).attestations
    row = evaluate_ptdb_regression(context, pack)[0]
    assert (row.status, row.evidence_refs[0].source) == ("FAIL", "operator")


@pytest.mark.parametrize("value", [True, 123, "", " "])
def test_malformed_ocr_cannot_confirm_identity_failure(engine, context, value):
    rid = "WI79-PART-NUMBER"
    context.specification.reject_on_failure = [rid]
    context.observations[rid] = observation(value, source="ocr")
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "HOLD"
    assert result(verdict, rid).status == "NOT_EVALUATED"
