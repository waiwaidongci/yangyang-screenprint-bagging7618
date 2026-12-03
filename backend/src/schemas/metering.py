from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.domain.contract import Observation, Parameters
from src.enums import CardState, CardSelection, MeteringBatchState


class MeteringBatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: UUID
    # 精量位数量：主字段 capacity，兼容 slots / slot_count 等交接叫法。
    capacity: int | None = Field(None, ge=1, le=200)
    slots: int | None = Field(None, ge=1, le=200)
    slot_count: int | None = Field(None, ge=1, le=200)
    seed: int | None = Field(None, ge=0, le=2**63 - 1, description="抽签种子；缺省使用固定演示种子。")
    bucket_width: int = Field(20, ge=5, le=100, description="残墨档宽度（残墨百分比点）。")
    members: int = Field(24, ge=12, le=50, description="计算成员预报分歧所用的袋装成员数。")
    # 兼容与 POST /api/runs 一致的 parameters 包裹写法。
    parameters: Parameters | None = None
    name: str | None = Field(None, min_length=1, max_length=120)
    shift: str | None = Field(None, min_length=1, max_length=40)

    @model_validator(mode="after")
    def _require_capacity(self):
        if self.capacity is None and self.slots is None and self.slot_count is None:
            raise ValueError("capacity（精量位数量）为必填项。")
        return self

    @property
    def effective_capacity(self) -> int:
        return int(self.capacity or self.slots or self.slot_count)

    @property
    def effective_members(self) -> int:
        return self.parameters.members if self.parameters is not None else self.members


class ArrivalInput(BaseModel):
    """同批到达的新档候选版（新回收网版观测行）。"""
    model_config = ConfigDict(extra="forbid")
    rows: list[Observation] = Field(min_length=1, max_length=500)
    seed: int | None = Field(None, ge=0, le=2**63 - 1)


class ClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    shift: str | None = Field(None, min_length=1, max_length=40)


class MeasurementInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    actual_strip_ml: float = Field(..., ge=0, le=650, description="精量位实测耗液量（毫升）。")
    note: str | None = Field(None, min_length=1, max_length=300)


class CardItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: UUID
    batch_id: UUID
    position: int
    sample_id: str
    tier_key: str
    tier_index: int
    tier_label: str
    selection: CardSelection
    disagreement_score: float | None = None
    draw_detail: dict[str, Any] = Field(default_factory=dict)
    state: CardState
    claim_key: str | None = None
    claim_shift: str | None = None
    claimed_by: str | None = None
    claimed_at: datetime | None = None
    actual_strip_ml: float | None = None
    measurement_note: str | None = None
    measured_by: str | None = None
    measured_at: datetime | None = None
    void_reason: str | None = None
    created_at: datetime


class DeferredTierItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: UUID
    batch_id: UUID
    tier_key: str
    tier_index: int
    tier_low: float
    tier_high: float
    reason: Literal["capacity_shortage", "slots_full_claimed"]
    status: Literal["pending", "allocated"]
    resolved_batch_id: UUID | None = None
    resolved_card_id: UUID | None = None
    created_at: datetime
    resolved_at: datetime | None = None


class BatchItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: UUID
    code: str
    name: str | None = None
    dataset_id: UUID
    dataset_name: str | None = None
    created_by: str | None = None
    capacity: int
    bucket_width: int
    seed: int
    parameters: dict[str, Any]
    state: MeteringBatchState
    shift_label: str | None = None
    card_total: int = 0
    lottery_total: int = 0
    measured_total: int = 0
    created_at: datetime
    sealed_at: datetime | None = None
    training_dataset_id: UUID | None = None
    training_run_id: UUID | None = None
    training_submitted_at: datetime | None = None


class BatchDetail(BatchItem):
    candidate_count: int = 0
    arrival_count: int = 0
    tier_count: int = 0
    tier_summary: list[dict[str, Any]] = Field(default_factory=list)
    deferred: list[DeferredTierItem] = Field(default_factory=list)
    cards: list[CardItem] = Field(default_factory=list)
    training: dict[str, Any] | None = None


class TrainingCardTrace(BaseModel):
    model_config = ConfigDict(extra="allow")
    card_id: UUID
    position: int
    sample_id: str
    tier_key: str
    tier_label: str
    selection: CardSelection
    actual_strip_ml: float
    measured_at: datetime | None = None
    entered_training: bool = True
    training_row_id: str
    value_matches: bool = True


class TrainingReadback(BaseModel):
    model_config = ConfigDict(extra="allow")
    batch_id: UUID
    batch_code: str
    batch_state: MeteringBatchState
    source_dataset_id: UUID
    source_dataset_sha256: str | None = None
    training_dataset_id: UUID | None = None
    training_dataset_name: str | None = None
    training_dataset_sha256: str | None = None
    training_run_id: UUID | None = None
    training_run_state: str | None = None
    training_run_metrics: dict[str, Any] | None = None
    actual_card_count: int = 0
    cards: list[TrainingCardTrace] = Field(default_factory=list)
