"""TLAS threat-level config — colored-circle coverage."""

from app.models.tlas import ThreatLevel, TLAS_CONFIG


def test_every_level_has_a_colored_circle():
    for level in ThreatLevel:
        cfg = TLAS_CONFIG[level]
        assert cfg.get("circle"), f"{level} is missing a circle emoji"


def test_circles_are_distinct_across_levels():
    circles = {TLAS_CONFIG[level]["circle"] for level in ThreatLevel}
    assert len(circles) == len(ThreatLevel), "two levels share a circle emoji"
