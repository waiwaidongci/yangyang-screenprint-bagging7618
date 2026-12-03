"""精量位补训业务编排：建批选版、领牌、实耗、新档顺延、封批交训与回读。"""
from datetime import datetime
from uuid import uuid4

from src.cache import wake_worker
from src.database import pool
from src.domain import metering as domain
from src.domain.contract import Parameters
from src.enums import CardState, DeferredReason
from src.errors import Problem
from src.models import audit, datasets as datasets_model, metering, runs as runs_model, users
from src.schemas.datasets import DatasetInput
from src.schemas.runs import RunInput
from src.services.datasets import prepare


# ---------------------------------------------------------------------------
# 序列化与汇总
# ---------------------------------------------------------------------------

def _card_dict(row) -> dict:
    return dict(row)


def _training_compact(conn, batch) -> dict | None:
    if not batch["training_run_id"]:
        return None
    run = runs_model.retrieve(conn, batch["training_run_id"])
    ds = datasets_model.retrieve(conn, batch["training_dataset_id"]) if batch["training_dataset_id"] else None
    return {
        "training_dataset_id": str(batch["training_dataset_id"]) if batch["training_dataset_id"] else None,
        "training_dataset_name": ds["name"] if ds else None,
        "training_dataset_sha256": ds["checksum"] if ds else None,
        "training_run_id": str(batch["training_run_id"]),
        "training_run_state": run["state"] if run else None,
        "training_submitted_at": batch["training_submitted_at"],
    }


def _source_candidates(source_rows: list[dict]) -> list[dict]:
    pending = [row for row in source_rows if int(row.get("observed", 0)) == 0]
    return pending or list(source_rows)


def _tier_summary(pool_rows, width, cards) -> list[dict]:
    groups = domain.group_by_tier(pool_rows, width)
    lottery_by_key = {
        card["tier_key"]: card
        for card in cards
        if card["selection"] == domain.LOTTERY and card["state"] != CardState.VOID
    }
    summary = []
    for key in sorted(groups, key=lambda k: (groups[k]["tier"].index, k)):
        tier = groups[key]["tier"]
        card = lottery_by_key.get(key)
        summary.append({
            **tier.as_dict(),
            "candidate_count": len(groups[key]["rows"]),
            "lottery_card_id": str(card["id"]) if card else None,
            "lottery_sample_id": card["sample_id"] if card else None,
            "lottery_state": card["state"] if card else None,
            "lottery_actual_strip_ml": card["actual_strip_ml"] if card else None,
        })
    return summary


def batch_detail(batch_id) -> dict:
    with pool.connection() as conn:
        batch = metering.get_batch(conn, batch_id)
        if batch is None:
            raise Problem(404, "metering_batch_missing", "精量批不存在。")
        source = datasets_model.retrieve(conn, batch["dataset_id"])
        cards = metering.active_cards_for_batch(conn, batch_id)
        deferred = metering.deferred_for_batch(conn, batch_id)
        creator = users.by_id(conn, batch["created_by"]) if batch["created_by"] else None
        arrivals = list(batch["candidate_rows"] or [])
        pool_rows = _source_candidates(source["rows"]) + arrivals
        detail = {
            "id": batch["id"],
            "code": batch["code"],
            "name": batch["name"],
            "dataset_id": batch["dataset_id"],
            "dataset_name": source["name"],
            "dataset_sha256": source["checksum"],
            "created_by": creator["username"] if creator else None,
            "created_by_id": str(batch["created_by"]) if batch["created_by"] else None,
            "capacity": batch["capacity"],
            "bucket_width": batch["bucket_width"],
            "seed": batch["seed"],
            "parameters": batch["parameters"],
            "state": batch["state"],
            "shift_label": batch["shift_label"],
            "created_at": batch["created_at"],
            "sealed_at": batch["sealed_at"],
            "training_dataset_id": batch["training_dataset_id"],
            "training_run_id": batch["training_run_id"],
            "training_submitted_at": batch["training_submitted_at"],
            "candidate_count": len(pool_rows),
            "arrival_count": len(arrivals),
            "tier_count": len(domain.group_by_tier(pool_rows, batch["bucket_width"])),
            "card_total": len(cards),
            "lottery_total": sum(c["selection"] == domain.LOTTERY for c in cards),
            "measured_total": sum(c["state"] == CardState.MEASURED for c in cards),
            "tier_summary": _tier_summary(pool_rows, batch["bucket_width"], cards),
            "deferred": [dict(row) for row in deferred],
            "cards": [_card_dict(c) for c in cards],
            "training": _training_compact(conn, batch),
        }
    return detail


