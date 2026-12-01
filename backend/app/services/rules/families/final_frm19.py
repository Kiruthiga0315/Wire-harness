from __future__ import annotations

from typing import Any
from app.services.rules.schemas import EvidenceRef, InspectionContext, RuleResult

from app.services.rules.validation import IDENTITY_SOURCES, qualified_observation

REACTION_PLAN = (
    "Record the finding and inform the supervisor for authorized disposition."
)


def evaluate_final_assembly_frm19(
    context: InspectionContext,
    pack_data: dict[str, Any],
) -> list[RuleResult]:
    """Evaluates Final Assembly Inspection Check Sheet FRM/PR/19 rev 10.

    Validates 9 checks x 2 pieces (first piece and last piece), part number matching,
    and barcode label serial reconciliation.
    """
    results: list[RuleResult] = []
    source_doc = pack_data.get("source_doc", "FRM/PR/19 rev 10")
    check_items = pack_data.get("check_items", [])
    sheet = context.operator.check_sheet

    # 1. Missing Check Sheet
    if sheet is None:
        results.append(
            RuleResult(
                rule_id="FRM19-CHECK-SHEET-INPUT",
                family="final_assembly_frm19",
                name="Final Assembly Check Sheet Submission",
                source_doc=source_doc,
                severity="CRITICAL",
                status="NOT_EVALUATED",
                mandatory=True,
                expected="Completed FRM/PR/19 check sheet for active shift",
                actual="None provided",
                reason="Final assembly check sheet FRM/PR/19 not submitted by line operator. Mandatory inspection held.",
                reaction_plan=REACTION_PLAN,
            )
        )
        return results

    # Evidence reference for the check sheet
    sheet_evidence = [
        EvidenceRef(
            name="check_sheet_data",
            value={
                "shift": sheet.shift,
                "date": sheet.date,
                "part_no": sheet.part_no,
                "associate_name": sheet.associate_name,
                "e_code": sheet.e_code,
                "total_production_qty": sheet.total_production_qty,
                "label_serial_from": sheet.label_serial_from,
                "label_serial_to": sheet.label_serial_to,
                "label_serial_scrapped": sheet.label_serial_scrapped,
            },
            source="operator",
        )
    ]

    # 2. Evaluate each of the 9 check items for first & last piece
    for item in check_items:
        item_id = item.get("id", "")
        item_name = item.get("name", item_id)
        severity = item.get("severity", "MAJOR")
        mandatory = item.get("mandatory", True)

        entry = sheet.checks.get(item_id)
        if entry is None:
            # Check item missing from sheet
            results.append(
                RuleResult(
                    rule_id=item_id,
                    family="final_assembly_frm19",
                    name=item_name,
                    source_doc=source_doc,
                    severity=severity,
                    status="NOT_EVALUATED",
                    mandatory=mandatory,
                    expected="first_piece: OK, last_piece: OK",
                    actual="Missing entry in check sheet",
                    evidence_refs=sheet_evidence,
                    reason=f"Check item '{item_name}' was not recorded in the submitted check sheet.",
                    reaction_plan=REACTION_PLAN,
                )
            )
            continue

        first = entry.first_piece
        last = entry.last_piece

        # NG on either piece => FAIL (REJECT)
        if first == "NG" or last == "NG":
            bad_pieces = []
            if first == "NG":
                bad_pieces.append("first piece")
            if last == "NG":
                bad_pieces.append("last piece")
            results.append(
                RuleResult(
                    rule_id=item_id,
                    family="final_assembly_frm19",
                    name=item_name,
                    source_doc=source_doc,
                    severity=severity,
                    status="FAIL",
                    mandatory=mandatory,
                    expected="first_piece: OK, last_piece: OK",
                    actual=f"first_piece: {first}, last_piece: {last}",
                    evidence_refs=sheet_evidence,
                    reason=f"Check item '{item_name}' recorded as NG on {', '.join(bad_pieces)}. {entry.notes or ''}".strip(),
                    reaction_plan=REACTION_PLAN,
                )
            )
        # CORRECTED on either piece => REVIEW (with note)
        elif first == "CORRECTED" or last == "CORRECTED":
            corr_pieces = []
            if first == "CORRECTED":
                corr_pieces.append("first piece")
            if last == "CORRECTED":
                corr_pieces.append("last piece")
            results.append(
                RuleResult(
                    rule_id=item_id,
                    family="final_assembly_frm19",
                    name=item_name,
                    source_doc=source_doc,
                    severity=severity,
                    status="REVIEW",
                    mandatory=mandatory,
                    expected="first_piece: OK, last_piece: OK",
                    actual=f"first_piece: {first}, last_piece: {last}",
                    evidence_refs=sheet_evidence,
                    reason=f"Check item '{item_name}' was CORRECTED on {', '.join(corr_pieces)}. Note: {entry.notes or 'No correction note recorded'}.",
                    reaction_plan=REACTION_PLAN,
                )
            )
        # Both OK => PASS
        elif first == "OK" and last == "OK":
            results.append(
                RuleResult(
                    rule_id=item_id,
                    family="final_assembly_frm19",
                    name=item_name,
                    source_doc=source_doc,
                    severity=severity,
                    status="PASS",
                    mandatory=mandatory,
                    expected="first_piece: OK, last_piece: OK",
                    actual="first_piece: OK, last_piece: OK",
                    evidence_refs=sheet_evidence,
                    reason=f"Check item '{item_name}' verified OK on both first and last piece.",
                )
            )
        else:
            results.append(
                RuleResult(
                    rule_id=item_id,
                    family="final_assembly_frm19",
                    name=item_name,
                    source_doc=source_doc,
                    severity=severity,
                    status="REVIEW",
                    mandatory=mandatory,
                    expected="first_piece: OK, last_piece: OK",
                    actual=f"first_piece: {first}, last_piece: {last}",
                    evidence_refs=sheet_evidence,
                    reason=f"Unrecognized check state for '{item_name}': first={first}, last={last}.",
                    reaction_plan=REACTION_PLAN,
                )
            )

    # 3. Part Number Matching
    expected_variant = (context.part_no or "").strip().upper()
    sheet_part_no = (sheet.part_no or "").strip().upper()

    identity = context.observations.get("WI79-PART-NUMBER")
    observed_part = (
        identity.value.strip().upper()
        if qualified_observation(identity, IDENTITY_SOURCES, context.operator_verified)
        and isinstance(identity.value, str)
        else ""
    )
    sticker = context.vision.sticker_data
    diagnostic = sticker.get("part_number") or sticker.get("text")
    diagnostic_part = diagnostic.strip().upper() if isinstance(diagnostic, str) else ""
    if not context.operator_verified or not sheet_part_no:
        status, reason = "NOT_EVALUATED", "Verified check sheet part number required"
    elif observed_part and observed_part != sheet_part_no:
        status, reason = "REVIEW", "Verified label and check sheet part numbers disagree"
    elif sheet_part_no != expected_variant:
        status, reason = "FAIL", "Verified check sheet part differs from the active part"
    elif diagnostic and diagnostic_part != sheet_part_no:
        status, reason = "REVIEW", "Unverified diagnostic OCR disagrees with the check sheet"
    else:
        status, reason = "PASS", "Verified check sheet part matches the active part"

    results.append(
        RuleResult(
            rule_id="FRM19-PART-MATCH",
            family="final_assembly_frm19",
            name="Check Sheet Part Number Matching",
            source_doc=source_doc,
            severity="CRITICAL",
            status=status,
            expected=expected_variant,
            actual=sheet_part_no,
            evidence_refs=sheet_evidence,
            reason=reason,
            reaction_plan="" if status == "PASS" else REACTION_PLAN,
        )
    )

    # 4. Label Serial Reconciliation
    # Formula: (label_serial_to - label_serial_from + 1) - label_serial_scrapped == total_production_qty
    calc_qty = (sheet.label_serial_to - sheet.label_serial_from + 1) - sheet.label_serial_scrapped
    if calc_qty == sheet.total_production_qty:
        results.append(
            RuleResult(
                rule_id="FRM19-SERIAL-RECONCILIATION",
                family="final_assembly_frm19",
                name="Barcode Label Serial Number Reconciliation",
                source_doc=source_doc,
                severity="MINOR",
                status="PASS",
                mandatory=False,
                expected=sheet.total_production_qty,
                actual=calc_qty,
                evidence_refs=sheet_evidence,
                reason=f"Serial range {sheet.label_serial_from}..{sheet.label_serial_to} minus {sheet.label_serial_scrapped} scrapped matches total production qty {sheet.total_production_qty}.",
            )
        )
    else:
        results.append(
            RuleResult(
                rule_id="FRM19-SERIAL-RECONCILIATION",
                family="final_assembly_frm19",
                name="Barcode Label Serial Number Reconciliation",
                source_doc=source_doc,
                severity="MINOR",
                status="REVIEW",
                mandatory=False,
                expected=sheet.total_production_qty,
                actual=calc_qty,
                evidence_refs=sheet_evidence,
                deviation=calc_qty - sheet.total_production_qty,
                reason=f"Label serial mismatch: ({sheet.label_serial_to} - {sheet.label_serial_from} + 1) - {sheet.label_serial_scrapped} scrapped = {calc_qty}, expected {sheet.total_production_qty}. Line supervisor review recommended.",
            )
        )

    return results
