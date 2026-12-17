"""Geographic resolution helpers (name → place → coordinates)."""

from app.geo.resolver import (
    Candidate,
    District,
    Entrance,
    adcode_under,
    is_natural_landmark,
    pick_candidate,
    rank_candidates,
    resolve_district,
    resolve_entrance,
    score_poi,
    unique_strong_cities,
)

__all__ = [
    "Candidate",
    "District",
    "Entrance",
    "adcode_under",
    "is_natural_landmark",
    "pick_candidate",
    "rank_candidates",
    "resolve_district",
    "resolve_entrance",
    "score_poi",
    "unique_strong_cities",
]
