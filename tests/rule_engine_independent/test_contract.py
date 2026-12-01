from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest
from pydantic import ValidationError

from app.services.rules.engine import issue
from app.services.rules.families.msil import evaluate_dimension
from app.services.rules.specification import DrawingTolerance
from conftest import observation


@pytest.mark.parametrize("fault,expected", [
    ("complete", "ACCEPT"), ("short_branch", "REJECT"), ("long_trunk", "REJECT"),
    ("negative_clamp", "HOLD"), ("missing", "HOLD"), ("wrong_observed_part", "REJECT"),
    ("wrong_context_part", "HOLD"), ("wrong_geometry", "HOLD"), ("ocr_dimension", "HOLD"),
    ("absent_provider", "HOLD"), ("partial_provider", "HOLD"), ("unsupported", "HOLD"),
    ("missing_tape", "HOLD"), ("multiple_defects", "REJECT"), ("unapproved_rejection", "HOLD"),
    ("approved_exclusion", "ACCEPT"), ("approximate_scale", "HOLD"),
])
def test_provider_scenarios(engine, context, fault, expected):
    observations = context.observations
    changes = {
        "short_branch": {"MSIL-TOL-D0": 349.99},
        "long_trunk": {"MSIL-TOL-D1": 365.01},
        "negative_clamp": {"MSIL-TOL-D2": 349},
        "wrong_observed_part": {"WI79-PART-NUMBER": "OTHER"},
        "multiple_defects": {"MSIL-TOL-D0": 349.99, "MSIL-TOL-D1": 365.01},
        "unapproved_rejection": {"MSIL-TOL-D0": 349.99},
    }
    for key, value in changes.get(fault, {}).items():
        observations[key].value = value
    if fault in {"missing", "partial_provider"}:
        observations.pop("MSIL-TOL-D0")
    if fault == "wrong_context_part":
        context.part_no = "OTHER"
    if fault == "wrong_geometry":
        observations["MSIL-TOL-D0"].geometry = "straight"
    if fault == "ocr_dimension":
        observations["MSIL-TOL-D0"].source = "ocr"
    if fault == "absent_provider":
        observations.clear()
        context.acquisition_verified = False
        assert engine.acquisition_provider is None
    if fault == "unsupported":
        context.specification.dimensions[0].subject = "unknown"
    if fault == "missing_tape":
        observations.pop("TAPE-S-laps")
    if fault == "unapproved_rejection":
        context.specification.disposition_approval = None
    if fault == "approved_exclusion":
        check = next(c for c in context.specification.visual_checks if c.rule_id == "WI79-TBO-CHECK")
        check.applicable = False
        observations.pop(check.rule_id)
    if fault == "approximate_scale":
        context.vision.calibration_provenance = "width-scaled"
    result = engine.evaluate_context(context)
    assert result.verdict == expected, result.reasons


@pytest.mark.parametrize("actual,uncertainty,expected", [
    (365, 1, "PASS"), (350.5, 1, "REVIEW"), (379.5, 1, "REVIEW"),
    (350, 0, "PASS"), (380, 0, "PASS"), (349, 0.1, "FAIL"),
    (349.5, 1, "REVIEW"), (380.5, 1, "REVIEW"), (365, 100, "REVIEW"),
])
def test_uncertainty(dimension_case, actual, uncertainty, expected):
    row = dimension_case("branch_wire", 350, actual, uncertainty)
    assert row.status == expected
    assert row.dimension["measurement_uncertainty"] == uncertainty


@pytest.mark.parametrize("actual", [None, "", " ", True, False, "350", "3.5e2", "bad", -1])
def test_invalid_actual(dimension_case, actual):
    row = dimension_case("branch_wire", 350, actual)
    assert (row.status, row.actual) == ("NOT_EVALUATED", None)


@pytest.mark.parametrize("change", [
    {"value": float("inf")}, {"value": float("-inf")}, {"value": float("nan")},
    {"value": []}, {"value": {}}, {"uncertainty_mm": -1}, {"uncertainty_mm": float("inf")},
    {"uncertainty_mm": float("nan")}, {"source": "pixel"}, {"geometry": "unknown"},
    {"reference": ""},
])
def test_schema_rejects_invalid_observations(change):
    with pytest.raises(ValidationError):
        observation(350, **change)


