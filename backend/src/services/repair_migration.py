"""PostgreSQL transactions for one isolated repair-time migration rehearsal.

Two kinds of records are posted at the same time:

* whole-order changes (``events``) keep the original revision rules, and carry the
  per-device high-water marks (``devices``) already priced into their hours;
* offline supplements (``supplements``) are numbered per repair order and device from 1
  and may arrive out of order, in any batch, after a store reconnects.

Acceptance reads one REPEATABLE READ snapshot: the winning whole-order row supplies both
the base hours/revision and the matching high-water marks, and only supplements beyond
those marks are added. Retrying the same supplement never adds time twice. When received
supplements leave a gap beyond the priced-in mark, later supplements are still booked but
the order is reported as 待核 until the gap is filled or a higher revision re-bases it.
"""

import json
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import text

RECEIVED = "已收"
DUPLICATE = "重复已收"
CONFLICT = "同号冲突"
PENDING = "待收"


def _minutes(hours):
    return Decimal(hours) * 60


def _exact_ticks(minutes):
    """Only a whole number of 15-minute ticks converts; never round."""
    if minutes % 15 != 0:
        return None
    return int(minutes / 15)


def _minutes_text(value):
    text = format(Decimal(value), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _verdict(base_exact, base_ticks, shadow_ticks, shadow_revision, revision,
             effective_ticks, has_conflict, missing):
    if has_conflict:
        return "补记同号冲突"
    if missing:
        return "待核"
    if not base_exact:
        # The base itself never converts; supplements do not make it billable.
        return "不可转换"
    if shadow_ticks is None:
        return "待回填"
    if shadow_revision != revision:
        return "版次不一致"
    if shadow_ticks != base_ticks:
        return "刻度不一致"
    if effective_ticks is None:
        # Base plus 号外补记 no longer lands on a whole 15-minute tick.
        return "不可转换"
    return "一致"


def fold_supplements(orders, supplements):
    """Fold supplements onto each order's winning base row from one consistent view.

    ``orders`` rows carry ``ticket``, ``legacy_hours`` (text), ``revision``,
    ``shadow_ticks``, ``shadow_revision`` and ``devices`` (device -> priced-in number).
    ``supplements`` rows carry ``ticket``, ``device``, ``sup_seq``, ``minutes``, ``seq``
    and ``status``. Only received rows count; the first value per key wins, an identical
    retry is not added again, and another value at the same key is a conflict.
    """
    received = {}
    conflicts = {}
    for row in supplements:
        if row["status"] not in (RECEIVED, DUPLICATE):
            continue
        key = (row["ticket"], row["device"], row["sup_seq"])
        if key not in received or row["seq"] < received[key][1]:
            received[key] = (row["minutes"], row["seq"])
    for row in supplements:
        if row["status"] == CONFLICT:
            conflicts.setdefault(row["ticket"], []).append(row)

    by_ticket = {}
    for (ticket, device, seq), (minutes, _) in received.items():
        by_ticket.setdefault(ticket, {}).setdefault(device, {})[seq] = minutes

    folded = []
    for order in orders:
        marks = order["devices"] or {}
        device_seqs = by_ticket.get(order["ticket"], {})
        included = 0
        excluded = 0
        missing = []
        for device, seqs in sorted(device_seqs.items()):
            mark = marks.get(device, 0)
            for seq, minutes in sorted(seqs.items()):
                if seq <= mark:
                    # Already priced into this base: acknowledged, never added again.
                    excluded += 1
                else:
                    included += minutes
            beyond = {seq for seq in seqs if seq > mark}
            if beyond:
                highest = max(beyond)
                gaps = sorted(set(range(mark + 1, highest + 1)) - beyond)
                if gaps:
                    missing.append({"设备": device, "已计到号": mark,
                                    "已收最大号": highest, "缺号": gaps})
        base_minutes = _minutes(order["legacy_hours"])
        base_ticks = _exact_ticks(base_minutes)
        base_exact = base_ticks is not None
        effective_minutes = base_minutes + included
        effective_ticks = _exact_ticks(effective_minutes)
        verdict = _verdict(base_exact, base_ticks, order["shadow_ticks"],
                           order["shadow_revision"], order["revision"],
                           effective_ticks, order["ticket"] in conflicts,
                           bool(missing))
        folded.append({
            "ticket": order["ticket"],
            "legacy_hours": order["legacy_hours"],
            "revision": order["revision"],
            "shadow_ticks": order["shadow_ticks"],
            "shadow_revision": order["shadow_revision"],
            "devices": marks,
            "included_minutes": included,
            "excluded_by_base": excluded,
            "base_minutes": _minutes_text(base_minutes),
            "effective_minutes": _minutes_text(effective_minutes),
            "effective_ticks": effective_ticks,
            "missing": missing,
            "missing_count": sum(len(item["缺号"]) for item in missing),
            "verdict": verdict,
        })
    return folded


class RepairMigration:
    def __init__(self, engine):
        self.engine = engine
        self.schema = f"gb5309_{uuid4().hex}"
        self.orders = f"{self.schema}.repair_orders"
        self.events = f"{self.schema}.change_events"
        self.supplements = f"{self.schema}.device_supplements"
        self.to_ticks = f"{self.schema}.to_ticks"

    def install(self, orders, events, supplements=None):
        supplements = supplements or []
        with self.engine.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {self.schema}"))
            conn.execute(text(f"""
                CREATE TABLE {self.orders} (
                    ticket text COLLATE "C" PRIMARY KEY,
                    legacy_hours numeric NOT NULL CHECK (legacy_hours BETWEEN 0 AND 168),
                    revision integer NOT NULL CHECK (revision > 0),
                    devices jsonb NOT NULL DEFAULT '{{}}'
                )
            """))
            if orders:
                conn.execute(text(f"""
                    INSERT INTO {self.orders} (ticket, legacy_hours, revision, devices)
                    VALUES (:ticket, CAST(:legacy_hours AS numeric), :revision,
                            CAST(:devices AS jsonb))
                """), [{"ticket": row["ticket"], "legacy_hours": row["legacy_hours"],
                        "revision": row["revision"],
                        "devices": json.dumps(row.get("devices") or {})} for row in orders])
            conn.execute(text(f"""
                ALTER TABLE {self.orders}
                    ADD COLUMN shadow_ticks integer CHECK (shadow_ticks BETWEEN 0 AND 672),
                    ADD COLUMN shadow_revision integer CHECK (shadow_revision > 0),
                    ADD CHECK ((shadow_ticks IS NULL) = (shadow_revision IS NULL))
            """))
            # An exact quarter-hour conversion. Casting an inexact numeric to integer would round it.
            conn.execute(text(f"""
                CREATE FUNCTION {self.to_ticks}(hours numeric) RETURNS integer
                LANGUAGE sql IMMUTABLE STRICT AS $$
                    SELECT CASE WHEN mod(hours * 4, 1) = 0 THEN (hours * 4)::integer END
                $$
            """))
            conn.execute(text(f"""
                CREATE FUNCTION {self.schema}.dual_write() RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    NEW.shadow_ticks := {self.to_ticks}(NEW.legacy_hours);
                    NEW.shadow_revision := CASE WHEN NEW.shadow_ticks IS NOT NULL THEN NEW.revision END;
                    RETURN NEW;
                END;
                $$
            """))
            conn.execute(text(f"""
                CREATE TRIGGER dual_write
                BEFORE INSERT OR UPDATE OF legacy_hours, revision ON {self.orders}
                FOR EACH ROW EXECUTE FUNCTION {self.schema}.dual_write()
            """))
            conn.execute(text(f"""
                CREATE TABLE {self.events} (
                    seq integer PRIMARY KEY,
                    after_batch integer NOT NULL CHECK (after_batch >= 0),
                    ticket text NOT NULL,
                    legacy_hours numeric NOT NULL CHECK (legacy_hours BETWEEN 0 AND 168),
                    revision integer NOT NULL CHECK (revision > 0),
                    devices jsonb NOT NULL DEFAULT '{{}}',
                    status text NOT NULL DEFAULT '待消费',
                    observed_revision integer
                )
            """))
            conn.execute(text(f"""
                CREATE INDEX change_events_pending ON {self.events} (after_batch, seq)
                WHERE status = '待消费'
            """))
            if events:
                conn.execute(text(f"""
                    INSERT INTO {self.events}
                        (seq, after_batch, ticket, legacy_hours, revision, devices)
                    VALUES (:seq, :after_batch, :ticket, CAST(:legacy_hours AS numeric),
                            :revision, CAST(:devices AS jsonb))
                """), [{**event, "seq": seq, "devices": json.dumps(event.get("devices") or {})}
                       for seq, event in enumerate(events, 1)])
            conn.execute(text(f"""
                CREATE TABLE {self.supplements} (
                    seq integer PRIMARY KEY,
                    after_batch integer NOT NULL CHECK (after_batch >= 0),
                    ticket text NOT NULL,
                    device text NOT NULL,
                    sup_seq integer NOT NULL CHECK (sup_seq > 0),
                    minutes integer NOT NULL CHECK (minutes BETWEEN 0 AND 10080),
                    status text NOT NULL DEFAULT '{PENDING}',
                    note text
                )
            """))
            conn.execute(text(f"""
                CREATE INDEX device_supplements_pending ON {self.supplements} (after_batch, seq)
                WHERE status = '{PENDING}'
            """))
            if supplements:
                conn.execute(text(f"""
                    INSERT INTO {self.supplements}
                        (seq, after_batch, ticket, device, sup_seq, minutes)
                    VALUES (:seq, :after_batch, :ticket, :device, :sup_seq, :minutes)
                """), [{"seq": seq, "after_batch": row["after_batch"], "ticket": row["ticket"],
                        "device": row["device"], "sup_seq": row["seq"], "minutes": row["minutes"]}
                       for seq, row in enumerate(supplements, 1)])

    def replay(self, batch_no):
        # The legacy update, the trigger's shadow write, and event acknowledgement commit together.
        with self.engine.begin() as conn:
            events = conn.execute(text(f"""
                SELECT seq, ticket, legacy_hours, revision, devices::text AS devices
                FROM {self.events}
                WHERE after_batch = :batch AND status = '待消费'
                ORDER BY seq FOR UPDATE
            """), {"batch": batch_no}).mappings().all()
            for event in events:
                revision = conn.execute(text(f"""
                    INSERT INTO {self.orders} AS target (ticket, legacy_hours, revision, devices)
                    VALUES (:ticket, CAST(:legacy_hours AS numeric), :revision, CAST(:devices AS jsonb))
                    ON CONFLICT (ticket) DO UPDATE
                    SET legacy_hours = EXCLUDED.legacy_hours, revision = EXCLUDED.revision,
                        devices = EXCLUDED.devices
                    WHERE target.revision < EXCLUDED.revision
                    RETURNING revision
                """), event).scalar_one_or_none()
                status = "双写已消费"
                if revision is None:
                    revision, same_hours = conn.execute(text(f"""
                        SELECT revision, legacy_hours = :legacy_hours FROM {self.orders}
                        WHERE ticket = :ticket
                    """), event).one()
                    if revision > event["revision"]:
                        status = "过期已消费"
                    else:
                        status = "重复已消费" if same_hours else "同版冲突"
                conn.execute(text(f"""
                    UPDATE {self.events} SET status = :status, observed_revision = :revision
                    WHERE seq = :seq
                """), {"status": status, "revision": revision, "seq": event["seq"]})

    def apply_supplements(self, batch_no):
        """Book pending supplements whose arrival point has been reached.

        Rows still pending from an earlier point are retried, so a supplement that beat its
        order into the store is booked once the order exists. Arrival order inside a point
        is irrelevant: every due row is keyed by ``(ticket, device, number)``; the first
        value wins, an identical retry is acknowledged without adding time, a different
        value is a conflict.
        """
        with self.engine.begin() as conn:
            due = conn.execute(text(f"""
                SELECT seq, ticket, device, sup_seq, minutes
                FROM {self.supplements}
                WHERE status = '{PENDING}' AND after_batch <= :batch
                ORDER BY after_batch, seq FOR UPDATE
            """), {"batch": batch_no}).mappings().all()
            for row in due:
                exists = conn.execute(text(f"""
                    SELECT 1 FROM {self.orders} WHERE ticket = :ticket
                """), {"ticket": row["ticket"]}).first() is not None
                if not exists:
                    # The repair order has not been created yet; keep it pending.
                    conn.execute(text(f"""
                        UPDATE {self.supplements} SET note = :note WHERE seq = :seq
                    """), {"note": "工单尚未建立", "seq": row["seq"]})
                    continue
                prior = conn.execute(text(f"""
                    SELECT minutes FROM {self.supplements}
                    WHERE ticket = :ticket AND device = :device AND sup_seq = :sup_seq
                      AND status IN ('{RECEIVED}', '{DUPLICATE}')
                    ORDER BY seq LIMIT 1
                """), row).first()
                if prior is None:
                    status, note = RECEIVED, None
                elif prior[0] == row["minutes"]:
                    status, note = DUPLICATE, "同一补记重试，不重复加时"
                else:
                    status, note = CONFLICT, "同一补记号提交了不同分钟"
                conn.execute(text(f"""
                    UPDATE {self.supplements} SET status = :status, note = :note
                    WHERE seq = :seq
                """), {"status": status, "note": note, "seq": row["seq"]})

    def backfill(self, cursor, batch_size, batch_no, replay_due):
        with self.engine.connect().execution_options(isolation_level="READ COMMITTED") as conn, conn.begin():
            snapshot = conn.execute(text(f"""
                SELECT ticket, revision, {self.to_ticks}(legacy_hours) AS ticks,
                       shadow_revision IS NULL OR shadow_revision < revision AS needs_backfill
                FROM {self.orders}
                WHERE ticket > :cursor ORDER BY ticket LIMIT :batch_size
            """), {"cursor": cursor, "batch_size": batch_size}).mappings().all()
            if not snapshot:
                return None
            # No row locks are held by the snapshot. Replay and supplement uploads commit
            # on separate connections, so acceptance must take its own single snapshot.
            if replay_due:
                self.replay(batch_no)
            self.apply_supplements(batch_no)
            candidates = [dict(row) for row in snapshot if row["ticks"] is not None and row["needs_backfill"]]
            written = self.write_snapshot(conn, candidates)
            races = self.race_evidence(conn, batch_no, [row for row in candidates if row["ticket"] not in written])
            return {
                "批次": batch_no,
                "起始工单": snapshot[0]["ticket"],
                "最后工单": snapshot[-1]["ticket"],
                "扫描工单": len(snapshot),
                "回填写入": len(written),
                "竞态拦截": len(races),
                "快照不可转换": sum(row["ticks"] is None for row in snapshot),
                "快照已同步": sum(row["ticks"] is not None and not row["needs_backfill"] for row in snapshot),
            }, races

    def write_snapshot(self, conn, candidates):
        if not candidates:
            return set()
        return set(conn.execute(text(f"""
            UPDATE {self.orders} AS target
            SET shadow_ticks = snapshot.ticks, shadow_revision = snapshot.revision
            FROM jsonb_to_recordset(CAST(:snapshot AS jsonb)) AS snapshot(ticket text, revision integer, ticks integer)
            WHERE target.ticket = snapshot.ticket AND target.revision = snapshot.revision
              AND (target.shadow_revision IS NULL OR target.shadow_revision < snapshot.revision)
            RETURNING target.ticket
        """), {"snapshot": json.dumps(candidates)}).scalars())

    def race_evidence(self, conn, batch_no, skipped):
        if not skipped:
            return []
        current = conn.execute(text(f"""
            SELECT ticket, revision, shadow_ticks, shadow_revision FROM {self.orders}
            WHERE ticket = ANY(CAST(:tickets AS text[]))
        """), {"tickets": [row["ticket"] for row in skipped]}).mappings()
        by_ticket = {row["ticket"]: row for row in current}
        return [{
            "批次": batch_no,
            "工单号": row["ticket"],
            "快照版次": row["revision"],
            "快照刻度": row["ticks"],
            "更新行数": 0,
            "当前版次": by_ticket[row["ticket"]]["revision"],
            "影子版次": by_ticket[row["ticket"]]["shadow_revision"],
            "保留刻度": by_ticket[row["ticket"]]["shadow_ticks"],
        } for row in skipped]

    def certify(self, conn):
        """Read orders, events and supplements from the caller's snapshot and fold them.

        The caller keeps one transaction open across these reads; ``acceptance`` uses a
        REPEATABLE READ transaction so the base revision, its device marks and the folded
        supplements always come from the same committed state.
        """
        orders = conn.execute(text(f"""
            SELECT ticket, legacy_hours::text AS legacy_hours, revision, shadow_ticks,
                   shadow_revision, devices::text AS devices
            FROM {self.orders} ORDER BY ticket
        """)).mappings().all()
        supplements = conn.execute(text(f"""
            SELECT seq, after_batch, ticket, device, sup_seq, minutes, status, note
            FROM {self.supplements} ORDER BY seq
        """)).mappings().all()
        events = conn.execute(text(f"""
            SELECT seq, after_batch, ticket, legacy_hours::text AS legacy_hours,
                   revision, devices::text AS devices, status, observed_revision
            FROM {self.events} ORDER BY seq
        """)).mappings().all()
        base_rows = [{
            "ticket": row["ticket"], "legacy_hours": row["legacy_hours"],
            "revision": row["revision"], "shadow_ticks": row["shadow_ticks"],
            "shadow_revision": row["shadow_revision"],
            "devices": json.loads(row["devices"]),
        } for row in orders]
        effective = fold_supplements(base_rows, supplements)
        event_rows = []
        for row in events:
            item = dict(row)
            item["devices"] = json.loads(item["devices"])
            event_rows.append(item)
        return {
            "orders": effective,
            "supplements": [dict(row) for row in supplements],
            "events": event_rows,
            "pending": sum(1 for row in supplements if row["status"] == PENDING),
            "conflicts": sum(1 for row in supplements if row["status"] == CONFLICT),
            "received": sum(1 for row in supplements if row["status"] == RECEIVED),
            "duplicates": sum(1 for row in supplements if row["status"] == DUPLICATE),
        }

    def acceptance(self):
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn, conn.begin():
            return self.certify(conn)

    def close(self):
        with self.engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {self.schema} CASCADE"))
