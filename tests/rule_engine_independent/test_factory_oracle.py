"""Factory chart transcribed from the original photograph, in positive/negative order."""

from decimal import Decimal
from math import nextafter
from random import Random

import pytest

CATEGORIES = ("main_trunk", "branch_wire", "single_wire", "clamp_to_clamp")
BANDS = (
    (0, 200, ((10, 10), (20, 0), (20, 0), (5, 5))),
    (201, 500, ((15, 15), (30, 0), (30, 0), (5, 5))),
    (501, 2000, ((20, 20), (40, 0), (40, 0), (10, 10))),
    (2001, 5000, ((25, 25), (50, 0), (50, 0), (10, 10))),
    (5000, float("inf"), ((75, 75), None, None, None)),
)
MAPPINGS = (
    ("Protector to Clip", "clamp_to_clamp"),
    ("Protector to Protector", "clamp_to_clamp"),
    ("Clip to Branch Wire", "main_trunk"),
    ("Protector to Branch Wire", "main_trunk"),
    ("Protector to End Branch", "branch_wire"),
)
NOMINALS = (199.9, 200, 200.0001, 200.5, 200.9999, 201, 499.9, 500, 500.0001,
            500.5, 501, 1999.9, 2000, 2000.5, 2001, 4999.9, 5000, 5000.0001,
            5000.5, 5001, 10000, 60, 150, 350, 1000, 3000, 6000)


def chart(nominal, category):
    for low, high, cells in BANDS:
        if low <= nominal <= high:
            return cells[CATEGORIES.index(category)]
    return None


@pytest.mark.parametrize("subject,category", tuple(zip(CATEGORIES, CATEGORIES)) + MAPPINGS)
@pytest.mark.parametrize("nominal", NOMINALS)
def test_photo_chart_and_mapping(dimension_case, subject, category, nominal):
    cell = chart(nominal, category)
    first = dimension_case(subject, nominal, nominal)
    assert first.dimension["measurement_category"] == category
    assert first.dimension["measurement_subject"] == subject
    assert first.dimension["tolerance_source"] == "Tolerance Chart for MSIL"
    if cell is None:
        assert first.status == "REVIEW"
        assert first.dimension["lower_limit_mm"] is None
        return
    positive, negative = cell
    low, high = nominal - negative, nominal + positive
    assert (first.dimension["positive_tolerance_mm"], first.dimension["negative_tolerance_mm"]) == cell
    for actual, expected in (
        (nominal, "PASS"), (low, "PASS"), (high, "PASS"),
        (nextafter(low, -float("inf")), "FAIL"), (nextafter(high, float("inf")), "FAIL"),
        (nextafter(low, high), "PASS"), (nextafter(high, low), "PASS"),
        (0, "FAIL"), (high + 10000, "FAIL"),
    ):
        result = dimension_case(subject, nominal, actual)
        assert (result.dimension["lower_limit_mm"], result.dimension["upper_limit_mm"]) == (low, high)
        assert result.actual == actual
        assert result.status == expected, (subject, nominal, actual, result.reason)


@pytest.mark.parametrize("subject", ["clamp_to_clamp", "Protector to Clip", "Protector to Protector"])
@pytest.mark.parametrize("actual,statuses", [
    (54, ("FAIL", "FAIL", "FAIL")), (55, ("PASS", "REVIEW", "FAIL")),
    (56, ("PASS", "REVIEW", "FAIL")), (59.9, ("PASS", "REVIEW", "FAIL")),
    (60, ("PASS", "PASS", "PASS")), (65, ("PASS", "PASS", "PASS")),
    (65.1, ("FAIL", "FAIL", "FAIL")),
])
def test_wi79_configured_policy(dimension_case, subject, actual, statuses):
    for policy, expected in zip(("general_applies", "unresolved", "no_negative"), statuses):
        result = dimension_case(subject, 60, actual, policy=policy)
        assert result.status == expected
        assert result.dimension["general_msil_within_tolerance"] == (55 <= actual <= 65)


