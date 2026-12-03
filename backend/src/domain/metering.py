"""精量位补训的选版规则（纯逻辑，不依赖数据库）。

规则对应退版房的交接约定：

* 残墨档按 ``residue_pct`` 等宽分档，每个档保留一个精量位做确定性抽签；
* 其余精量位给袋装（Bagging）成员预报分歧最大的待测网版；
* 抽签使用可复现的随机种子，且按网版编码排序后抽取，与输入顺序无关；
* 同一批内一张牌只占一个位置、一个版，选版结果天然去重。
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

import numpy as np

from src.domain import algorithm
from src.domain.numeric import matrix, number

DEFAULT_BUCKET_WIDTH = 20
DEFAULT_SEED = 20261202
MAX_SEED = 2**63 - 1

LOTTERY = "lottery"
DISAGREEMENT = "disagreement"


@dataclass(frozen=True)
class Tier:
    key: str
    index: int
    low: float
    high: float
    label: str

    def as_dict(self) -> dict:
        return {"tier_key": self.key, "tier_index": self.index,
                "low": self.low, "high": self.high, "label": self.label}


def tier_for_residue(residue_pct: float, width: int = DEFAULT_BUCKET_WIDTH) -> Tier:
    """把残墨百分比归入等宽档；100% 归入最后一档（右端闭区间）。"""
    width = int(width)
    if not 5 <= width <= 100:
        raise ValueError("bucket_width must be between 5 and 100.")
    value = float(residue_pct)
    if not 0.0 <= value <= 100.0:
        raise ValueError("residue_pct must be within 0 and 100.")
    tier_count = math.ceil(100.0 / width)
    index = min(int(math.floor(value / width)), tier_count - 1)
    low = index * width
    high = min(100.0, (index + 1) * width)
    return Tier(
        key=f"residue_{int(low)}_{int(high)}",
        index=index,
        low=float(low),
        high=float(high),
        label=f"残墨档 {int(low)}–{int(high)}%",
    )


def group_by_tier(rows: list[dict], width: int = DEFAULT_BUCKET_WIDTH) -> dict[str, dict]:
    """返回 ``{tier_key: {"tier": Tier, "rows": [...按 id 排序]}}``。"""
    groups: dict[str, dict] = {}
    for row in rows:
        tier = tier_for_residue(row["residue_pct"], width)
        bucket = groups.setdefault(tier.key, {"tier": tier, "rows": []})
        bucket["rows"].append(row)
    for bucket in groups.values():
        bucket["rows"].sort(key=lambda row: str(row["id"]))
    return groups


def ensemble_disagreement(training_rows: list[dict], candidate_rows: list[dict],
                          members: int, *, use_observed: bool = True) -> dict[str, float]:
    """用既有袋装样条回归在已实耗观测上拟合，返回候选版各成员预报标准差。

    分歧越大说明袋装成员对该版耗液量越没有共识，越值得占用精量位补测。
    ``use_observed=False`` 时退化为用全部行（含零实耗待补测行）拟合，
    仅供缺少历史实耗的批次保证选版流程可用（此时分歧可能退化为同序）。
    """
    if not candidate_rows:
        return {}
    features = matrix(training_rows, algorithm.FEATURES)
    volumes = matrix(training_rows, ["strip_ml"]).ravel()
    if use_observed:
        fit_indices = np.array(
            [i for i, row in enumerate(training_rows) if int(row.get("observed", 0)) == 1],
            dtype=int,
        )
        if len(fit_indices) < 8 or np.ptp(volumes[fit_indices]) < 4:
            raise ValueError("At least 8 varied completed samples are required to rank ensemble disagreement.")
    else:
        fit_indices = np.arange(len(training_rows), dtype=int)
    model = algorithm.fit_model(features, volumes, fit_indices, int(members))
    candidate_features = matrix(candidate_rows, algorithm.FEATURES)
    member_predictions = np.asarray(
        [member.predict(candidate_features) for member in model.estimators_], dtype=float
    )
    spread = member_predictions.std(axis=0)
    return {row["id"]: number(float(score)) for row, score in zip(candidate_rows, spread)}


def draw_lottery(tier_rows: list[dict], seed: int) -> tuple[dict, dict]:
    """在一个残墨档内做一次可复现抽签，返回 (选中行, 抽签明细)。"""
    ordered = sorted(tier_rows, key=lambda row: str(row["id"]))
    rng = random.Random(int(seed) % (2**32))
    picked = rng.choice(ordered)
    detail = {
        "method": "seeded_uniform_draw",
        "seed": int(seed),
        "candidate_count": len(ordered),
        "candidate_ids": [str(row["id"]) for row in ordered],
    }
    return picked, detail


@dataclass
class Assignment:
    position: int
    sample_id: str
    tier_key: str
    tier_index: int
    tier_label: str
    selection: str
    score: float | None
    draw_detail: dict = field(default_factory=dict)


@dataclass
class PlanResult:
    assignments: list[Assignment]
    unmet_tiers: list[Tier]
    tier_keys: list[str]


def plan_slots(
    candidate_rows: list[dict],
    scores: dict[str, float],
    capacity: int,
    width: int = DEFAULT_BUCKET_WIDTH,
    seed: int = DEFAULT_SEED,
    priority_tier_keys: tuple[str, ...] | list[str] = (),
) -> PlanResult:
    """把有限精量位分配给候选版。

    1. 每个出现的残墨档先占一个抽签位；``priority_tier_keys``（上个班顺延的档）
       排在最前，兑现“下个班优先补测”。
    2. 剩余位置按袋装分歧分降序、编码升序补齐，抽签中选的版不重复占位。
    3. 容量不足以覆盖全部档时，未得位的档放入 ``unmet_tiers`` 顺延。
    """
    capacity = int(capacity)
    if capacity < 1:
        raise ValueError("capacity must be at least 1.")
    groups = group_by_tier(candidate_rows, width)
    tier_keys_sorted = sorted(groups, key=lambda key: (groups[key]["tier"].index, key))
    ordered_keys: list[str] = []
    for key in (*priority_tier_keys, *tier_keys_sorted):
        if key in groups and key not in ordered_keys:
            ordered_keys.append(key)

    rng = random.Random(int(seed) % (2**32))
    assignments: list[Assignment] = []
    used_samples: set[str] = set()
    unmet: list[Tier] = []
    position = 0

    for key in ordered_keys:
        tier: Tier = groups[key]["tier"]
        if position >= capacity:
            unmet.append(tier)
            continue
        ordered_rows = groups[key]["rows"]
        picked = rng.choice(ordered_rows)
        position += 1
        used_samples.add(str(picked["id"]))
        assignments.append(Assignment(
            position=position,
            sample_id=str(picked["id"]),
            tier_key=tier.key,
            tier_index=tier.index,
            tier_label=tier.label,
            selection=LOTTERY,
            score=None,
            draw_detail={"method": "seeded_uniform_draw", "seed": int(seed),
                         "rng": "batch_lottery", "candidate_count": len(ordered_rows)},
        ))

    remaining = capacity - position
    ranked = sorted(
        candidate_rows,
        key=lambda row: (-float(scores.get(str(row["id"]), 0.0)), str(row["id"])),
    )
    for row in ranked:
        if remaining <= 0:
            break
        sample_id = str(row["id"])
        if sample_id in used_samples:
            continue
        tier = tier_for_residue(row["residue_pct"], width)
        position += 1
        remaining -= 1
        used_samples.add(sample_id)
        assignments.append(Assignment(
            position=position,
            sample_id=sample_id,
            tier_key=tier.key,
            tier_index=tier.index,
            tier_label=tier.label,
            selection=DISAGREEMENT,
            score=scores.get(sample_id),
        ))

    return PlanResult(
        assignments=assignments,
        unmet_tiers=unmet,
        tier_keys=list(tier_keys_sorted),
    )


def replacement_draw_seed(batch_seed: int, arrival_seq: int, tier_index: int) -> int:
    """同批新档抽签的派生种子，保证多次到档也可复现。"""
    return (int(batch_seed) + int(arrival_seq) * 7919 + int(tier_index) * 131) % MAX_SEED


METERING_WORKFLOW = {
    "resource": "/api/metering-batches",
    "cards_resource": "/api/metering-cards",
    "deferred_resource": "/api/metering-deferred-tiers",
    "rule": "每个残墨档保留一个精量位做可复现抽签，其余精量位给袋装成员预报分歧最大的待测版；"
            "同批新档优先占用未接牌的位抽签，位满则顺延下个班优先补测；"
            "封批时各档抽签版均有实耗才把本批牌上实耗写入补训观测批次并提交运行；"
            "并发领牌由行锁与 (批,位置)/(批,版) 部分唯一索引保证不重复占用，重试沿用原牌。",
    "tier_bucketing": {"field": "residue_pct", "default_width": DEFAULT_BUCKET_WIDTH,
                       "width_range": [5, 100], "bounds": "[low, high)，100% 归入末档"},
    "selection": {"lottery": "每档一位，按 seed 与排序后的编码确定性抽签",
                  "disagreement": "袋装成员预测标准差降序，抽签中选版不重复占位"},
    "card_states": ["offered", "claimed", "measured", "void"],
    "batch_states": ["open", "sealed"],
    "endpoints": {
        "create_batch": "POST /api/metering-batches",
        "list_batches": "GET /api/metering-batches",
        "batch_detail": "GET /api/metering-batches/{batch_id}",
        "arrivals": "POST /api/metering-batches/{batch_id}/arrivals",
        "seal": "POST /api/metering-batches/{batch_id}/seal",
        "training_readback": "GET /api/metering-batches/{batch_id}/training",
        "batch_cards": "GET /api/metering-batches/{batch_id}/cards",
        "card_detail": "GET /api/metering-cards/{card_id}",
        "claim_card": "POST /api/metering-cards/{card_id}/claim",
        "record_measurement": "PUT /api/metering-cards/{card_id}/measurement",
        "list_deferred": "GET /api/metering-deferred-tiers",
    },
    "aliases": {
        "batches": ["/api/measurement-batches", "/api/precision-metering-batches"],
        "cards": ["/api/measurement-cards", "/api/measure-cards"],
        "deferred": ["/api/deferred-residue-tiers"],
        "seal_actions": ["/{batch_id}/close", "/{batch_id}/finalize"],
        "training_actions": ["/{batch_id}/train", "/{batch_id}/retrain"],
        "readback_aliases": ["/{batch_id}/training-readback", "/{batch_id}/lineage"],
    },
    "seal_gate": "每个 selection=lottery 的有效牌 state=measured 且 actual_strip_ml 非空",
    "training_lineage": "封批生成 metering-<batch_code> 观测批次（源批次行 + 牌实耗回写）并提交 /api/runs 运行；"
                        "GET .../training 逐张牌回读入训实耗与数值一致性。",
}

