"""Pure unit tests for bracket seeding, progression, and planning (no mocks, no DB)."""

import ast
import dataclasses
import uuid
from pathlib import Path

import pytest

from backend.services.bracket import (
    PlannedMatch,
    _num_rounds,
    generate_seeded_bracket,
    next_slot,
    plan_bracket,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BRACKET_MODULE = REPO_ROOT / "backend" / "services" / "bracket.py"


def _ids(count: int) -> list[uuid.UUID]:
    return [uuid.UUID(int=i + 1) for i in range(count)]


class TestModulePurity:
    def test_bracket_module_has_no_sqlalchemy_or_session_imports(self):
        tree = ast.parse(BRACKET_MODULE.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("sqlalchemy")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith("sqlalchemy")
                assert not module.startswith("backend.db")
                for alias in node.names:
                    assert alias.name != "AsyncSession"


class TestGenerateSeededBracketExactOrder:
    @pytest.mark.parametrize(
        "size, expected",
        [
            (2, [(1, 2)]),
            (4, [(1, 4), (2, 3)]),
            (8, [(1, 8), (4, 5), (2, 7), (3, 6)]),
            (
                16,
                [
                    (1, 16),
                    (8, 9),
                    (4, 13),
                    (5, 12),
                    (2, 15),
                    (7, 10),
                    (3, 14),
                    (6, 11),
                ],
            ),
            (
                32,
                [
                    (1, 32),
                    (8, 25),
                    (4, 29),
                    (5, 28),
                    (2, 31),
                    (7, 26),
                    (3, 30),
                    (6, 27),
                    (16, 17),
                    (9, 24),
                    (13, 20),
                    (12, 21),
                    (15, 18),
                    (10, 23),
                    (14, 19),
                    (11, 22),
                ],
            ),
            (
                64,
                [
                    (1, 64),
                    (8, 57),
                    (4, 61),
                    (5, 60),
                    (2, 63),
                    (7, 58),
                    (3, 62),
                    (6, 59),
                    (16, 49),
                    (9, 56),
                    (13, 52),
                    (12, 53),
                    (15, 50),
                    (10, 55),
                    (14, 51),
                    (11, 54),
                    (32, 33),
                    (25, 40),
                    (29, 36),
                    (28, 37),
                    (31, 34),
                    (26, 39),
                    (30, 35),
                    (27, 38),
                    (17, 48),
                    (24, 41),
                    (20, 45),
                    (21, 44),
                    (18, 47),
                    (23, 42),
                    (19, 46),
                    (22, 43),
                ],
            ),
        ],
    )
    def test_exact_pairings_and_order(self, size, expected):
        assert generate_seeded_bracket(size) == expected


class TestNextSlot:
    @pytest.mark.parametrize(
        "round_num, position, expected",
        [
            (1, 0, (2, 0, "a")),
            (1, 1, (2, 0, "b")),
            (1, 2, (2, 1, "a")),
            (1, 3, (2, 1, "b")),
            (2, 4, (3, 2, "a")),
            (2, 5, (3, 2, "b")),
            (5, 1, (6, 0, "b")),
        ],
    )
    def test_progression_round_position_and_side(self, round_num, position, expected):
        assert next_slot(round_num, position) == expected


class TestPlanBracket:
    def test_planned_match_is_frozen(self):
        match = PlannedMatch(round=1, position=0)
        with pytest.raises(dataclasses.FrozenInstanceError):
            match.is_bye = True  # type: ignore[misc]

    @pytest.mark.parametrize("size", [8, 16, 32, 64])
    def test_full_bracket_all_four_sizes(self, size):
        films = _ids(size)
        plan = plan_bracket(size, films)

        assert len(plan) == size - 1
        num_rounds = _num_rounds(size)

        for rnd in range(1, num_rounds + 1):
            round_matches = [m for m in plan if m.round == rnd]
            assert [m.position for m in round_matches] == list(range(size // (2**rnd)))

        round1 = [m for m in plan if m.round == 1]
        pairings = generate_seeded_bracket(size)
        for pos, (seed_a, seed_b) in enumerate(pairings):
            assert round1[pos] == PlannedMatch(
                round=1,
                position=pos,
                movie_a_id=films[seed_a - 1],
                movie_b_id=films[seed_b - 1],
                winner_movie_id=None,
                is_bye=False,
            )

        later = [m for m in plan if m.round >= 2]
        assert all(
            m.movie_a_id is None
            and m.movie_b_id is None
            and m.winner_movie_id is None
            and not m.is_bye
            for m in later
        )

    @pytest.mark.parametrize("size", [8, 16, 32, 64])
    def test_half_filled_bracket_all_four_sizes(self, size):
        films = _ids(size // 2)
        plan = plan_bracket(size, films)
        by_key = {(m.round, m.position): m for m in plan}

        round1 = [m for m in plan if m.round == 1]
        assert len(round1) == size // 2
        assert all(
            m.is_bye
            and m.movie_a_id is not None
            and m.movie_b_id is None
            and m.winner_movie_id == m.movie_a_id
            for m in round1
        )

        # Every round-2 match has both slots filled by the exact round-1 bye winners.
        round2 = [m for m in plan if m.round == 2]
        assert len(round2) == size // 4
        for pos, r2_match in enumerate(round2):
            assert r2_match.movie_a_id == by_key[(1, 2 * pos)].winner_movie_id
            assert r2_match.movie_b_id == by_key[(1, 2 * pos + 1)].winner_movie_id
            assert r2_match.winner_movie_id is None
            assert not r2_match.is_bye

        later = [m for m in plan if m.round >= 3]
        assert all(
            m.movie_a_id is None and m.movie_b_id is None and not m.is_bye
            for m in later
        )

    def test_five_films_in_eight_places_each_bye_in_exact_round_two_slot(self):
        # Round-1 pairings for 8: (1,8)[0], (4,5)[1], (2,7)[2], (3,6)[3]
        # Byes: seed 1 at pos 0 -> R2 pos 0 side a;
        #       seed 2 at pos 2 -> R2 pos 1 side a;
        #       seed 3 at pos 3 -> R2 pos 1 side b.
        # Real: seed 4 vs seed 5 at pos 1 -> R2 pos 0 side b stays empty.
        films = _ids(5)
        by_key = {(m.round, m.position): m for m in plan_bracket(8, films)}

        assert by_key[(1, 0)] == PlannedMatch(
            round=1, position=0, movie_a_id=films[0], winner_movie_id=films[0], is_bye=True
        )
        assert by_key[(1, 1)] == PlannedMatch(
            round=1, position=1, movie_a_id=films[3], movie_b_id=films[4]
        )
        assert by_key[(1, 2)] == PlannedMatch(
            round=1, position=2, movie_a_id=films[1], winner_movie_id=films[1], is_bye=True
        )
        assert by_key[(1, 3)] == PlannedMatch(
            round=1, position=3, movie_a_id=films[2], winner_movie_id=films[2], is_bye=True
        )

        assert by_key[(2, 0)] == PlannedMatch(
            round=2, position=0, movie_a_id=films[0], movie_b_id=None
        )
        assert by_key[(2, 1)] == PlannedMatch(
            round=2, position=1, movie_a_id=films[1], movie_b_id=films[2]
        )
        assert by_key[(3, 0)] == PlannedMatch(round=3, position=0)

    def test_partial_sixteen_bracket_places_even_and_odd_bye_slots(self):
        # 11 films in 16 -> seeds 1..5 get byes at positions 0, 2, 3, 4, 6:
        #   pos 0 (seed 1) -> R2 pos 0 side a   (pos 1 is 8v9 real -> side b None)
        #   pos 2 (seed 4) -> R2 pos 1 side a
        #   pos 3 (seed 5) -> R2 pos 1 side b
        #   pos 4 (seed 2) -> R2 pos 2 side a   (pos 5 is 7v10 real -> side b None)
        #   pos 6 (seed 3) -> R2 pos 3 side a   (pos 7 is 6v11 real -> side b None)
        films = _ids(11)
        by_key = {(m.round, m.position): m for m in plan_bracket(16, films)}

        assert by_key[(2, 0)] == PlannedMatch(
            round=2, position=0, movie_a_id=films[0], movie_b_id=None
        )
        assert by_key[(2, 1)] == PlannedMatch(
            round=2, position=1, movie_a_id=films[3], movie_b_id=films[4]
        )
        assert by_key[(2, 2)] == PlannedMatch(
            round=2, position=2, movie_a_id=films[1], movie_b_id=None
        )
        assert by_key[(2, 3)] == PlannedMatch(
            round=2, position=3, movie_a_id=films[2], movie_b_id=None
        )

    def test_rejects_pool_below_half_bracket(self):
        with pytest.raises(ValueError, match="Bracket size 8 needs at least 4 films, got 3"):
            plan_bracket(8, _ids(3))

    def test_rejects_unsupported_size(self):
        with pytest.raises(ValueError, match="Unsupported bracket size"):
            plan_bracket(12, _ids(12))
