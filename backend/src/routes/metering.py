"""精量位补训工作流：精量批、量液牌、顺延档与按批回读。"""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Header, Query

from src.enums import Role
from src.principal import current_user, require
from src.schemas.metering import (
    ArrivalInput,
    BatchDetail,
    BatchItem,
    CardItem,
    ClaimInput,
    DeferredTierItem,
    MeasurementInput,
    MeteringBatchCreate,
    TrainingReadback,
)
from src.services import metering as service

batches_router = APIRouter(tags=["Precision metering batches"])
cards_router = APIRouter(tags=["Measurement cards"])
deferred_router = APIRouter(tags=["Deferred residue tiers"])

analyst = Depends(require(Role.ANALYST))
reader = Depends(current_user)


# ---------------------------------------------------------------------------
# 精量批
# ---------------------------------------------------------------------------

@batches_router.post("", response_model=BatchDetail, status_code=201)
def create_batch(data: MeteringBatchCreate, user=analyst):
    return service.create_batch(data, user["id"])


@batches_router.get("", response_model=list[BatchItem])
def list_batches(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=reader,
):
    return service.list_batches(limit, offset)


@batches_router.get("/{batch_id}", response_model=BatchDetail)
def get_batch(batch_id: UUID, _user=reader):
    return service.batch_detail(batch_id)


@batches_router.post("/{batch_id}/arrivals", response_model=BatchDetail)
@batches_router.post("/{batch_id}/tiers", response_model=BatchDetail)
@batches_router.post("/{batch_id}/candidates", response_model=BatchDetail)
def arrive(batch_id: UUID, data: ArrivalInput, user=analyst):
    """同批到达新残墨档：未接牌的位先抽签，满了顺延下个班优先补测。"""
    return service.arrive_tiers(batch_id, data, user["id"])


@batches_router.post("/{batch_id}/seal", response_model=BatchDetail)
@batches_router.post("/{batch_id}/close", response_model=BatchDetail)
@batches_router.post("/{batch_id}/finalize", response_model=BatchDetail)
@batches_router.post("/{batch_id}/complete", response_model=BatchDetail)
def seal(batch_id: UUID, user=analyst):
    """封批：各档抽签版都有实耗后，把本批牌上的实耗交去补训。"""
    return service.seal_batch(batch_id, user["id"])


@batches_router.post("/{batch_id}/train", response_model=TrainingReadback)
@batches_router.post("/{batch_id}/retrain", response_model=TrainingReadback)
@batches_router.post("/{batch_id}/submit-training", response_model=TrainingReadback)
def submit_training(batch_id: UUID, user=analyst):
    """交训动作：先按封批门槛封批并把牌上实耗提交补训（已封批则幂等沿用），再回读牌级血缘。"""
    service.seal_batch(batch_id, user["id"])
    return service.training_readback(batch_id)


@batches_router.get("/{batch_id}/training", response_model=TrainingReadback)
@batches_router.get("/{batch_id}/training-readback", response_model=TrainingReadback)
@batches_router.get("/{batch_id}/lineage", response_model=TrainingReadback)
def training_readback(batch_id: UUID, _user=reader):
    """按批回读：入训实耗凭哪张牌。"""
    return service.training_readback(batch_id)


@batches_router.get("/{batch_id}/cards", response_model=list[CardItem])
def batch_cards(batch_id: UUID, _user=reader):
    return service.batch_detail(batch_id)["cards"]


# ---------------------------------------------------------------------------
# 量液牌
# ---------------------------------------------------------------------------

@cards_router.get("/{card_id}", response_model=CardItem)
def get_card(card_id: UUID, _user=reader):
    return service.get_card(card_id)


@cards_router.post("/{card_id}/claim", response_model=CardItem)
@cards_router.post("/{card_id}/accept", response_model=CardItem)
@cards_router.post("/{card_id}/take", response_model=CardItem)
def claim_card(
    card_id: UUID,
    data: ClaimInput | None = Body(None),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=analyst,
):
    """交班并发领牌：行锁 + 部分唯一索引保证版和位置不重复占用；重试沿用原牌。"""
    return service.claim_card(card_id, user["id"], idempotency_key, data.shift if data else None)


@cards_router.put("/{card_id}/measurement", response_model=CardItem)
@cards_router.post("/{card_id}/measurement", response_model=CardItem)
@cards_router.post("/{card_id}/measure", response_model=CardItem)
@cards_router.post("/{card_id}/record-actual", response_model=CardItem)
def record_measurement(card_id: UUID, data: MeasurementInput, user=analyst):
    """接牌后照做：录入该牌对应网版的实耗耗液量。"""
    return service.record_measurement(card_id, user["id"], data)


# ---------------------------------------------------------------------------
# 顺延档（下个班优先补测）
# ---------------------------------------------------------------------------

@deferred_router.get("", response_model=list[DeferredTierItem])
def list_deferred(
    status: Annotated[str | None, Query(pattern="^(pending|allocated)$")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=reader,
):
    return service.list_deferred(status, limit, offset)
