"""纯领域规则测试：残墨分档、抽签、分歧选版与顺延优先级。

不依赖 PostgreSQL/Redis；可直接 `pytest backend/tests` 或
`PYTHONPATH=backend pytest backend/tests/test_metering_planner.py` 运行。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.domain import metering as m  # noqa: E402


def _row(i, residue, observed=0, strip=0.0):
    return {
        "id": f"plate-{i:03d}", "mesh_area_cm2": 1000.0 + i * 10,
        "residue_pct": float(residue), "dry_minutes": 30.0,
        "strip_ml": strip, "observed": observed,
    }


def test_tier_bucketing_boundaries_and_last_closed_bucket():
    assert m.tier_for_residue(0, 20).key == "residue_0_20"
    assert m.tier_for_residue(19.9, 20).key == "residue_0_20"
    assert m.tier_for_residue(20, 20).key == "residue_20_40"
    assert m.tier_for_residue(79.9, 20).key == "residue_60_80"
    assert m.tier_for_residue(80, 20).key == "residue_80_100"
    assert m.tier_for_residue(100, 20).key == "residue_80_100"
    assert m.tier_for_residue(100, 25).key == "residue_75_100"


def test_each_tier_gets_one_lottery_seat_first():
    rows = [_row(i, r) for i, r in enumerate([5, 25, 45, 65, 95])]
    scores = {row["id"]: float(i) for i, row in enumerate(rows)}
    plan = m.plan_slots(rows, scores, capacity=10, width=20, seed=1)
    lottery = [a for a in plan.assignments if a.selection == m.LOTTERY]
    assert {a.tier_key for a in lottery} == {
        "residue_0_20", "residue_20_40", "residue_40_60",
        "residue_60_80", "residue_80_100",
    }
    assert [a.position for a in lottery] == [1, 2, 3, 4, 5]
    assert len({a.sample_id for a in plan.assignments}) == len(plan.assignments)


def test_disagreement_seats_follow_score_desc_and_skip_lottery_picks():
    rows = [_row(i, r) for i, r in enumerate([5, 6, 25, 26, 45])]
    scores = {row["id"]: 10.0 - i for i, row in enumerate(rows)}
    plan = m.plan_slots(rows, scores, capacity=4, width=20, seed=3)
    disagreement = [a for a in plan.assignments if a.selection == m.DISAGREEMENT]
    assert len(disagreement) == 1  # 3 tiers present? residues 5,6 -> t0; 25,26 -> t1; 45 -> t2 => 3 lottery
    lottery_samples = {a.sample_id for a in plan.assignments if a.selection == m.LOTTERY}
    assert disagreement[0].sample_id not in lottery_samples
    # The fill picks the highest-scored non-lottery plate.
    assert disagreement[0].score == max(
        s for rid, s in scores.items() if rid not in lottery_samples)


def test_capacity_shortage_records_unmet_tiers():
    rows = [_row(i, r) for i, r in enumerate([5, 25, 45, 65, 95])]
    plan = m.plan_slots(rows, {}, capacity=3, width=20, seed=1)
    assert len(plan.assignments) == 3
    assert [t.key for t in plan.unmet_tiers] == ["residue_60_80", "residue_80_100"]


def test_priority_tiers_seated_before_others_and_deterministic():
    rows = [_row(i, r) for i, r in enumerate([5, 25, 45, 65, 95])]
    first = m.plan_slots(rows, {}, capacity=5, width=20, seed=7,
                         priority_tier_keys=["residue_80_100"])
    second = m.plan_slots(rows, {}, capacity=5, width=20, seed=7,
                          priority_tier_keys=["residue_80_100"])
    assert first.assignments[0].tier_key == "residue_80_100"
    assert [(a.position, a.sample_id, a.selection) for a in first.assignments] == \
           [(a.position, a.sample_id, a.selection) for a in second.assignments]


def test_lottery_is_seed_dependent_but_order_independent_of_input():
    rows_a = [_row(i, r) for i, r in enumerate([95, 65, 45, 25, 5])]
    rows_b = list(reversed(rows_a))
    pa = m.plan_slots(rows_a, {}, capacity=5, width=20, seed=99)
    pb = m.plan_slots(rows_b, {}, capacity=5, width=20, seed=99)
    assert [a.sample_id for a in pa.assignments] == [a.sample_id for a in pb.assignments]
    p_other = m.plan_slots(rows_a, {}, capacity=5, width=20, seed=100)
    # Different seed may (not must) differ; the draw detail always records the seed.
    assert all(a.draw_detail.get("seed") == 99 for a in pa.assignments if a.selection == m.LOTTERY)
    assert p_other.assignments[0].draw_detail["seed"] == 100


def test_replacement_draw_seed_stable_and_in_range():
    s1 = m.replacement_draw_seed(42, 1, 3)
    s2 = m.replacement_draw_seed(42, 1, 3)
    s3 = m.replacement_draw_seed(42, 2, 3)
    assert s1 == s2 and 0 <= s1 < m.MAX_SEED
    assert s3 != s1


def test_ensemble_disagreement_returns_per_candidate_spread():
    rng_rows = []
    for i in range(24):
        rng_rows.append(_row(
            i, residue=(i * 7) % 80, observed=1,
            strip=40 + 0.03 * (500 + i * 120) + 0.02 * ((i * 7) % 80) ** 2 + (i % 4) * 6))
    candidates = [_row(100 + i, residue=10 + i * 5) for i in range(6)]
    scores = m.ensemble_disagreement(rng_rows, candidates, members=4)
    assert set(scores) == {row["id"] for row in candidates}
    assert all(isinstance(v, float) and v >= 0 for v in scores.values())


def test_disagreement_requires_varied_history():
    rows = [_row(i, 10 + i, observed=1, strip=100.0) for i in range(10)]
    with pytest.raises(ValueError):
        m.ensemble_disagreement(rows, rows[:2], members=4)
