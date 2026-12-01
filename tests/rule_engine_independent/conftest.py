"""Controlled rule-engine inputs. No physical measurement is performed."""

import pytest

from app.services.rules.engine import RuleEngine
from app.services.rules.schemas import InspectionContext, Observation
from app.services.rules.specification import Dimension, FactorySpecification, TapeStage, VisualCheck


def observation(value, /, **fields):
    return Observation(**{
        "value": value,
        "source": "calibrated_path",
        "state": "confirmed",
        "geometry": "centreline",
        "reference": "synthetic provider",
        "uncertainty_mm": 0,
        **fields,
    })


def make_context(engine, count=3):
    spec = FactorySpecification(
        part_no="SYNTH", variant="A", drawing_revision="R1", master_id="M1",
        reference_sha256="0" * 64, approved=True, components=["A", "B", "J"],
        dimensions=[
            Dimension(checkpoint_id=f"D{i}", subject=("branch_wire", "main_trunk", "clamp_to_clamp")[i % 3],
                      nominal_mm=350, source="synthetic drawing", confirmed=True,
                      geometry="centreline", start_component="A", end_component="B")
            for i in range(count)
        ],
        tape_stages=[TapeStage(stage_id="S", junction="J", branch="A", trunk="B",
                              geometry="synthetic", stage="branch", source="synthetic diagram",
                              confirmed=True, evidence_sources=["in_process"], laps=(7, 8))],
        visual_checks=[
            VisualCheck(rule_id=row["rule_id"], expected=True, source="synthetic WI", confirmed=True)
            for row in engine.loader.get_pack("visual_inspection_wi79")["rules"]
        ],
        reject_on_failure=["MSIL-TOL-D0", "MSIL-TOL-D1", "WI79-PART-NUMBER"],
        disposition_approval="synthetic policy",
    )
    observations = {f"MSIL-TOL-D{i}": observation(350) for i in range(count)}
    observations.update({c.rule_id: observation(True, source="in_process") for c in spec.visual_checks})
    observations.update({
        key: observation(value, source="in_process")
        for key, value in {
            "WI79-PART-NUMBER": "SYNTH", "WI79-VARIANT": "A",
            "WI79-REVISION": "R1", "WI79-MASTER-SAMPLE": "M1", "TAPE-S-laps": 7,
        }.items()
    })
    return InspectionContext(
        specification=spec, part_no="SYNTH", variant="A", acquisition_verified=True,
        reference_verified=True, operator_verified=True, image_hash="synthetic",
        reference_revision="synthetic-revision", observations=observations,
        operator={"master_sample_status": "OK", "check_sheet": {
            "part_no": "SYNTH", "checks": {r["id"]: {"first_piece": "OK", "last_piece": "OK"}
                       for r in engine.loader.get_pack("final_assembly_frm19")["check_items"]}
        }},
        vision={"calibrated": True, "pixels_per_mm": 1,
                "calibration_provenance": "verified_physical",
                "alignment_confidence": 1, "image_quality": {"passed": True}},
    )


@pytest.fixture
def engine():
    return RuleEngine()


@pytest.fixture
def context(engine):
    return make_context(engine)


@pytest.fixture
def dimension_case(engine, context):
    from app.services.rules.families.msil import evaluate_dimension

    def evaluate(subject, nominal, actual, uncertainty=0, policy="general_applies"):
        dim = context.specification.dimensions[0]
        dim.subject, dim.nominal_mm = subject, nominal
        dim.wi79_policy, dim.wi79_approval = policy, "synthetic policy"
        context.observations["MSIL-TOL-D0"] = observation(actual, uncertainty_mm=uncertainty)
        return evaluate_dimension(context, engine.loader.get_pack("msil_tolerances"), dim)

    return evaluate
