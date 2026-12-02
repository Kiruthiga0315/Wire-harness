from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime
import hashlib
import json
import logging
import uuid

from pydantic import ValidationError

from app.services.calibration_service import resolve_calibration
from app.services.golden_inspection_service import golden_inspection_service
from app.services.golden_reference_service import golden_reference_service
from app.services.rules.families.gates import evaluate_image_quality, evaluate_pre_gates
from app.services.rules.families.taping import stage_requirements
from app.services.rules.families.visual_wi79 import WI79_IDENTITY
from app.services.rules.loader import RulePackLoader, rule_pack_loader
from app.services.rules.registry import rule_registry
from app.services.rules.schemas import (
    HarnessVerdict,
    InspectionContext,
    OperatorInput,
    RuleResult,
    VisionEvidence,
)
from app.services.rules.specification import FactorySpecification
from app.services.rules.validation import physical_calibration

logger = logging.getLogger(__name__)
FAMILIES = (
    "msil_tolerances",
    "taping_standard",
    "visual_inspection_wi79",
    "final_assembly_frm19",
    "ptdb_yh200502",
)
REVIEW_ACTION = "Record the finding and request supervisor review."
DEFECT_ACTION = "Identify and segregate the harness. Record findings and inform the supervisor. Follow the applicable tagging and authorized reinspection instructions."


def issue(rule_id, reason, family="pre_gates", status="REVIEW"):
    return RuleResult(
        rule_id=rule_id,
        family=family,
        name=rule_id,
        source_doc="Inspection evidence inventory",
        severity="MAJOR",
        mandatory=True,
        status=status,
        reason=reason,
        reaction_plan=REVIEW_ACTION,
    )


def feature_text(vision, key):
    value = vision.features.get(key)
    return value if isinstance(value, str) else None


def expected_ids(family, context, pack):
    spec = context.specification
    if family == "msil_tolerances":
        ids = {cp["checkpoint_id"] for cp in context.vision.checkpoints}
        if spec:
            ids.update(d.checkpoint_id for d in spec.dimensions)
        return {f"MSIL-TOL-{cid}" for cid in ids}
    if family == "taping_standard":
        if spec and spec.tape_stages:
            return {
                rid
                for stage in spec.tape_stages
                for rid, _, _ in stage_requirements(stage)
            }
        return {"TAPE-STAGE-MAPPING"}
    if family == "final_assembly_frm19":
        return {item["id"] for item in pack["check_items"]} | {
            "FRM19-PART-MATCH",
            "FRM19-SERIAL-RECONCILIATION",
        }
    if family == "visual_inspection_wi79":
        return {r["rule_id"] for r in pack["rules"]} | (
            {r.rule_id for r in spec.visual_checks} if spec else set()
        )
    if family == "ptdb_yh200502":
        return {r["rule_id"] for r in pack["concerns"]}
    raise ValueError(f"Unknown rule family: {family}")


def applicability(family, context, inventory):
    spec = context.specification
    if not (
        spec and spec.approved and spec.part_no == context.part_no
        and spec.variant == context.variant
    ):
        return {}
    if family == "ptdb_yh200502" and context.part_no != "YH200502":
        return dict.fromkeys(inventory, "PTDB YH200502 applies only to that part")
    if family == "visual_inspection_wi79":
        return {
            check.rule_id: f"Excluded by {check.source} ({spec.drawing_revision})"
            for check in spec.visual_checks
            if check.confirmed and not check.applicable
            and check.rule_id not in WI79_IDENTITY
        }
    return {}


# Installed software baseline, independently loaded from the evaluator input.
# This establishes software inventory integrity for fixtures, not factory release.
_inventory_loader = RulePackLoader(expected_hashes={
    "final_assembly_frm19": "634f973c8a809cfc0078dd2fb3ae0b0ba705d1e94d676ec7840c35a4f06d8e59",
    "msil_tolerances": "c60e8ccc02a7d7d206ba6cd604fd05c29a9ebf5894f564238054f0c769684e6e",
    "ptdb_yh200502": "ad8d2795b556d288fcffdb47728fe6e13aa0961fbb55f664e2c1f3d339a86c46",
    "taping_standard": "ffaf1a1439f53245949ea745db081ef3f577d635f933217cacab15c104cb995e",
    "visual_inspection_wi79": "676b35bba0c27db43777c36aa709699dbe9072d22cd277bfae748408a977b729",
})