@pytest.mark.parametrize("inside", [True, False])
def test_generated_chart_interval(dimension_case, inside):
    rng = Random(17321)
    for index in range(1000):
        low, high, cells = rng.choice(BANDS)
        category, cell = rng.choice([(c, v) for c, v in zip(CATEGORIES, cells) if v])
        nominal = rng.randint(max(100, low + 1), min(high, 20000))
        positive, negative = cell
        if inside:
            offset = Decimal(rng.randint(-negative * 1000, positive * 1000)) / 1000
        else:
            distance = Decimal(rng.randint(1, 12000)) / 1000
            offset = rng.choice((-negative - distance, positive + distance))
        actual = float(Decimal(nominal) + offset)
        result = dimension_case(category, nominal, actual)
        assert result.status == ("PASS" if inside else "FAIL"), (index, category, nominal, actual)
        assert (result.dimension["lower_limit_mm"], result.dimension["upper_limit_mm"]) == (
            nominal - negative, nominal + positive
        )


def test_generated_override_monotonicity(engine, context):
    from app.services.rules.families.msil import resolve_tolerance
    from app.services.rules.specification import DrawingTolerance

    rng = Random(17322)
    dim = context.specification.dimensions[0]
    pack = engine.loader.get_pack("msil_tolerances")
    for _ in range(1000):
        dim.nominal_mm = rng.randint(100, 10000)
        dim.override = DrawingTolerance(
            part_no="SYNTH", drawing_revision="R1", checkpoint_id="D0",
            nominal_mm=dim.nominal_mm, positive_mm=rng.randint(0, 90),
            negative_mm=rng.randint(0, 90), source="synthetic exception", approved=True,
        )
        first = resolve_tolerance(dim.subject, dim.nominal_mm, pack, dim, context.specification)
        increment = rng.randint(1, 100)
        dim.override.positive_mm += increment
        dim.override.negative_mm += increment
        second = resolve_tolerance(dim.subject, dim.nominal_mm, pack, dim, context.specification)
        assert second.upper_limit_mm - first.upper_limit_mm == increment
        assert first.lower_limit_mm - second.lower_limit_mm == increment


@pytest.mark.parametrize("subject,nominal,actual,expected", [
    (subject, nominal, actual, expected)
    for subjects, examples in (
        (("main_trunk",), ((150, 140, "PASS"), (150, 160, "PASS"), (150, 139.99, "FAIL"),
         (150, 160.01, "FAIL"), (350, 335, "PASS"), (350, 365, "PASS"), (1000, 980, "PASS"),
         (1000, 1020, "PASS"), (3000, 2975, "PASS"), (3000, 3025, "PASS"),
         (6000, 5925, "PASS"), (6000, 6075, "PASS"), (200, 210, "PASS"))),
        (("branch_wire", "single_wire"), ((150, 150, "PASS"), (150, 170, "PASS"),
         (150, 149.99, "FAIL"), (150, 170.01, "FAIL"), (350, 350, "PASS"), (350, 380, "PASS"),
         (350, 349.9, "FAIL"), (350, 380.1, "FAIL"), (1000, 1040, "PASS"),
         (1000, 999.99, "FAIL"), (3000, 3050, "PASS"), (6000, 6000, "REVIEW"))),
        (("clamp_to_clamp",), ((60, 55, "PASS"), (60, 65, "PASS"), (60, 54.99, "FAIL"),
         (60, 65.01, "FAIL"), (350, 345, "PASS"), (350, 355, "PASS"), (1000, 990, "PASS"),
         (1000, 1010, "PASS"), (3000, 2990, "PASS"), (3000, 3010, "PASS"),
         (6000, 6000, "REVIEW"))),
    )
    for subject in subjects
    for nominal, actual, expected in examples
])
def test_fixed_known_answers(dimension_case, subject, nominal, actual, expected):
    assert dimension_case(subject, nominal, actual).status == expected