def list_batches(limit, offset) -> list[dict]:
    with pool.connection() as conn:
        rows = metering.list_batches(conn, limit, offset)
    result = []
    for row in rows:
        item = dict(row)
        item["created_by"] = row["created_by_name"]
        item["created_by_id"] = str(row["created_by"]) if row["created_by"] else None
        item.pop("created_by_name", None)
        item.pop("candidate_rows", None)
        item.pop("known_tiers", None)
        result.append(item)
    return result


def get_card(card_id) -> dict:
    with pool.connection() as conn:
        card = metering.get_card(conn, card_id)
    if card is None:
        raise Problem(404, "metering_card_missing", "量液牌不存在。")
    return _card_dict(card)


def _tier_from_key(key: str, index: int, label: str) -> domain.Tier:
    _, low_text, high_text = key.split("_")
    return domain.Tier(key=key, index=index, low=float(low_text), high=float(high_text), label=label)


# ---------------------------------------------------------------------------
# 建批与首次分配
# ---------------------------------------------------------------------------

def create_batch(data, actor_id) -> dict:
    with pool.connection() as conn:
        dataset = datasets_model.retrieve(conn, data.dataset_id)
        if dataset is None:
            raise Problem(404, "dataset_missing", "观测批次不存在，无法建立精量批。")
        source_rows = list(dataset["rows"])
        candidates = _source_candidates(source_rows)
        capacity = data.effective_capacity
        members = data.effective_members
        try:
            scores = domain.ensemble_disagreement(source_rows, candidates, members)
        except ValueError as strict_error:
            # 批次缺少足够的已实耗历史时，退化为全量拟合以保证抽签+选版流程可用。
            try:
                scores = domain.ensemble_disagreement(
                    source_rows, candidates, members, use_observed=False)
            except ValueError:
                raise Problem(422, "disagreement_unavailable", str(strict_error)) from None

        seed = data.seed if data.seed is not None else domain.DEFAULT_SEED
        priority = [row["tier_key"] for row in metering.pending_deferred(conn)]
        plan = domain.plan_slots(
            candidates, scores, capacity, data.bucket_width, seed, priority,
        )

        batch = metering.insert_batch(
            conn,
            code=f"MB{datetime.now():%m%d}-{uuid4().hex[:8]}",
            name=data.name,
            dataset_id=data.dataset_id,
            actor_id=actor_id,
            capacity=capacity,
            width=data.bucket_width,
            seed=seed,
            members=members,
            shift=data.shift,
            known_tiers=plan.tier_keys,
        )
        card_ids_by_tier: dict[str, object] = {}
        for assignment in plan.assignments:
            tier = _tier_from_key(assignment.tier_key, assignment.tier_index, assignment.tier_label)
            card = metering.insert_card(
                conn,
                batch_id=batch["id"],
                position=assignment.position,
                sample_id=assignment.sample_id,
                tier=tier,
                selection=assignment.selection,
                score=assignment.score,
                draw_detail=assignment.draw_detail,
            )
            if assignment.selection == domain.LOTTERY:
                card_ids_by_tier[assignment.tier_key] = card["id"]

        for tier in plan.unmet_tiers:
            metering.insert_deferred(conn, batch_id=batch["id"], tier=tier,
                                      reason=DeferredReason.CAPACITY_SHORTAGE.value)

        # 上个班顺延的档若在本批拿到抽签位，立即销项。
        for deferred_row in metering.pending_deferred(conn):
            card_id = card_ids_by_tier.get(deferred_row["tier_key"])
            if card_id is not None:
                metering.allocate_deferred(conn, deferred_row["id"], batch["id"], card_id)

        audit.record(conn, actor_id, "metering.batch_created", batch["id"], {
            "code": batch["code"], "capacity": capacity, "seed": seed,
            "bucket_width": data.bucket_width, "cards": len(plan.assignments),
            "lottery": sum(a.selection == domain.LOTTERY for a in plan.assignments),
            "deferred_tiers": [t.key for t in plan.unmet_tiers],
            "priority_tiers": priority,
        })
        batch_id = batch["id"]
    return batch_detail(batch_id)


# ---------------------------------------------------------------------------
# 领牌（并发安全 + 重试沿用原牌）
# ---------------------------------------------------------------------------

