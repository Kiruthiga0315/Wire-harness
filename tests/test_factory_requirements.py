"""Synthetic evidence verifies software decisions only."""

import pytest

from app.services.rules.engine import rule_engine
from app.services.rules.families.msil import evaluate_dimension, resolve_tolerance
from app.services.rules.families.taping import evaluate_taping_standard
from app.services.rules.families.visual_wi79 import evaluate_visual_inspection_wi79
from app.services.rules.schemas import InspectionContext, Observation, VisionEvidence
from app.services.rules.specification import (
    Dimension,
    DrawingTolerance,
    FactorySpecification,
    TapeStage,
    VisualCheck,
)

PACK = rule_engine.loader.get_pack("msil_tolerances")
COLUMNS = ["main_trunk", "branch_wire", "single_wire", "clamp_to_clamp"]
ROWS = [
    ([150, 200], [(10, 10), (20, 0), (20, 0), (5, 5)]),
    ([201, 350, 500], [(15, 15), (30, 0), (30, 0), (5, 5)]),
    ([501, 2000], [(20, 20), (40, 0), (40, 0), (10, 10)]),
    ([2001, 5000], [(25, 25), (50, 0), (50, 0), (10, 10)]),
    ([5001], [(75, 75), None, None, None]),
]


@pytest.fixture
def ctx():
    dim = Dimension(
        checkpoint_id="C",
        subject="branch_wire",
        nominal_mm=350,
        source="Test drawing",
        confirmed=True,
        geometry="centreline",
        start_component="A",
        end_component="B",
    )
    spec = FactorySpecification(
        part_no="YH200502",
        variant="YH200502",
        drawing_revision="R",
        master_id="M",
        approved=True,
        reference_sha256="0" * 64,
        components=["A", "B", "J"],
        dimensions=[dim],
        visual_checks=[],
        tape_stages=[],
    )
    return InspectionContext(
        specification=spec,
        acquisition_verified=True,
        reference_verified=True,
        operator_verified=True,
        vision=VisionEvidence(
            calibrated=True,
            pixels_per_mm=2,
            calibration_provenance="verified_physical",
            alignment_confidence=1,
            image_quality={"passed": True},
        ),
    )


def measure(ctx, actual, uncertainty=None):
    ctx.observations["MSIL-TOL-C"] = Observation(
        state="confirmed",
        reference="fixture",
        source="calibrated_path",
        geometry="centreline",
        value=actual,
        uncertainty_mm=uncertainty,
    )
    return evaluate_dimension(ctx, PACK, ctx.specification.dimensions[0])


@pytest.mark.parametrize(
    "nominal,category,cell",
    [(n, c, v) for ns, cells in ROWS for n in ns for c, v in zip(COLUMNS, cells)],
)
def test_interval(ctx, nominal, category, cell):
    d = ctx.specification.dimensions[0]
    d.nominal_mm, d.subject = nominal, category
    d.wi79_policy, d.wi79_approval = "general_applies", "Fixture clearance"
    if cell is None:
        assert measure(ctx, nominal + 9).status == "REVIEW"
        return
    pos, neg = cell
    for actual, status in [
        (nominal - neg, "PASS"),
        (nominal + pos, "PASS"),
        (nominal - neg - 0.001, "FAIL"),
        (nominal + pos + 0.001, "FAIL"),
    ]:
        r = measure(ctx, actual)
        assert (
            r.status,
            r.dimension["lower_limit_mm"],
            r.dimension["upper_limit_mm"],
        ) == (status, nominal - neg, nominal + pos)


@pytest.mark.parametrize(
    "subject,category",
    [
        ("Protector-Clip", "clamp_to_clamp"),
        ("Protector-Protector", "clamp_to_clamp"),
        ("Clip-Branch wire", "main_trunk"),
        ("Protector-Branch wire", "main_trunk"),
        ("Protector-End branch", "branch_wire"),
    ],
)
def test_special_subject(subject, category):
    assert resolve_tolerance(subject, 350, PACK).measurement_category == category


