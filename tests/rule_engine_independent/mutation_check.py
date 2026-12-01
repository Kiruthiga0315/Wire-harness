"""Inject one source change at a time into a disposable copy and run targeted tests."""

import csv
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[2]
SUITE = "tests/rule_engine_independent"
MSIL = "families/msil.py"
ORACLE = "test_factory_oracle.py"
CONTRACT = "test_contract.py"
MUTANTS = (
    ("exclusive-upper", MSIL, "actual > high:", "actual >= high:", ORACLE, "photo_chart"),
    ("reverse-lower", MSIL, "actual < effective_low or", "actual > effective_low or", ORACLE, "photo_chart"),
    ("swapped-signs", MSIL, "nominal_mm - neg, nominal_mm + pos", "nominal_mm - pos, nominal_mm + neg", ORACLE, "photo_chart"),
    ("use-actual-band", MSIL, "dimension.subject, dimension.nominal_mm, pack, dimension",
     "dimension.subject, context.observations.get(f'MSIL-TOL-{cid}').value, pack, dimension", ORACLE, "photo_chart"),
    ("round-actual", MSIL, "uncertainty = obs.uncertainty_mm if obs else None",
     "actual = round(actual, 1) if actual is not None else None\n    uncertainty = obs.uncertainty_mm if obs else None", ORACLE, "photo_chart"),
    ("ignore-approval", MSIL, "and override.approved", "and True", CONTRACT, "override_applicability"),
    ("allow-missing-actual", MSIL, "uncertainty = obs.uncertainty_mm if obs else None",
     "actual = dimension.nominal_mm if actual is None else actual\n    uncertainty = obs.uncertainty_mm if obs else None", CONTRACT, "invalid_actual"),
    ("ignore-uncertainty", MSIL, "elif uncertainty and (", "elif False and (", CONTRACT, "uncertainty"),
    ("ignore-wi79", MSIL, 'policy == "unresolved"', "False", ORACLE, "wi79"),
    ("skip-mandatory-review", "engine.py", 'r.status in ("REVIEW", "NOT_EVALUATED")',
     'r.status == "NOT_EVALUATED"', CONTRACT, "disposition"),
    ("reject-without-policy", "engine.py", "reject |= r.rule_id in reject_ids", "reject = True", CONTRACT, "disposition"),
    ("ignore-duplicate-results", "engine.py", "if any(n != 1 for n in counts.values()):",
     "if False:", CONTRACT, "evaluator_inventory"),
    ("ignore-tape-source", "families/taping.py", "or obs.source not in stage.evidence_sources",
     "or False", CONTRACT, "tape_laps"),
    ("ignore-wi79-value-type", "families/visual_wi79.py",
     "type(actual) != type(expected) or actual != expected", "actual != expected", CONTRACT, "visual_value_type"),
    ("ignore-drawing-revision", MSIL, "and override.drawing_revision == specification.drawing_revision",
     "and True", CONTRACT, "override_applicability"),
    ("ignore-clamp-effective-bound", MSIL, 'if policy == "no_negative" and low is not None:',
     "if False:", ORACLE, "wi79"),
    ("allow-empty-accept", "engine.py", 'reasons.append("Mandatory inventory is empty")',
     "pass", CONTRACT, "empty_applicable_inventory"),
    ("ignore-context-part", MSIL, "spec.part_no == context.part_no",
     "True", CONTRACT, "dimension_identity"),
    ("round-nominal", MSIL, 'for row in pack["nominal_classes"]:',
     'nominal_mm = round(nominal_mm)\n        for row in pack["nominal_classes"]:', ORACLE, "photo_chart"),
)


def main():
    writer = csv.writer(sys.stdout)
    writer.writerow(["mutant", "file", "test_selector", "status", "failures"])
    with TemporaryDirectory(prefix="wire-rule-mutations-") as disposable:
        copy = Path(disposable)
        for folder in ("backend", "data"):
            shutil.copytree(ROOT / folder, copy / folder,
                            ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "inspection_results"))
        shutil.copytree(ROOT / SUITE, copy / SUITE, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / "pytest.ini", copy)
        for name, file, old, new, test, selector in MUTANTS:
            target = copy / "backend/app/services/rules" / file
            source = target.read_text()
            assert source.count(old) == 1, name
            xml = copy / "mutant.xml"
            xml.unlink(missing_ok=True)
            target.write_text(source.replace(old, new, 1))
            try:
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "pytest", "-q", f"{SUITE}/{test}",
                     "-k", selector, "--junitxml", str(xml)],
                    cwd=copy, capture_output=True, text=True, check=False,
                )
            finally:
                target.write_text(source)
                shutil.rmtree(target.parent / "__pycache__", ignore_errors=True)
            failures = len(ElementTree.parse(xml).findall(".//failure")) if xml.exists() else 0
            status = "KILLED" if result.returncode == 1 and failures else "SURVIVED" if result.returncode == 0 else "INVALID"
            if status == "INVALID":
                print(f"{name}\n{result.stdout}\n{result.stderr}", file=sys.stderr)
            writer.writerow([name, file, selector, status, failures])
            sys.stdout.flush()


if __name__ == "__main__":
    main()