def claim_card(card_id, actor_id, claim_key: str | None, shift: str | None) -> dict:
    with pool.connection() as conn:
        locked = metering.lock_card(conn, card_id)
        if locked is None:
            raise Problem(404, "metering_card_missing", "量液牌不存在。")
        if locked["state"] == CardState.VOID:
            raise Problem(409, "card_voided", "这张牌已被新档抽签位替换，不能再领。")
        if locked["state"] == CardState.OFFERED:
            metering.claim_offered_card(conn, card_id, actor_id, claim_key, shift)
            audit.record(conn, actor_id, "metering.card_claimed", card_id, {
                "batch_id": str(locked["batch_id"]), "position": locked["position"],
                "sample_id": locked["sample_id"], "selection": locked["selection"],
                "claim_key": claim_key,
            })
        elif locked["claimed_by"] == actor_id or (claim_key and locked["claim_key"] == claim_key):
            # 领牌重试：沿用原牌、原占位，不再产生新的占用。
            pass
        else:
            raise Problem(409, "card_already_claimed",
                           "这张量液牌已被其他交班领取；版和位置都不能重复占用。",
                           details={"card_id": str(card_id), "position": locked["position"],
                                    "sample_id": locked["sample_id"], "state": locked["state"]})
        card = metering.get_card(conn, card_id)
    return _card_dict(card)


def record_measurement(card_id, actor_id, data) -> dict:
    with pool.connection() as conn:
        locked = metering.lock_card(conn, card_id)
        if locked is None:
            raise Problem(404, "metering_card_missing", "量液牌不存在。")
        if locked["state"] == CardState.MEASURED:
            same_value = (
                locked["actual_strip_ml"] is not None
                and abs(float(locked["actual_strip_ml"]) - data.actual_strip_ml) < 1e-9
            )
            same_note = data.note is None or locked["measurement_note"] == data.note
            if same_value and same_note:
                metering.replay_measurement(conn, card_id, data.actual_strip_ml, data.note)
            else:
                raise Problem(409, "card_measured", "该牌的实耗已经录入，不能重复或覆盖。")
        elif locked["state"] != CardState.CLAIMED:
            raise Problem(409, "card_not_claimed",
                          "量液牌接了才照做：请先领取这张牌，再录入实耗。",
                          details={"state": locked["state"]})
        else:
            metering.record_measurement(conn, card_id, actor_id,
                                        data.actual_strip_ml, data.note)
            audit.record(conn, actor_id, "metering.measurement_recorded", card_id, {
                "batch_id": str(locked["batch_id"]), "sample_id": locked["sample_id"],
                "actual_strip_ml": data.actual_strip_ml,
            })
        card = metering.get_card(conn, card_id)
    return _card_dict(card)


# ---------------------------------------------------------------------------
# 同批新档到达：未接牌的位先给它抽签；满了顺延下个班优先补测
# ---------------------------------------------------------------------------

