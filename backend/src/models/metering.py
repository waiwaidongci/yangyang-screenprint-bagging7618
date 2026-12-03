"""Metering batch / card / deferred-tier persistence."""
from uuid import uuid4

from psycopg.types.json import Jsonb

CARD_COLUMNS = """
    c.id, c.batch_id, c.position, c.sample_id, c.tier_key, c.tier_index, c.tier_label,
    c.selection, c.disagreement_score, c.draw_detail, c.state, c.claim_key, c.claim_shift,
    c.claimed_at, c.actual_strip_ml, c.measurement_note, c.measured_at, c.void_reason,
    c.created_at, cu.username AS claimed_by, mu.username AS measured_by
"""

BATCH_SUMMARY = """
    b.id, b.code, b.name, b.dataset_id, b.created_by, b.capacity, b.bucket_width, b.seed,
    b.parameters, b.candidate_rows, b.known_tiers, b.arrival_seq, b.state, b.shift_label,
    b.sealed_at, b.training_dataset_id, b.training_run_id, b.training_submitted_at,
    b.created_at, d.name AS dataset_name, u.username AS created_by_name
"""


def insert_batch(conn, *, code, name, dataset_id, actor_id, capacity, width, seed,
                 members, shift, known_tiers):
    return conn.execute(
        """INSERT INTO metering_batches
           (id, code, name, dataset_id, created_by, capacity, bucket_width, seed,
            parameters, known_tiers, state, shift_label)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'open',%s)
           RETURNING *""",
        (uuid4(), code, name, dataset_id, actor_id, capacity, width, seed,
         Jsonb({"members": members}), Jsonb(known_tiers), shift),
    ).fetchone()


def get_batch(conn, batch_id, lock=False):
    statement = "SELECT * FROM metering_batches WHERE id=%s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (batch_id,)).fetchone()


def list_batches(conn, limit, offset):
    return conn.execute(
        f"""SELECT {BATCH_SUMMARY},
                   (SELECT count(*) FROM metering_cards c
                     WHERE c.batch_id=b.id AND c.state <> 'void') AS card_total,
                   (SELECT count(*) FROM metering_cards c
                     WHERE c.batch_id=b.id AND c.selection='lottery' AND c.state <> 'void') AS lottery_total,
                   (SELECT count(*) FROM metering_cards c
                     WHERE c.batch_id=b.id AND c.state='measured') AS measured_total
            FROM metering_batches b
            JOIN datasets d ON d.id=b.dataset_id
            LEFT JOIN users u ON u.id=b.created_by
            ORDER BY b.created_at DESC, b.id DESC LIMIT %s OFFSET %s""",
        (limit, offset),
    ).fetchall()


