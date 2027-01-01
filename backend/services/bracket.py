"""Pure tournament bracket seeding, planning, and slot progression."""

from __future__ import annotations

import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

SlotSide = Literal["a", "b"]


@dataclass(frozen=True)
class PlannedMatch:
    """A match in a planned bracket before persistence."""

    round: int
    position: int
    movie_a_id: uuid.UUID | None = None
    movie_b_id: uuid.UUID | None = None
    winner_movie_id: uuid.UUID | None = None
    is_bye: bool = False


def generate_seeded_bracket(n: int) -> list[tuple[int, int]]:
    """Generate standard tournament seeding for n participants.

    Returns list of (seed_a, seed_b) tuples for round 1.
    Seeds are 1-indexed.
    """
    if n == 2:
        return [(1, 2)]
    if n == 4:
        return [(1, 4), (2, 3)]
    if n == 8:
        return [(1, 8), (4, 5), (2, 7), (3, 6)]
    if n == 16:
        return [
            (1, 16),
            (8, 9),
            (4, 13),
            (5, 12),
            (2, 15),
            (7, 10),
            (3, 14),
            (6, 11),
        ]
    if n == 32:
        top = generate_seeded_bracket(16)
        return [(a, 33 - a) for a, _ in top] + [(b, 33 - b) for _, b in top]
    if n == 64:
        top = generate_seeded_bracket(32)
        return [(a, 65 - a) for a, _ in top] + [(b, 65 - b) for _, b in top]
    raise ValueError(f"Unsupported bracket size: {n}")


def _num_rounds(bracket_size: int) -> int:
    return int(math.log2(bracket_size))


def next_slot(round: int, position: int) -> tuple[int, int, SlotSide]:
    """Return ``(round, position, side)`` of the slot this match's winner fills."""
    return round + 1, position // 2, "a" if position % 2 == 0 else "b"


def plan_bracket(
    bracket_size: int, seeded_movie_ids: Sequence[uuid.UUID]
) -> list[PlannedMatch]:
    """Plan every match of every round, with round-1 byes resolved into round 2."""
    pairings = generate_seeded_bracket(bracket_size)
    actual_films = len(seeded_movie_ids)
    if actual_films * 2 < bracket_size:
        raise ValueError(
            f"Bracket size {bracket_size} needs at least {bracket_size // 2} films, "
            f"got {actual_films}"
        )

    num_rounds = _num_rounds(bracket_size)
    matches: list[PlannedMatch] = []
    advanced: dict[tuple[int, int], dict[SlotSide, uuid.UUID]] = {}

    for position, (seed_a, seed_b) in enumerate(pairings):
        if seed_a <= actual_films and seed_b <= actual_films:
            planned = PlannedMatch(
                round=1,
                position=position,
                movie_a_id=seeded_movie_ids[seed_a - 1],
                movie_b_id=seeded_movie_ids[seed_b - 1],
            )
        else:
            bye_seed = seed_a if seed_a <= actual_films else seed_b
            winner_id = seeded_movie_ids[bye_seed - 1]
            planned = PlannedMatch(
                round=1,
                position=position,
                movie_a_id=winner_id,
                winner_movie_id=winner_id,
                is_bye=True,
            )
            next_round, next_pos, side = next_slot(1, position)
            advanced.setdefault((next_round, next_pos), {})[side] = winner_id

        matches.append(planned)

    for round_num in range(2, num_rounds + 1):
        matches_in_round = bracket_size // (2**round_num)
        for position in range(matches_in_round):
            slots = advanced.get((round_num, position), {})
            matches.append(
                PlannedMatch(
                    round=round_num,
                    position=position,
                    movie_a_id=slots.get("a"),
                    movie_b_id=slots.get("b"),
                )
            )

    return matches