@pytest.mark.parametrize(
    "n", [None, -1, 0, float("nan"), float("inf"), 200.5, 500.5, 2000.5]
)
def test_unresolved_nominal(n):
    assert resolve_tolerance("branch_wire", n, PACK).issue


@pytest.mark.parametrize("actual", [None, -1, "350", True])
def test_invalid_actual(ctx, actual):
    assert measure(ctx, actual).status == "NOT_EVALUATED"


def test_unknown_category():
    assert resolve_tolerance("unknown", 350, PACK).issue


def test_override(ctx):
    d = ctx.specification.dimensions[0]
    d.override = DrawingTolerance(
        checkpoint_id="C",
        part_no=ctx.part_no,
        drawing_revision="R",
        nominal_mm=350,
        positive_mm=3,
        negative_mm=1,
        source="Special drawing",
        approved=False,
    )
    assert measure(ctx, 349).status == "REVIEW"
    d.override.approved = True
    r = measure(ctx, 349)
    assert (
        r.status,
        r.dimension["tolerance_source"],
        r.dimension["source_revision"],
    ) == ("PASS", "Special drawing", "R")
    d.override.drawing_revision = "other"
    assert measure(ctx, 349).status == "REVIEW"


def test_wi79(ctx):
    d = ctx.specification.dimensions[0]
    d.nominal_mm, d.subject = 60, "clamp_to_clamp"
    r = measure(ctx, 56)
    assert (
        r.status,
        r.dimension["within_tolerance"],
        r.dimension["lower_limit_mm"],
    ) == ("REVIEW", True, 55)
    d.wi79_policy, d.wi79_approval = "no_negative", "Fixture instruction"
    assert measure(ctx, 56).status == "FAIL"
    assert measure(ctx, 60).dimension["effective_lower_limit_mm"] == 60


def test_measurement_gates(ctx):
    assert measure(ctx, 350, 0.1).status == "REVIEW"
    ctx.vision.calibration_provenance = "width-scaled"
    assert measure(ctx, 350).status == "REVIEW"


@pytest.mark.parametrize("bounds", [(7, 8), (5, 6)])
def test_tape_stage(ctx, bounds):
    stage = TapeStage(
        stage_id="S",
        junction="J",
        geometry="fixture",
        branch="A",
        trunk="B",
        stage="fixture step",
        source="fixture diagram",
        evidence_sources=["in_process"],
        laps=bounds,
        extension_mm=30,
        direction="housing-to-node",
        completion="fixture sequence",
    )
    ctx.specification.tape_stages = [stage]
    pack = rule_engine.loader.get_pack("taping_standard")

    def rows():
        return {r.rule_id: r for r in evaluate_taping_standard(ctx, pack)}

    assert rows()["TAPE-S-laps"].status == "REVIEW"
    stage.confirmed = True
    ctx.vision.colored_tapes = {"black": {"detected": True}}
    assert all(r.status == "NOT_EVALUATED" for r in rows().values())
    for n in range(bounds[0] - 1, bounds[1] + 2):
        ctx.observations["TAPE-S-laps"] = Observation(
            value=n, source="in_process", state="confirmed", reference="fixture"
        )
        assert rows()["TAPE-S-laps"].status == ("PASS" if n in bounds else "FAIL")
    ctx.observations["TAPE-S-extension_mm"] = Observation(
        value=31,
        source="in_process",
        geometry="centreline",
        state="confirmed",
        reference="fixture",
    )
    r = rows()["TAPE-S-extension_mm"]
    assert (r.status, r.deviation) == ("REVIEW", 1)