def insert_card(conn, *, batch_id, position, sample_id, tier, selection, score,
                draw_detail=None, state="offered"):
    return conn.execute(
        """INSERT INTO metering_cards
           (id, batch_id, position, sample_id, tier_key, tier_index, tier_label,
            selection, disagreement_score, draw_detail, state)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (uuid4(), batch_id, position, sample_id, tier.key, tier.index, tier.label,
         selection, score, Jsonb(draw_detail or {}), state),
    ).fetchone()


def get_card(conn, card_id):
    return conn.execute(
        f"""SELECT {CARD_COLUMNS}
            FROM metering_cards c
            LEFT JOIN users cu ON cu.id=c.claimed_by
            LEFT JOIN users mu ON mu.id=c.measured_by
            WHERE c.id=%s""",
        (card_id,),
    ).fetchone()


def lock_card(conn, card_id):
    return conn.execute("SELECT * FROM metering_cards WHERE id=%s FOR UPDATE", (card_id,)).fetchone()


def cards_for_batch(conn, batch_id):
    return conn.execute(
        f"""SELECT {CARD_COLUMNS}
            FROM metering_cards c
            LEFT JOIN users cu ON cu.id=c.claimed_by
            LEFT JOIN users mu ON mu.id=c.measured_by
            WHERE c.batch_id=%s
            ORDER BY c.position, c.id""",
        (batch_id,),
    ).fetchall()


def active_cards_for_batch(conn, batch_id):
    return conn.execute(
        f"""SELECT {CARD_COLUMNS}
            FROM metering_cards c
            LEFT JOIN users cu ON cu.id=c.claimed_by
            LEFT JOIN users mu ON mu.id=c.measured_by
            WHERE c.batch_id=%s AND c.state <> 'void'
            ORDER BY c.position, c.id""",
        (batch_id,),
    ).fetchall()


def claim_offered_card(conn, card_id, actor_id, claim_key, shift):
    return conn.execute(
        """UPDATE metering_cards
           SET state='claimed', claimed_by=%s, claim_token=%s, claim_key=%s,
               claim_shift=%s, claimed_at=now()
           WHERE id=%s AND state='offered'
           RETURNING id""",
        (actor_id, uuid4(), claim_key, shift, card_id),
    ).fetchone()


def record_measurement(conn, card_id, actor_id, actual, note):
    return conn.execute(
        """UPDATE metering_cards
           SET state='measured', actual_strip_ml=%s, measurement_note=%s,
               measured_by=%s, measured_at=now()
           WHERE id=%s AND state='claimed'
           RETURNING id""",
        (actual, note, actor_id, card_id),
    ).fetchone()


def replay_measurement(conn, card_id, actual, note):
    return conn.execute(
        """UPDATE metering_cards SET measurement_note=COALESCE(%s, measurement_note)
           WHERE id=%s AND state='measured' AND actual_strip_ml=%s
           RETURNING id""",
        (note, card_id, actual),
    ).fetchone()


def void_card(conn, card_id, reason):
    return conn.execute((
        "UPDATE metering_cards SET state='void', void_reason=%s WHERE id=%s AND state='offered' "
        "RETURNING id"), (reason, card_id)).fetchone()


def update_arrivals(conn, batch_id, candidate_rows, known_tiers, arrival_seq):
    conn.execute(
        """UPDATE metering_batches
           SET candidate_rows=%s, known_tiers=%s, arrival_seq=%s
           WHERE id=%s""",
        (Jsonb(candidate_rows), Jsonb(known_tiers), arrival_seq, batch_id),
    )


def seal_batch(conn, batch_id, training_dataset_id, training_run_id):
    return conn.execute(
        """UPDATE metering_batches
           SET state='sealed', sealed_at=now(),
               training_dataset_id=%s, training_run_id=%s, training_submitted_at=now()
           WHERE id=%s AND state='open'
           RETURNING id""",
        (training_dataset_id, training_run_id, batch_id),
    ).fetchone()


def insert_deferred(conn, *, batch_id, tier, reason):
    return conn.execute(
        """INSERT INTO metering_deferred_tiers
           (id, batch_id, tier_key, tier_index, tier_low, tier_high, reason, status)
           VALUES (%s,%s,%s,%s,%s,%s,%s,'pending') RETURNING *""",
        (uuid4(), batch_id, tier.key, tier.index, tier.low, tier.high, reason),
    ).fetchone()


def pending_deferred(conn):
    return conn.execute(
        """SELECT * FROM metering_deferred_tiers
           WHERE status='pending' ORDER BY created_at, id FOR UPDATE SKIP LOCKED"""
    ).fetchall()


def allocate_deferred(conn, deferred_id, batch_id, card_id):
    conn.execute(
        """UPDATE metering_deferred_tiers
           SET status='allocated', resolved_batch_id=%s, resolved_card_id=%s, resolved_at=now()
           WHERE id=%s AND status='pending'""",
        (batch_id, card_id, deferred_id),
    )


def deferred_for_batch(conn, batch_id):
    return conn.execute(
        "SELECT * FROM metering_deferred_tiers WHERE batch_id=%s ORDER BY created_at, id",
        (batch_id,),
    ).fetchall()


def list_deferred(conn, status, limit, offset):
    if status:
        return conn.execute(
            "SELECT * FROM metering_deferred_tiers WHERE status=%s ORDER BY created_at DESC, id DESC "
            "LIMIT %s OFFSET %s", (status, limit, offset)).fetchall()
    return conn.execute(
        "SELECT * FROM metering_deferred_tiers ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset)).fetchall()