class RuleEngine:
    def __init__(self, *, acquisition_provider=None):
        # A commissioned adapter must authenticate each capture before supplying evidence.
        self.acquisition_provider = acquisition_provider
        self.loader = rule_pack_loader
        self.registry = rule_registry

    def evaluate_context(self, context: InspectionContext) -> HarnessVerdict:
        inspection_id = str(uuid.uuid4())
        try:
            context = InspectionContext.model_validate(context.model_dump(warnings=False), strict=True)
        except (ValidationError, TypeError, ValueError, OverflowError) as exc:
            logger.warning("Invalid inspection context: %s", type(exc).__name__)
            rows = [issue("GATE-CONTEXT", "Final inspection context failed schema validation")]
            verdict, summary, reasons = self.aggregate_disposition(rows)
            return HarnessVerdict(
                verdict_id=inspection_id,
                timestamp=datetime.now(UTC).isoformat(),
                verdict=verdict,
                variant=context.variant if isinstance(context.variant, str) else "",
                part_no=context.part_no if isinstance(context.part_no, str) else "",
                reasons=reasons,
                summary=summary,
                rule_results=rows,
                reaction_plan=REVIEW_ACTION,
            )
        vision = context.vision
        spec = context.specification
        versions = {}
        pack_snapshot = {}
        results = evaluate_pre_gates(
            image_quality=vision.image_quality,
            calibrated=physical_calibration(vision),
            pixels_per_mm=vision.pixels_per_mm,
            alignment_confidence=vision.alignment_confidence,
            variant_selected=context.variant,
        )
        if not (
            spec
            and spec.approved
            and spec.part_no == context.part_no
            and spec.variant == context.variant
            and spec.dimensions
            and context.reference_verified
        ):
            results.append(
                issue(
                    "GATE-REFERENCE",
                    "Approved product registry, drawing revision or reference image binding is missing.",
                )
            )
        checkpoint_ids = [checkpoint.get("checkpoint_id") for checkpoint in vision.checkpoints]
        if (
            any(not isinstance(cid, str) or not cid.strip() for cid in checkpoint_ids)
            or len(checkpoint_ids) != len(set(checkpoint_ids))
        ):
            results.append(issue("GATE-INVENTORY", "Invalid or duplicate reference checkpoint IDs"))
        if not context.acquisition_verified or context.acquisition_issue:
            results.append(
                issue(
                    "GATE-ACQUISITION",
                    context.acquisition_issue
                    or "Validated visibility, coverage, alignment and occlusion evidence required. Verify setup and recapture.",
                )
            )
        if context.execution_mode != "inspection":
            results.append(
                issue(
                    "GATE-MODE",
                    "Demonstration or shared preview image requires a dedicated inspection capture.",
                )
            )
        if not context.operator_verified:
            results.append(
                issue("GATE-OPERATOR", "Authorized manual verification is outstanding.")
            )
        seen = {row.rule_id for row in results}
        for family in FAMILIES:
            expected = set()
            try:
                authority = _inventory_loader.get_pack(family)
                inventory = expected_ids(family, context, authority)
                optional = {"FRM19-SERIAL-RECONCILIATION"} if family == "final_assembly_frm19" else set()
                expected = inventory - optional
                exclusions = applicability(family, context, inventory)
                pack = self.loader.get_pack(family)
                if pack != authority:
                    raise ValueError("Evaluator pack differs from installed rule baseline")
                pack = authority
                pack_snapshot[family] = deepcopy(pack)
                versions[family] = pack["version"]
                evaluator = self.registry.get(family)
                if not evaluator:
                    raise ValueError("Evaluator missing")
                if not expected:
                    raise ValueError("Required inspection inventory is empty")
                if family == "ptdb_yh200502" and exclusions:
                    rows = [
                        issue(rid, reason, family, "NOT_APPLICABLE")
                        for rid, reason in sorted(exclusions.items())
                    ]
                else:
                    rows = evaluator(context, pack)
                counts = Counter(r.rule_id for r in rows)
                if any(n != 1 for n in counts.values()):
                    raise ValueError("Duplicate rule results")
                allowed = inventory | ({"FRM19-CHECK-SHEET-INPUT"} if optional else set())
                if seen.intersection(counts) or counts.keys() - allowed:
                    raise ValueError("Unexpected rule result identifiers")
                for row in rows:
                    if (
                        row.family != family
                        or row.status not in {"PASS", "FAIL", "REVIEW", "NOT_EVALUATED", "NOT_APPLICABLE"}
                        or row.severity not in {"CRITICAL", "MAJOR", "MINOR", "UNCLASSIFIED"}
                    ):
                        raise ValueError(f"Invalid result for {row.rule_id}")
                    if row.rule_id in expected and row.mandatory is not True:
                        raise ValueError(f"Required result marked optional: {row.rule_id}")
                    if (row.status == "NOT_APPLICABLE") != (row.rule_id in exclusions):
                        raise ValueError(f"Unapproved or conflicting applicability: {row.rule_id}")
                    if row.rule_id in exclusions:
                        row.reason = exclusions[row.rule_id]
                    if (
                        family == "final_assembly_frm19"
                        and not context.operator_verified
                    ):
                        row.status, row.reason = (
                            "NOT_EVALUATED",
                            "Authorized check-sheet verification required",
                        )
                    if row.status == "FAIL":
                        row.reaction_plan = DEFECT_ACTION
                    if hasattr(row, "dimension"):
                        row.dimension.update(
                            inspection_id=inspection_id,
                            rule_result=row.status,
                            reason=row.reason,
                            reaction_plan=row.reaction_plan,
                        )
                seen.update(inventory)
                results.extend(rows)
                for missing in sorted(expected - counts.keys()):
                    results.append(
                        issue(
                            missing,
                            "Required checkpoint result unavailable",
                            family,
                            "NOT_EVALUATED",
                        )
                    )
            except Exception as exc:
                logger.exception("Unavailable inspection family %s", family)
                results.extend(
                    issue(rid, "Evaluator unavailable", family, "NOT_EVALUATED")
                    for rid in sorted(expected)
                )
                results.append(
                    issue(f"ERR-{family}", str(exc), family, "NOT_EVALUATED")
                )
        reject_ids = (
            spec.reject_on_failure
            if spec and spec.approved and spec.disposition_approval
            else []
        )
        verdict, summary, reasons = self.aggregate_disposition(results, reject_ids)
        return HarnessVerdict(
            verdict_id=inspection_id,
            timestamp=datetime.now(UTC).isoformat(),
            verdict=verdict,
            variant=context.variant,
            part_no=context.part_no,
            summary=summary,
            reasons=reasons,
            rule_results=results,
            rule_pack_version=versions.get("msil_tolerances", "unavailable"),
            rule_pack_versions=versions,
            rule_pack_snapshot=pack_snapshot,
            calibration_provenance=vision.calibration_provenance,
            image_hash=context.image_hash,
            reference_revision=context.reference_revision,
            drawing_revision=spec.drawing_revision if spec else None,
            execution_mode=context.execution_mode,
            operator_verified=context.operator_verified,
            reference_image_hash=feature_text(vision, "reference_hash"),
            station_procedure=feature_text(vision, "station_procedure"),
            operator_input=context.operator,
            reaction_plan=DEFECT_ACTION
            if verdict == "REJECT"
            else REVIEW_ACTION
            if verdict == "HOLD"
            else "",
        )

    def evaluate_image(
        self,
        image,
        operator_input=None,
        variant="YH200502",
        part_no="YH200502",
        config=None,
        override_pixels_per_mm=None,
        execution_mode="inspection",
        reference_bytes=None,
        capture_sha256=None,
        capture_registration=None,
        capture_actor=None,
    ):
        from dataclasses import asdict
        cfg = (
            deepcopy(config)
            if config is not None
            else golden_reference_service.get_inspection_configuration()
        )
        config_hash = hashlib.sha256(
            json.dumps(cfg, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        raw_spec = cfg.get("factory_specification")
        spec = (
            FactorySpecification.model_validate(raw_spec)
            if raw_spec is not None
            else None
        )
        expected_part = (spec.part_no, spec.variant) if spec else (
            (part_no, part_no) if reference_bytes is not None else ("YH200502", "YH200502")
        )
        if (part_no, variant) != expected_part:
            raise ValueError(
                "Part number or variant does not match selected configuration"
            )
        quality = evaluate_image_quality(image)
        scale = resolve_calibration(
            image if reference_bytes is None else None,
            override_pixels_per_mm=override_pixels_per_mm, config=cfg,
        )
        vision = VisionEvidence(
            image_quality=quality,
            calibrated=scale.calibrated,
            pixels_per_mm=scale.pixels_per_mm,
            calibration_provenance=scale.provenance,
            checkpoints=cfg.get("checkpoints", []),
        )
        image_hash = hashlib.sha256(
            str(image.shape).encode() + image.tobytes()
        ).hexdigest()
        context = InspectionContext(
            vision=vision,
            operator=operator_input or OperatorInput(),
            specification=spec,
            variant=variant,
            part_no=part_no,
            execution_mode=execution_mode,
            reference_revision=config_hash,
            image_hash=image_hash,
        )
        checkpoint_evidence = (
            {"registration": "unavailable", "inlier_fraction": None, "marked_image": None,
             "observations": [], "notes": [], "branches": [], "mask_occupied_percentage": None}
            if reference_bytes is not None else None
        )
        try:
            ids = [cp["checkpoint_id"] for cp in vision.checkpoints]
            if len(ids) != len(set(ids)):
                raise ValueError("Duplicate reference checkpoints")
            inspection = golden_inspection_service.inspect_image(
                image, override_pixels_per_mm=override_pixels_per_mm, config=cfg,
                **({
                    "reference_bytes": reference_bytes, "capture_sha256": capture_sha256,
                    "capture_registration": capture_registration, "capture_actor": capture_actor,
                } if reference_bytes is not None else {}),
            )
            topology = inspection.topology_summary
            vision.features["reference_hash"] = topology["reference_hash"]
            vision.graph_nodes = topology["graph_nodes"]
            vision.graph_branches = topology["branches"]
            vision.sticker_data = inspection.sticker
            vision.colored_tapes = inspection.colored_tapes
            vision.alignment_confidence = inspection.alignment_confidence
            context.reference_verified = bool(
                spec and spec.reference_sha256 == topology["reference_hash"]
            )
            if not quality.passed:
                context.acquisition_issue = "Capture quality requires review. Check lighting, contrast and focus."
            elif not topology["graph_nodes"]:
                context.acquisition_issue = "Segmentation did not produce usable topology. Check visibility and recapture."
            elif not inspection.alignment_confidence:
                context.acquisition_issue = "Reference registration unavailable. Verify the setup and recapture."
            if reference_bytes is not None:
                registered = bool(inspection.alignment_confidence)
                checkpoint_evidence = {
                    "registration": "registered" if registered else "unavailable",
                    "inlier_fraction": inspection.alignment_confidence if registered else None,
                    "marked_image": inspection.marked_image_data_url if registered else None,
                    "observations": [
                        {**asdict(item), "status": "OBSERVED" if item.pixel_observation is not None else "NOT_EVALUATED"}
                        for item in inspection.results
                    ] if registered else [],
                    "notes": [*inspection.summary_notes, *([context.acquisition_issue] if context.acquisition_issue else [])],
                    "branches": topology["branches"],
                    "mask_occupied_percentage": topology["occupied_percentage"],
                    "registration_diagnostics": topology.get("registration_diagnostics"),
                    "transformation": topology.get("transformation"),
                    "calibration": topology.get("calibration"),
                    "projection_rejections": topology.get("projection_rejections", []),
                    "capture_registration": topology.get("capture_registration"),
                    "capture_registration_actor": topology.get("capture_registration_actor"),
                    "processing_stages_ms": topology.get("processing_stages_ms"),
                }
            if inspection.sticker.get("fields", {}).get("part_number"):
                from app.services.rules.schemas import Observation

                context.observations["WI79-PART-NUMBER"] = Observation(
                    state="uncertain",
                    source="ocr",
                    reference=image_hash,
                    value=inspection.sticker["fields"]["part_number"],
                )
            if (
                spec
                and self.acquisition_provider is not None
                and execution_mode == "inspection"
                and override_pixels_per_mm is None
                and not context.acquisition_issue
            ):
                authority = (
                    spec.model_dump(), context.part_no, context.variant,
                    context.image_hash, context.reference_revision, context.execution_mode,
                    deepcopy(context.vision.checkpoints),
                )
                self.acquisition_provider(context, operator_input)
                if authority != (
                    context.specification.model_dump() if context.specification else None,
                    context.part_no, context.variant, context.image_hash,
                    context.reference_revision, context.execution_mode,
                    context.vision.checkpoints,
                ):
                    context.acquisition_issue = "Provider altered controlled inspection identity"
        except Exception as exc:
            logger.exception("Image evidence unavailable")
            context.acquisition_issue = (
                f"Image evidence unavailable: {exc}. Check acquisition and reference."
            )
        verdict = self.evaluate_context(context)
        verdict.reference_configuration = cfg
        verdict.checkpoint_evidence = checkpoint_evidence
        return verdict

    @staticmethod
    def aggregate_disposition(rule_results, reject_ids=()):
        summary = {
            s: 0
            for s in (
                "PASS",
                "FAIL",
                "REVIEW",
                "NOT_EVALUATED",
                "NOT_APPLICABLE",
                "CRITICAL_FAIL",
                "MAJOR_FAIL",
                "MINOR_FAIL",
                "UNCLASSIFIED_FAIL",
            )
        }
        summary["TOTAL"] = len(rule_results)
        reasons = []
        reject = False
        gate_failed = False
        for r in rule_results:
            summary[r.status] += 1
            if r.status == "FAIL":
                summary[f"{r.severity}_FAIL"] += 1
                reject |= r.rule_id in reject_ids
            if r.status == "FAIL" or (
                r.mandatory and r.status in ("REVIEW", "NOT_EVALUATED")
            ):
                gate_failed |= r.family == "pre_gates" or r.rule_id.startswith("ERR-")
                reasons.append(f"{r.rule_id} ({r.status}): {r.reason}")
        if not any(r.mandatory and r.status != "NOT_APPLICABLE" for r in rule_results):
            reasons.append("Mandatory inventory is empty")
        if reject and not gate_failed:
            return "REJECT", summary, reasons
        if reasons:
            return "HOLD", summary, reasons
        return "ACCEPT", summary, ["All applicable mandatory checks satisfied."]


rule_engine = RuleEngine()