@pytest.mark.parametrize("field,value", [
    ("approved", False), ("part_no", "OTHER"), ("drawing_revision", "R0"),
    ("checkpoint_id", "other"), ("nominal_mm", 349),
])
def test_override_applicability(engine, context, field, value):
    dim = context.specification.dimensions[0]
    dim.override = DrawingTolerance(**{
        "approved": True, "part_no": "SYNTH", "drawing_revision": "R1",
        "checkpoint_id": "D0", "nominal_mm": 350, "positive_mm": 40,
        "negative_mm": 7, "source": "synthetic drawing exception", field: value,
    })
    assert evaluate_dimension(context, engine.loader.get_pack("msil_tolerances"), dim).status == "REVIEW"


@pytest.mark.parametrize("nominal,pos,neg,actual,expected", [
    (350, 2, 1, 353, "FAIL"), (350, 40, 7, 390, "PASS"),
    (350, 0, 7, 350.001, "FAIL"), (350, 4, 0, 349.999, "FAIL"),
    (350, 0, 0, 350, "PASS"), (6000, 1, 1, 6001, "PASS"),
])
def test_approved_override(engine, context, nominal, pos, neg, actual, expected):
    dim = context.specification.dimensions[0]
    dim.nominal_mm = nominal
    dim.override = DrawingTolerance(approved=True, part_no="SYNTH", drawing_revision="R1",
        checkpoint_id="D0", nominal_mm=nominal, positive_mm=pos, negative_mm=neg,
        source="synthetic drawing exception")
    context.observations["MSIL-TOL-D0"] = observation(actual)
    row = evaluate_dimension(context, engine.loader.get_pack("msil_tolerances"), dim)
    assert row.status == expected
    assert row.dimension["source_revision"] == "R1"
    assert row.dimension["tolerance_source"] == "synthetic drawing exception"


@pytest.mark.parametrize("status,mandatory,approved,gate,expected", [
    ("PASS", True, False, False, "ACCEPT"), ("FAIL", True, False, False, "HOLD"),
    ("FAIL", True, True, False, "REJECT"), ("FAIL", False, True, False, "REJECT"),
    ("FAIL", True, True, True, "HOLD"), ("REVIEW", True, False, False, "HOLD"),
    ("NOT_EVALUATED", True, False, False, "HOLD"), ("REVIEW", False, False, False, "ACCEPT"),
    ("NOT_EVALUATED", False, False, False, "ACCEPT"), ("NOT_APPLICABLE", True, False, False, "ACCEPT"),
])
@pytest.mark.parametrize("severity", ["CRITICAL", "MAJOR", "MINOR", "UNCLASSIFIED"])
def test_disposition(engine, status, mandatory, approved, gate, expected, severity):
    rows = [issue("base", "", "msil_tolerances", "PASS"), issue("candidate", "", "msil_tolerances", status)]
    rows[-1].mandatory, rows[-1].severity = mandatory, severity
    if gate:
        rows.append(issue("GATE-FIXTURE", "fixture gate"))
    assert engine.aggregate_disposition(rows, ["candidate"] if approved else [])[0] == expected


def test_evaluation_isolation(engine, context):
    other = context.model_copy(deep=True)
    other.observations["MSIL-TOL-D0"].value = 349
    other.specification.drawing_revision = "R2"
    other.observations["WI79-REVISION"].value = "R2"
    other.specification.dimensions.reverse()
    other.observations = dict(reversed(list(other.observations.items())))
    before = [c.model_dump() for c in (context, other)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(engine.evaluate_context, [context, other] * 12))
    assert [v.verdict for v in results] == ["ACCEPT", "REJECT"] * 12
    assert [c.model_dump() for c in (context, other)] == before
    for v in results:
        snapshot = deepcopy(v.rule_pack_snapshot["msil_tolerances"])
        assert snapshot == engine.loader.get_pack("msil_tolerances")
        assert snapshot["version"] == v.rule_pack_version