def arrive_tiers(batch_id, data, actor_id) -> dict:
    new_rows = [row.model_dump() for row in data.rows]
    with pool.connection() as conn:
        batch = metering.get_batch(conn, batch_id, lock=True)
        if batch is None:
            raise Problem(404, "metering_batch_missing", "精量批不存在。")
        if batch["state"] != "open":
            raise Problem(409, "batch_sealed", "批已封批，不再接收新档。")

        source = datasets_model.retrieve(conn, batch["dataset_id"])
        prior_arrivals = list(batch["candidate_rows"] or [])
        source_ids = {row["id"] for row in source["rows"]}
        prior_ids = {row["id"] for row in prior_arrivals}
        payload_ids = [row["id"] for row in new_rows]
        if len(set(payload_ids)) != len(payload_ids):
            raise Problem(422, "duplicate_arrival_id", "同一次到档的网版编码必须唯一。")
        for row in new_rows:
            if row["id"] in source_ids or row["id"] in prior_ids:
                raise Problem(409, "arrival_id_conflict",
                              f"网版编码 {row['id']} 已在本批候选池中。")

        width = batch["bucket_width"]
        prior_pool = _source_candidates(source["rows"]) + prior_arrivals
        known = set(batch["known_tiers"] or [])
        after_pool = prior_pool + new_rows
        after_groups = domain.group_by_tier(after_pool, width)
        new_keys = [key for key in sorted(
            after_groups, key=lambda k: (after_groups[k]["tier"].index, k)) if key not in known]

        events = []
        next_seq = int(batch["arrival_seq"]) + 1
        for key in new_keys:
            tier = after_groups[key]["tier"]
            # 每处理一个新档都重新取牌，避免刚替换出的抽签位被下一个新档占用。
            active = metering.active_cards_for_batch(conn, batch_id)
            offered = [c for c in active if c["state"] == CardState.OFFERED]
            rep = _choose_replacement(offered)
            if data.seed is not None:
                draw_seed = data.seed + tier.index
            else:
                draw_seed = domain.replacement_draw_seed(batch["seed"], next_seq, tier.index)
            picked, detail = domain.draw_lottery(after_groups[key]["rows"], draw_seed)

            if rep is not None:
                metering.void_card(conn, rep["id"], f"replaced_by_new_tier:{key}")
                card = metering.insert_card(
                    conn,
                    batch_id=batch_id,
                    position=rep["position"],
                    sample_id=str(picked["id"]),
                    tier=tier,
                    selection=domain.LOTTERY,
                    score=None,
                    draw_detail=detail,
                )
                events.append({"tier_key": key, "action": "slot_reassigned",
                               "position": rep["position"], "card_id": str(card["id"]),
                               "sample_id": str(picked["id"]),
                               "replaced_card_id": str(rep["id"]),
                               "replaced_selection": rep["selection"]})
            else:
                deferred = metering.insert_deferred(
                    conn, batch_id=batch_id, tier=tier,
                    reason=DeferredReason.SLOTS_FULL_CLAIMED.value)
                events.append({"tier_key": key, "action": "deferred_next_shift",
                               "deferred_id": str(deferred["id"]),
                               "tier_label": tier.label})

        updated_arrivals = prior_arrivals + new_rows
        metering.update_arrivals(
            conn, batch_id, updated_arrivals,
            sorted(known | set(after_groups.keys())), next_seq)
        audit.record(conn, actor_id, "metering.tier_arrived", batch_id, {
            "rows": len(new_rows), "new_tiers": new_keys, "events": events,
        })
        target_batch_id = batch_id
    return batch_detail(target_batch_id)


def _choose_replacement(offered_cards: list[dict]) -> dict | None:
    """选一个未接牌的位让给新档抽签：优先替换分歧位中分歧最小的牌。"""
    if not offered_cards:
        return None
    disagreement = [c for c in offered_cards
                    if c["selection"] == domain.DISAGREEMENT and c["disagreement_score"] is not None]
    pool = disagreement or offered_cards
    return min(pool, key=lambda c: (
        float(c["disagreement_score"]) if c["disagreement_score"] is not None else 0.0,
        int(c["position"]), str(c["id"])))


def list_deferred(status: str | None, limit: int, offset: int) -> list[dict]:
    with pool.connection() as conn:
        rows = metering.list_deferred(conn, status, limit, offset)
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# 封批门槛 + 实耗交去补训
# ---------------------------------------------------------------------------

