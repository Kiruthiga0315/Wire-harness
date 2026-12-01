from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any

import yaml

from app.core.settings import get_settings
from app.services.rules.validation import valid_number


class RulePackValidationError(ValueError):
    """Raised when a rule pack YAML fails schema or integrity validation."""


class UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in mapping:
                raise RulePackValidationError(f"Invalid or duplicate YAML key: {key!r}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


VERSIONS = {
    "msil_tolerances": "2.0.0",
    "taping_standard": "2.0.1",
    "visual_inspection_wi79": "2.0.0",
    "final_assembly_frm19": "1.0.0",
    "ptdb_yh200502": "1.0.0",
}
CATEGORIES = ("main_trunk", "branch_wire", "single_wire", "clamp_to_clamp")


def require(condition, message):
    if not condition:
        raise RulePackValidationError(message)


def nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def nonnegative(value):
    return valid_number(value) and value >= 0


def validate_chart(data):
    mapping = data.get("subject_column_mapping")
    require(isinstance(mapping, dict) and bool(mapping), "Missing subject mapping")
    keys = [key.lower().replace("-", " to ") for key in mapping]
    require(len(set(keys)) == len(keys) and all(v in CATEGORIES for v in mapping.values()),
            "Invalid or duplicate normalized subject mapping")
    bands = data.get("nominal_classes")
    require(isinstance(bands, list) and bool(bands), "Missing chart bands")
    previous = None
    for index, band in enumerate(bands):
        require(isinstance(band, dict), "Invalid chart band")
        if "above_nominal_mm" in band:
            start = band["above_nominal_mm"]
            end = start
            require(index == len(bands) - 1 and not
                    {"min_nominal_mm", "max_nominal_mm"}.intersection(band),
                    "Open chart band must be last and cannot have inclusive bounds")
            require(previous is None or (nonnegative(start) and start >= previous),
                    "Overlapping chart bands")
        else:
            start, end = band.get("min_nominal_mm", 0), band.get("max_nominal_mm")
            require(previous is None or (nonnegative(start) and start > previous),
                    "Overlapping chart bands")
        require(nonnegative(start) and nonnegative(end) and start <= end,
                "Invalid chart bounds")
        previous = end
        for category in CATEGORIES:
            cell = band.get(category)
            require(isinstance(cell, dict) and cell.keys() == {"tol_pos", "tol_neg"},
                    f"Invalid chart cell: {category}")
            require(all(v is None for v in cell.values()) or
                    all(nonnegative(v) for v in cell.values()), "Invalid chart tolerance")


class RulePackLoader:
    """Cache validated content and return independent copies to callers."""

    def __init__(self, rules_dir: Path | None = None, *, expected_hashes=None) -> None:
        self.rules_dir = rules_dir or (get_settings().project_root / "data" / "rules")
        self._expected_hashes = expected_hashes
        self._cache: dict[str, tuple[bytes, dict[str, Any]]] = {}

    def get_pack(self, pack_id: str) -> dict[str, Any]:
        if not pack_id.replace("_", "").isalnum():
            raise FileNotFoundError(f"Unknown rule pack: {pack_id}")
        file_path = self.rules_dir / f"{pack_id}.yaml"
        raw = file_path.read_bytes()
        require(pack_id in VERSIONS, f"Unknown rule family: {pack_id}")
        if self._expected_hashes is not None:
            require(sha256(raw).hexdigest() == self._expected_hashes[pack_id],
                    f"Installed rule pack differs from recorded baseline: {pack_id}")
        cached = self._cache.get(pack_id)
        if cached and cached[0] == raw:
            return deepcopy(cached[1])
        try:
            data = yaml.load(raw, Loader=UniqueKeyLoader)
        except (yaml.YAMLError, UnicodeError, RecursionError) as exc:
            raise RulePackValidationError(f"Malformed YAML in {file_path.name}: {exc}") from exc

        self._validate_pack(pack_id, data)
        self._cache[pack_id] = raw, data
        return deepcopy(data)

    def load_all_packs(self) -> dict[str, dict[str, Any]]:
        return {pack_id: self.get_pack(pack_id) for pack_id in VERSIONS}

    def _validate_pack(self, pack_id: str, data: dict[str, Any]) -> None:
        require(isinstance(data, dict), "Rule pack must be a YAML dictionary")
        require(data.get("version") == VERSIONS[pack_id], "Missing or unsupported version")
        require(data.get("pack_id") == pack_id, "Missing or incorrect pack identifier")
        require(all(nonempty_string(data.get(key)) for key in ("name", "source_doc")),
                "Missing name or source document")
        if pack_id == "msil_tolerances":
            validate_chart(data)
        elif pack_id == "taping_standard":
            source = data.get("source_requirements")
            require(isinstance(source, dict), "Missing taping source requirements")
            require(nonnegative(source.get("extension_mm")) and
                    nonempty_string(source.get("direction")), "Invalid taping source")
            intervals = source.get("illustrated_completion_laps")
            require(isinstance(intervals, list) and bool(intervals),
                    "Missing completion intervals")
            for interval in [source.get("branch_stage_laps"),
                             source.get("main_branch_stage_laps"), *intervals]:
                require(isinstance(interval, list) and len(interval) == 2 and
                        all(type(n) is int for n in interval) and
                        0 <= interval[0] <= interval[1], "Invalid taping interval")
        else:
            key, identifier, fields = {
                "visual_inspection_wi79": ("rules", "rule_id", ("name",)),
                "final_assembly_frm19": ("check_items", "id", ("name",)),
                "ptdb_yh200502": ("concerns", "rule_id",
                                   ("ptdb_ref", "description", "category")),
            }[pack_id]
            rows = data.get(key)
            require(isinstance(rows, list) and bool(rows), f"Missing {key}")
            ids = set()
            for row in rows:
                require(isinstance(row, dict) and
                        all(nonempty_string(row.get(field)) for field in (identifier, *fields)),
                        f"Invalid row in {key}")
                rid = row[identifier]
                require(rid not in ids, f"Duplicate checkpoint: {rid}")
                ids.add(rid)
                require(type(row.get("mandatory", True)) is bool and
                        type(row.get("requires_operator_attestation", False)) is bool,
                        f"Invalid flags for {rid}")
                require(row.get("severity", "MAJOR") in
                        ("CRITICAL", "MAJOR", "MINOR", "UNCLASSIFIED"),
                        f"Invalid severity for {rid}")


rule_pack_loader = RulePackLoader()
