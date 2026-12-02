"""Versioned, image-bound engineering registration inputs."""

from typing import Annotated, Literal

import cv2
import numpy as np
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator


Identifier = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.-]+$")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Point = tuple[FiniteFloat, FiniteFloat]
Dictionaries = Literal["DICT_4X4_50", "DICT_5X5_100", "DICT_APRILTAG_36h11"]
DICTIONARY_SIZE = {"DICT_4X4_50": 50, "DICT_5X5_100": 100, "DICT_APRILTAG_36h11": 587}


class MarkerReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    marker_id: int = Field(ge=0, le=586)
    role: Literal["fit", "check"]
    corners: tuple[Point, Point, Point, Point]


class BoardLandmark(BaseModel):
    model_config = ConfigDict(extra="forbid")
    landmark_id: Identifier
    role: Literal["fit", "check"]
    kind: Literal["fixture", "board_mark"]
    point: Point


class BoardRegistrationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    board_id: Identifier
    revision: Identifier
    reference_sha256: Digest
    coordinate_frame: Literal["decoded_source_pixels"]
    method: Literal["fiducial", "manual"]
    dictionary: Dictionaries | None = None
    markers: list[MarkerReference] = Field(default_factory=list, max_length=40)
    landmarks: list[BoardLandmark] = Field(default_factory=list, max_length=60)

    @model_validator(mode="after")
    def validate_layout(self):
        if self.method == "fiducial":
            if self.dictionary is None or self.landmarks:
                raise ValueError("Fiducial layout requires one dictionary and marker controls")
            ids = {item.marker_id for item in self.markers}
            if len(ids) != len(self.markers) or any(i >= DICTIONARY_SIZE[self.dictionary] for i in ids):
                raise ValueError("Marker IDs must be unique and within the configured dictionary")
            if sum(item.role == "fit" for item in self.markers) < 3 or sum(item.role == "check" for item in self.markers) < 2:
                raise ValueError("At least three fit markers and two independent check markers are required")
            for item in self.markers:
                corners = np.asarray(item.corners, np.float32)
                if not cv2.isContourConvex(corners) or cv2.contourArea(corners, oriented=True) < 16:
                    raise ValueError("Each marker needs four clockwise, nondegenerate corners")
        else:
            if self.dictionary is not None or self.markers:
                raise ValueError("A manual layout requires named board landmarks")
            if len({item.landmark_id for item in self.landmarks}) != len(self.landmarks):
                raise ValueError("Landmark IDs must be unique")
            if sum(item.role == "fit" for item in self.landmarks) < 6 or sum(item.role == "check" for item in self.landmarks) < 4:
                raise ValueError("At least six fit landmarks and four independent check landmarks are required")
        return self

    def check_reference_frame(self, digest: str, width: int, height: int) -> None:
        if digest != self.reference_sha256:
            raise ValueError("Registration layout is bound to a different reference image")
        points = [point for marker in self.markers for point in marker.corners] or [item.point for item in self.landmarks]
        if len(set(points)) != len(points) or any(not (0 <= x < width and 0 <= y < height) for x, y in points):
            raise ValueError("Board controls must be distinct and inside the reference frame")


class CaptureRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    board_id: Identifier
    revision: Identifier
    image_sha256: Digest
    coordinate_frame: Literal["decoded_source_pixels"]
    landmarks: dict[Identifier, Point] = Field(default_factory=dict, max_length=60)
    calibration_id: Identifier | None = None


class WireProbe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["wire_width_px", "wire_presence"]
    segment: tuple[Point, Point]

    def check_frame(self, width: int, height: int) -> None:
        if self.segment[0] == self.segment[1] or any(
            not (0 <= x < width and 0 <= y < height) for x, y in self.segment
        ):
            raise ValueError("Wire probe needs two distinct in-frame reference points")