@pytest.mark.parametrize(
    "rid,expected,actual",
    [
        ("WI79-PART-NUMBER", "YH200502", "other"),
        ("WI79-REVISION", "R", "old"),
        ("WI79-CONNECTOR-COLORS", "blue", "red"),
        ("WI79-NO-PART-MISSING", True, False),
        ("WI79-DUMMY-SEALS", True, False),
        ("WI79-TBO-CHECK", True, False),
        ("WI79-PACKING-TAPING", True, False),
        ("WI79-JOB-SETUP", True, False),
    ],
)
def test_visual_evidence(ctx, rid, expected, actual):
    ctx.specification.visual_checks = [
        VisualCheck(
            rule_id=rid, expected=expected, source="fixture drawing", confirmed=True
        )
    ]

    def result():
        return next(
            r
            for r in evaluate_visual_inspection_wi79(
                ctx, rule_engine.loader.get_pack("visual_inspection_wi79")
            )
            if r.rule_id == rid
        )

    assert result().status == "NOT_EVALUATED"
    ctx.observations[rid] = Observation(
        value=actual,
        reference="fixture",
        source="validated_detector",
        state="uncertain",
    )
    assert result().status == "NOT_EVALUATED"
    ctx.observations[rid].state = "confirmed"
    assert result().status == "FAIL"
    ctx.observations[rid].value = expected
    assert result().status == "PASS"


@pytest.mark.parametrize(
    "fault",
    ["missing_evaluator", "exception", "empty", "missing_pack", "malformed_pack"],
)
def test_inventory_failure(ctx, monkeypatch, fault):
    family = "msil_tolerances"
    if fault in ("missing_pack", "malformed_pack"):
        old = rule_engine.loader.get_pack

        def load(name):
            if name == family:
                raise ValueError(fault)
            return old(name)

        monkeypatch.setattr(rule_engine.loader, "get_pack", load)
    else:

        def evaluator(*args):
            if fault == "exception":
                raise RuntimeError("fixture")
            return []

        monkeypatch.setitem(
            rule_engine.registry._evaluators,
            family,
            None if fault == "missing_evaluator" else evaluator,
        )
    verdict = rule_engine.evaluate_context(ctx)
    assert verdict.verdict == "HOLD"
    assert any(
        r.family == family and r.status == "NOT_EVALUATED" for r in verdict.rule_results
    )