@pytest.mark.parametrize("available,bounds,actual,expected", [
    (True, (7, 8), 6, "FAIL"), (True, (7, 8), 7, "PASS"),
    (True, (7, 8), 8, "PASS"), (True, (7, 8), 9, "FAIL"),
    (True, (5, 6), 4, "FAIL"), (True, (5, 6), 5, "PASS"),
    (True, (5, 6), 6, "PASS"), (True, (5, 6), 7, "FAIL"),
    (True, (7, 8), 7.5, "NOT_EVALUATED"), (True, (7, 8), -1, "NOT_EVALUATED"),
    (True, (7, 8), True, "NOT_EVALUATED"), (False, (7, 8), 7, "NOT_EVALUATED"),
])
def test_tape_laps(engine, context, available, bounds, actual, expected):
    from app.services.rules.families.taping import evaluate_taping_standard

    context.specification.tape_stages[0].laps = bounds
    context.vision.colored_tapes = {"black": {"detected": True}}
    context.observations["TAPE-S-laps"] = observation(
        actual, source="in_process" if available else "validated_detector"
    )
    rows = evaluate_taping_standard(context, engine.loader.get_pack("taping_standard"))
    assert rows[0].status == expected


@pytest.mark.parametrize("allowance,actual,u,expected", [
    (None, 30, 0, "REVIEW"), (None, 29, 0, "REVIEW"), (None, 31, 0, "REVIEW"),
    ((1, 1), None, 0, "NOT_EVALUATED"), ((1, 2), 32, 0, "PASS"),
    ((1, 2), 28.99, 0, "FAIL"), ((1, 2), 32, 0.1, "REVIEW"),
    ((1, 1), 30, None, "PASS"), ((1, 1), 30, 0, "PASS"),
])
def test_tape_extension(engine, context, allowance, actual, u, expected):
    from app.services.rules.families.taping import evaluate_taping_standard

    stage = context.specification.tape_stages[0]
    stage.extension_mm, stage.extension_tolerances = 30, allowance
    context.observations["TAPE-S-extension_mm"] = observation(actual, source="in_process", uncertainty_mm=u)
    rows = evaluate_taping_standard(context, engine.loader.get_pack("taping_standard"))
    assert next(r for r in rows if r.rule_id.endswith("extension_mm")).status == expected


@pytest.mark.parametrize("fault", ["duplicate", "exception", "missing_evaluator", "empty", "optional"])
def test_evaluator_inventory_fails_closed(engine, context, monkeypatch, fault):
    original = engine.registry.get("msil_tolerances")

    def faulty(ctx, pack):
        rows = original(ctx, pack)
        if fault == "exception":
            raise ValueError("fixture failure")
        if fault == "empty":
            return []
        if fault == "duplicate":
            rows.append(rows[0].model_copy(update={"status": "FAIL"}))
        if fault == "optional":
            rows[0].mandatory = False
        return rows

    monkeypatch.setitem(engine.registry._evaluators, "msil_tolerances", None if fault == "missing_evaluator" else faulty)
    assert engine.evaluate_context(context).verdict == "HOLD"


def test_unknown_uncertainty_current_contract(engine, context):
    context.observations["MSIL-TOL-D0"].uncertainty_mm = None
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == "ACCEPT"
    row = next(r for r in verdict.rule_results if r.rule_id == "MSIL-TOL-D0")
    assert row.dimension["measurement_uncertainty"] is None


@pytest.mark.parametrize("statuses", [[], ["NOT_APPLICABLE"]])
def test_empty_applicable_inventory(engine, statuses):
    rows = [issue(str(i), "", "msil_tolerances", status) for i, status in enumerate(statuses)]
    assert engine.aggregate_disposition(rows)[0] == "HOLD"


