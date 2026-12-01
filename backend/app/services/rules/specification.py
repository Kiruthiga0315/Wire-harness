"""Engineering records. Only a controlled, revisioned configuration may supply these."""

from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Record(BaseModel):
    model_config = ConfigDict(
        allow_inf_nan=False, extra="forbid", str_strip_whitespace=True
    )


class DrawingTolerance(Record):
    part_no: str = Field(min_length=1)
    drawing_revision: str = Field(min_length=1)
    checkpoint_id: str = Field(min_length=1)
    nominal_mm: float = Field(gt=0)
    positive_mm: float = Field(ge=0)
    negative_mm: float = Field(ge=0)
    source: str = Field(min_length=1)
    approved: bool


class Dimension(Record):
    checkpoint_id: str = Field(min_length=1)
    subject: str | None = None
    nominal_mm: float | None = Field(default=None, gt=0)
    source: str | None = None
    confirmed: bool = False
    geometry: Literal["straight", "centreline"] | None = None
    start_component: str | None = None
    end_component: str | None = None
    override: DrawingTolerance | None = None
    wi79_policy: Literal["unresolved", "no_negative", "general_applies"] = "unresolved"
    wi79_approval: str | None = None


class TapeStage(Record):
    stage_id: str = Field(min_length=1)
    junction: str = Field(min_length=1)
    geometry: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    trunk: str = Field(min_length=1)
    stage: str = Field(min_length=1)
    source: str = Field(min_length=1)
    confirmed: bool = False
    evidence_sources: list[Literal["operator", "in_process", "validated_detector"]] = (
        Field(min_length=1)
    )
    laps: tuple[int, int] | None = None
    extension_mm: float | None = Field(default=None, gt=0)
    extension_tolerances: tuple[float, float] | None = None  # negative, positive
    direction: str | None = None
    completion: str | None = None

    @model_validator(mode="after")
    def valid_stage(self):
        if self.laps and (self.laps[0] < 0 or self.laps[1] < self.laps[0]):
            raise ValueError("Invalid lap interval")
        if self.extension_tolerances and min(self.extension_tolerances) < 0:
            raise ValueError("Invalid extension tolerance")
        if not any((self.laps, self.extension_mm, self.direction, self.completion)):
            raise ValueError("Stage must define an inspection requirement")
        return self


class VisualCheck(Record):
    rule_id: str = Field(min_length=1)
    expected: str | int | bool
    source: str = Field(min_length=1)
    confirmed: bool = False
    applicable: bool = True


class FactorySpecification(Record):
    part_no: str = Field(min_length=1)
    variant: str = Field(min_length=1)
    drawing_revision: str = Field(min_length=1)
    master_id: str = Field(min_length=1)
    approved: bool = False
    reference_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    components: list[str]
    dimensions: list[Dimension]
    tape_stages: list[TapeStage]
    visual_checks: list[VisualCheck]
    reject_on_failure: list[str] = Field(default_factory=list)
    disposition_approval: str | None = None

    @model_validator(mode="after")
    def unique_inventory(self):
        for ids in (
            self.components,
            [d.checkpoint_id for d in self.dimensions],
            [s.stage_id for s in self.tape_stages],
            [c.rule_id for c in self.visual_checks],
        ):
            if len(set(ids)) != len(ids):
                raise ValueError("Duplicate engineering inventory identifiers")
        for d in self.dimensions:
            if any(
                c and c not in self.components
                for c in (d.start_component, d.end_component)
            ):
                raise ValueError(f"Unknown component at {d.checkpoint_id}")
        for s in self.tape_stages:
            if any(c not in self.components for c in (s.junction, s.trunk, s.branch)):
                raise ValueError(f"Unknown component at {s.stage_id}")
        return self