def test_bound_station_record_end_to_end(ctx, tmp_path, monkeypatch):
    import hashlib
    import json
    import cv2
    import numpy as np
    from app.services.golden_reference_service import golden_reference_service
    from app.services.rules.acquisition import AcquisitionRecord, apply_acquisition
    from app.services.rules.engine import RuleEngine
    from app.services.rules.schemas import OperatorInput

    # Textured synthetic board and one continuous visible synthetic wire.
    gray = np.random.default_rng(42).integers(155, 225, (320, 480), dtype=np.uint8)
    image = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    cv2.line(image, (60, 160), (420, 160), (50, 50, 50), 8)
    target = tmp_path / "board.png"
    assert cv2.imwrite(str(target), image)
    monkeypatch.setattr(golden_reference_service, "data_dir", tmp_path)
    spec = ctx.specification
    spec.reference_sha256 = hashlib.sha256(target.read_bytes()).hexdigest()
    spec.reject_on_failure = ["MSIL-TOL-C"]
    spec.disposition_approval = "Synthetic rejection policy"
    spec.tape_stages = [
        TapeStage(
            stage_id="S",
            junction="J",
            branch="A",
            trunk="B",
            geometry="fixture",
            stage="step",
            source="test diagram",
            confirmed=True,
            evidence_sources=["in_process"],
            laps=(7, 8),
        )
    ]
    wi = rule_engine.loader.get_pack("visual_inspection_wi79")["rules"]
    spec.visual_checks = [
        VisualCheck(
            rule_id=r["rule_id"], expected=True, source="test WI", confirmed=True
        )
        for r in wi
    ]
    cfg = {
        "factory_specification": spec.model_dump(),
        "checkpoints": [{"checkpoint_id": "C"}],
        "golden_image": "board.png",
        "image_width": 480,
        "image_height": 320,
    }
    initial = rule_engine.evaluate_image(image, config=cfg)
    assert initial.verdict == "HOLD"
    evidence = tmp_path / "data" / "station_evidence"
    evidence.mkdir(parents=True)
    frm = rule_engine.loader.get_pack("final_assembly_frm19")["check_items"]
    ptdb = rule_engine.loader.get_pack("ptdb_yh200502")["concerns"]
    op = OperatorInput(
        master_sample_status="OK",
        check_sheet={
            "checks": {r["id"]: {"first_piece": "OK", "last_piece": "OK"} for r in frm}
        },
        attestations={
            r["rule_id"]: {"attested": True, "user_id": "test", "user_name": "Test"}
            for r in ptdb
        },
    )
    values = {r["rule_id"]: True for r in wi}
    values.update(
        {
            "WI79-PART-NUMBER": ctx.part_no,
            "WI79-VARIANT": ctx.variant,
            "WI79-MASTER-SAMPLE": "M",
            "WI79-REVISION": "R",
            "TAPE-S-laps": 7,
        }
    )
    observations = {
        k: Observation(
            value=v, source="in_process", reference="test procedure", state="confirmed"
        )
        for k, v in values.items()
    }
    observations["MSIL-TOL-C"] = Observation(
        value=380,
        geometry="centreline",
        source="calibrated_path",
        reference="fixture",
        state="confirmed",
    )
    record = AcquisitionRecord(
        image_hash=initial.image_hash,
        reference_revision=initial.reference_revision,
        pixels_per_mm=1,
        calibration_record="synthetic",
        inspection_procedure="synthetic",
        coverage_verified=True,
        operator=op,
        operator_verification="fixture",
        observations=observations,
    )
    path = evidence / (initial.image_hash + ".json")
    path.write_text(record.model_dump_json())
    public_result = rule_engine.evaluate_image(image, config=cfg)
    assert public_result.verdict == "HOLD"
    assert not public_result.operator_verified
    assert next(r for r in public_result.rule_results if r.rule_id == "MSIL-TOL-C").actual is None

    fixture_engine = RuleEngine(
        acquisition_provider=lambda context, operator: apply_acquisition(
            context, evidence, operator
        )
    )
    result = fixture_engine.evaluate_image(image, config=cfg)
    assert result.verdict == "ACCEPT", result.reasons
    record.observations["MSIL-TOL-C"].value = 349.9
    path.write_text(record.model_dump_json())
    result = fixture_engine.evaluate_image(image, config=cfg)
    assert result.verdict == "REJECT", result.reasons
    record.reference_revision = "wrong"
    path.write_text(record.model_dump_json())
    assert fixture_engine.evaluate_image(image, config=cfg).verdict == "HOLD"


def test_operator_master_and_inventory(ctx):
    ctx.observations["WI79-MASTER-SAMPLE"] = Observation(
        value="M", source="operator", state="confirmed", reference="fixture"
    )
    rows = evaluate_visual_inspection_wi79(
        ctx, rule_engine.loader.get_pack("visual_inspection_wi79")
    )
    assert next(r.status for r in rows if r.rule_id == "WI79-MASTER-SAMPLE") == "REVIEW"
    assert rule_engine.aggregate_disposition([])[0] == "HOLD"


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_nonfinite_observations(value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Observation(
            value=value,
            source="calibrated_path",
            state="confirmed",
            reference="fixture",
        )


def test_ocr_and_barcode_unavailable(monkeypatch):
    import importlib
    import numpy as np

    sticker = importlib.import_module("app.services.sticker_inspection_service")
    monkeypatch.setattr(sticker, "RapidOCR", None)
    monkeypatch.setattr(sticker, "zxingcpp", None)
    result = sticker.StickerInspectionService().inspect(
        np.full((250, 250, 3), 220, np.uint8)
    )
    assert result.fields.part_number is None and result.fields.barcode_payload is None


def test_malformed_yaml(tmp_path):
    from app.services.rules.loader import RulePackLoader, RulePackValidationError

    (tmp_path / "msil_tolerances.yaml").write_text("nominal_classes: [")
    with pytest.raises(RulePackValidationError):
        RulePackLoader(tmp_path).get_pack("msil_tolerances")