@pytest.mark.parametrize("mode,expected", [
    ("disabled", "HOLD"), ("complete", "ACCEPT"), ("partial", "HOLD"),
    ("malformed", "HOLD"), ("exception_after_binding", "HOLD"),
])
def test_image_entry_provider_boundary(engine, context, monkeypatch, mode, expected):
    from importlib import import_module
    from types import SimpleNamespace

    import numpy as np

    module = import_module("app.services.rules.engine")
    monkeypatch.setattr(module, "evaluate_image_quality", lambda image: context.vision.image_quality)
    monkeypatch.setattr(module, "resolve_calibration", lambda *args, **kwargs:
        SimpleNamespace(calibrated=False, pixels_per_mm=0, provenance="uncalibrated"))
    monkeypatch.setattr(module.golden_inspection_service, "inspect_image", lambda *args, **kwargs:
        SimpleNamespace(topology_summary={"reference_hash": "0" * 64, "graph_nodes": [{"id": "fake"}],
                                         "branches": []}, sticker={}, colored_tapes={}, alignment_confidence=1))

    def provider(target, submitted_operator):
        target.acquisition_verified = target.operator_verified = True
        target.vision.calibrated = True
        target.vision.pixels_per_mm = 1
        target.vision.calibration_provenance = "verified_physical"
        target.observations = deepcopy(context.observations)
        if mode == "partial":
            target.observations.pop("MSIL-TOL-D0")
        if mode == "malformed":
            target.observations["MSIL-TOL-D0"] = {"value": []}
        if mode == "exception_after_binding":
            raise ValueError("synthetic provider error")

    if mode != "disabled":
        engine.acquisition_provider = provider
    config = {"factory_specification": context.specification.model_dump()}
    verdict = engine.evaluate_image(np.zeros((2, 2, 3), dtype="uint8"), context.operator,
                                    part_no="SYNTH", variant="A", config=config)
    assert verdict.verdict == expected, verdict.reasons
    assert verdict.reference_configuration == config


@pytest.mark.parametrize("fault", ["unapproved", "empty_dimensions", "empty_tape", "no_recipe"])
def test_recipe_fault_holds(engine, context, fault):
    if fault == "unapproved":
        context.specification.approved = False
    if fault == "empty_dimensions":
        context.specification.dimensions = []
    if fault == "empty_tape":
        context.specification.tape_stages = []
    if fault == "no_recipe":
        context.specification = None
    assert engine.evaluate_context(context).verdict == "HOLD"


@pytest.mark.parametrize("status", ["FAIL", "REVIEW", "NOT_EVALUATED"])
def test_mandatory_anomaly_never_improves_disposition(engine, status):
    from random import Random

    random = Random(92753)
    statuses = ("PASS", "FAIL", "REVIEW", "NOT_EVALUATED", "NOT_APPLICABLE")
    for _ in range(150):
        rows = [issue("base", "", "msil_tolerances", "PASS")]
        for index in range(random.randint(1, 12)):
            row = issue(f"check-{index}", "", "msil_tolerances", random.choice(statuses))
            row.mandatory = random.choice((True, False))
            rows.append(row)
        initial = engine.aggregate_disposition(rows)[0]
        random.shuffle(rows)
        assert engine.aggregate_disposition(rows)[0] == initial
        rows.append(issue("anomaly", "", "msil_tolerances", status))
        assert engine.aggregate_disposition(rows)[0] != "ACCEPT"


def test_visual_value_type(engine, context):
    key = "WI79-CLAMP-COUNT-POS"
    context.observations[key] = observation(1, source="in_process")
    verdict = engine.evaluate_context(context)
    row = next(r for r in verdict.rule_results if r.rule_id == key)
    assert row.status == "FAIL"
    assert verdict.verdict == "HOLD"


@pytest.mark.parametrize("key,value,status", [
    ("direction", "housing-to-node", "PASS"),
    ("direction", "node-to-housing", "FAIL"),
    ("completion", "approved sequence", "PASS"),
    ("completion", "reversed sequence", "FAIL"),
    ("completion", None, "NOT_EVALUATED"),
])
def test_tape_process_instruction(engine, context, key, value, status):
    from app.services.rules.families.taping import evaluate_taping_standard

    stage = context.specification.tape_stages[0]
    stage.direction = "housing-to-node"
    stage.completion = "approved sequence"
    context.observations[f"TAPE-S-{key}"] = observation(value, source="in_process")
    rows = evaluate_taping_standard(context, engine.loader.get_pack("taping_standard"))
    assert next(row for row in rows if row.rule_id == f"TAPE-S-{key}").status == status


def test_approved_failure_precedes_ordinary_unresolved_result(engine, context):
    context.observations["MSIL-TOL-D0"].value = 349
    context.observations.pop("TAPE-S-laps")
    assert engine.evaluate_context(context).verdict == "REJECT"


def test_dimension_identity(engine, context):
    context.part_no = "OTHER"
    row = evaluate_dimension(context, engine.loader.get_pack("msil_tolerances"),
                             context.specification.dimensions[0])
    assert row.status == "REVIEW"