def seal_batch(batch_id, actor_id) -> dict:
    with pool.connection() as conn:
        batch = metering.get_batch(conn, batch_id, lock=True)
        if batch is None:
            raise Problem(404, "metering_batch_missing", "精量批不存在。")
        if batch["state"] == "sealed":
            # 封批重试幂等：沿用已生成的训练批次与运行，不重复交训。
            target_batch_id = batch_id
            already_sealed = True
        else:
            already_sealed = False
            cards = metering.active_cards_for_batch(conn, batch_id)
            lottery_cards = [c for c in cards if c["selection"] == domain.LOTTERY]
            missing = [
                {"card_id": str(c["id"]), "position": c["position"], "sample_id": c["sample_id"],
                 "tier_key": c["tier_key"], "tier_label": c["tier_label"], "state": c["state"]}
                for c in lottery_cards
                if c["state"] != CardState.MEASURED or c["actual_strip_ml"] is None
            ]
            if missing:
                raise Problem(409, "seal_gate_unmet",
                               "封批门槛未满足：每个残墨档抽中的版都必须有实耗。",
                               details={"missing_lottery_cards": missing})

            measured = [c for c in cards
                        if c["state"] == CardState.MEASURED and c["actual_strip_ml"] is not None]
            if not measured:
                raise Problem(409, "seal_no_actuals", "本批还没有任何牌录入实耗。")

            source = datasets_model.retrieve(conn, batch["dataset_id"])
            arrivals = list(batch["candidate_rows"] or [])
            arrival_by_id = {row["id"]: row for row in arrivals}

            merged = [dict(row) for row in source["rows"]]
            row_index = {row["id"]: i for i, row in enumerate(merged)}
            for card in sorted(measured, key=lambda c: (c["position"], str(c["id"]))):
                actual = round(float(card["actual_strip_ml"]), 6)
                sample_id = card["sample_id"]
                if sample_id in row_index:
                    target = merged[row_index[sample_id]]
                    target["strip_ml"] = actual
                    target["observed"] = 1
                elif sample_id in arrival_by_id:
                    row = dict(arrival_by_id[sample_id])
                    row["strip_ml"] = actual
                    row["observed"] = 1
                    merged.append(row)
                    row_index[sample_id] = len(merged) - 1
                else:
                    raise Problem(409, "card_lineage_missing",
                                  f"牌 {card['id']} 的版 {sample_id} 找不到观测行，无法交训。")

            training_name = f"metering-{batch['code']}"
            prepared_rows, checksum = prepare(DatasetInput(name=training_name, rows=merged))
            training_dataset, _created_dataset = datasets_model.insert(
                conn, training_name, checksum, prepared_rows, actor_id)
            if training_dataset["checksum"] != checksum:
                raise Problem(409, "metering_dataset_name_conflict",
                               "补训观测批次名称已被不同内容占用。")

            parameters = Parameters.model_validate(batch["parameters"])
            run_input = RunInput(dataset_id=training_dataset["id"], parameters=parameters)
            run, _created_run = runs_model.enqueue(
                conn, run_input, actor_id, f"metering-training:{batch['id']}")

            metering.seal_batch(conn, batch_id, training_dataset["id"], run["id"])
            audit.record(conn, actor_id, "metering.batch_sealed", batch_id, {
                "code": batch["code"],
                "lottery_gate": "all_lottery_cards_measured",
                "measured_cards": len(measured),
                "training_dataset_id": str(training_dataset["id"]),
                "training_run_id": str(run["id"]),
                "card_ids": [str(c["id"]) for c in measured],
            })
            target_batch_id = batch_id
    if not already_sealed:
        wake_worker()
    return batch_detail(target_batch_id)


def training_readback(batch_id) -> dict:
    """按批回读：入训实耗分别凭哪一张量液牌。"""
    with pool.connection() as conn:
        batch = metering.get_batch(conn, batch_id)
        if batch is None:
            raise Problem(404, "metering_batch_missing", "精量批不存在。")
        source = datasets_model.retrieve(conn, batch["dataset_id"])
        run = runs_model.retrieve(conn, batch["training_run_id"]) if batch["training_run_id"] else None
        training_ds = datasets_model.retrieve(conn, batch["training_dataset_id"]) if batch["training_dataset_id"] else None
        cards = metering.active_cards_for_batch(conn, batch_id)
        training_rows = {row["id"]: row for row in (training_ds["rows"] if training_ds else [])}

        traces = []
        for card in cards:
            if card["state"] != CardState.MEASURED or card["actual_strip_ml"] is None:
                continue
            actual = float(card["actual_strip_ml"])
            training_row = training_rows.get(card["sample_id"])
            matches = (
                training_row is not None
                and int(training_row.get("observed", 0)) == 1
                and abs(float(training_row["strip_ml"]) - round(actual, 6)) < 1e-6
            )
            traces.append({
                "card_id": str(card["id"]),
                "batch_id": str(batch["id"]),
                "position": card["position"],
                "sample_id": card["sample_id"],
                "tier_key": card["tier_key"],
                "tier_label": card["tier_label"],
                "selection": card["selection"],
                "disagreement_score": card["disagreement_score"],
                "actual_strip_ml": actual,
                "measured_at": card["measured_at"],
                "measured_by": card["measured_by"],
                "claim_key": card["claim_key"],
                "entered_training": bool(batch["training_run_id"] and matches),
                "training_row_id": card["sample_id"],
                "value_matches": matches,
            })

        return {
            "batch_id": str(batch["id"]),
            "batch_code": batch["code"],
            "batch_state": batch["state"],
            "source_dataset_id": str(batch["dataset_id"]),
            "source_dataset_sha256": source["checksum"] if source else None,
            "training_dataset_id": str(batch["training_dataset_id"]) if batch["training_dataset_id"] else None,
            "training_dataset_name": training_ds["name"] if training_ds else None,
            "training_dataset_sha256": training_ds["checksum"] if training_ds else None,
            "training_run_id": str(batch["training_run_id"]) if batch["training_run_id"] else None,
            "training_run_state": run["state"] if run else None,
            "training_run_metrics": (run["report"]["metrics"] if run and run.get("report") else None),
            "actual_card_count": len(traces),
            "cards": traces,
        }
