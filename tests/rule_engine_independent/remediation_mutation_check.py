"""Run added rule-engine mutations using the original disposable-copy runner."""

import mutation_check as runner

DEFECTS = "test_defects.py"
HARDENING = "test_remediation.py"
ENGINE = "engine.py"
MSIL = "families/msil.py"

runner.MUTANTS = (
    ("ignore-applicability", ENGINE, 'if (row.status == "NOT_APPLICABLE") != (row.rule_id in exclusions):',
     "if False:", HARDENING, "scoped_visual_exclusion"),
    ("allow-unauthorized-exclusion", ENGINE, 'if (row.status == "NOT_APPLICABLE") != (row.rule_id in exclusions):',
     'if row.status != "NOT_APPLICABLE" and row.rule_id in exclusions:', DEFECTS, "excluded"),
    ("skip-pack-reconciliation", ENGINE, "if pack != authority:", "if False:", HARDENING, "pack_inventory_removal"),
    ("allow-optional-downgrade", ENGINE, "if row.rule_id in expected and row.mandatory is not True:",
     "if False:", HARDENING, "inventory_msil_faults"),
    ("skip-context-validation", ENGINE, "context = InspectionContext.model_validate(context.model_dump(warnings=False), strict=True)",
     "pass", HARDENING, "final_adapter_boundary and operator-flag"),
    ("allow-infinite-scale", "validation.py", "verified_scale(vision.calibrated, vision.pixels_per_mm)",
     "(vision.calibrated and vision.pixels_per_mm > 0)", HARDENING, "scale_mutation"),
    ("ignore-overflowing-bounds", MSIL, "if not (valid_number(low) and valid_number(high) and low <= high):",
     "if False:", DEFECTS, "override_overflow"),
    ("propagate-overflow", "validation.py", "except OverflowError:\n        return False",
     "except OverflowError:\n        raise", DEFECTS, "huge_integer"),
    ("last-key-wins", "loader.py", "if not isinstance(key, str) or key in mapping:",
     "if not isinstance(key, str):", HARDENING, "invalid_chart_replaces_neither_cache_nor_request"),
    ("ocr-satisfies-physical", "families/visual_wi79.py", "if rid in OCR_IDENTITY else MANUAL_AND_PROCESS_SOURCES",
     "if True else MANUAL_AND_PROCESS_SOURCES", HARDENING, "physical_clamp_sources and ocr"),
    ("diagnostic-ocr-confirms-failure", "families/final_frm19.py", '"REVIEW", "Unverified diagnostic OCR disagrees',
     '"FAIL", "Unverified diagnostic OCR disagrees', DEFECTS, "unverified_ocr"),
    ("allow-malformed-ocr-identity", "validation.py",
     'observation.source != "ocr" or (', "True or (",
     HARDENING, "malformed_ocr_cannot_confirm_identity_failure"),
    ("unknown-uncertainty-becomes-zero", MSIL, "uncertainty = obs.uncertainty_mm if obs else None",
     "uncertainty = obs.uncertainty_mm or 0 if obs else None", HARDENING, "uncertainty_trace_and_release"),
)

if __name__ == "__main__":
    runner.main()
