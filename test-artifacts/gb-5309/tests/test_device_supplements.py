"""针渡修衣·工时刻度换版：设备补记与整单改时并发入账的验收测试。

测试需要一个可创建 schema 的 PostgreSQL 15/16 库：

    GB5309_DATABASE_URL=postgresql+psycopg://app@/postgres?host=/tmp/pgrun&port=55432

未设置环境变量时数据库用例自动跳过，纯输入校验与折叠口径的用例仍会执行。
"""

import copy
import os
import unittest
from decimal import Decimal

from sqlalchemy import create_engine, text

from src.services.domain import SPEC, acceptance, solve, validate
from src.services.repair_migration import fold_supplements

DATABASE_URL = os.getenv("GB5309_DATABASE_URL")


def base_payload():
    return {key: copy.deepcopy(SPEC["sample"][key])
            for key in ("batch_size", "max_batches", "orders", "events", "supplements")}


def section(report, title):
    return next(part for part in report["sections"] if part["title"] == title)


def rows(report, title, **where):
    found = section(report, title)["rows"]
    for key, value in where.items():
        found = [row for row in found if row[key] == value]
    return found


def order(report, ticket):
    return next(row for row in rows(report, "工单读数") if row["工单号"] == ticket)


class FoldTest(unittest.TestCase):
    """纯折叠：报到号及以前不计，号外照加，重复只算一次，缺号待核。"""

    @staticmethod
    def order_row(hours="1.00", revision=1, ticks=4, devices=None):
        return {"ticket": "ZD-1", "legacy_hours": hours, "revision": revision,
                "shadow_ticks": ticks, "shadow_revision": revision if ticks is not None else None,
                "devices": devices or {}}

    @staticmethod
    def supplement(seq, device, sup_seq, minutes, status="已收"):
        return {"seq": seq, "ticket": "ZD-1", "device": device, "sup_seq": sup_seq,
                "minutes": minutes, "status": status}

    def test_numbered_up_to_the_reported_mark_is_not_added_again(self):
        folded = fold_supplements(
            [self.order_row(devices={"S1": 3})],
            [self.supplement(1, "S1", 1, 20), self.supplement(2, "S1", 4, 15)],
        )[0]
        self.assertEqual(folded["included_minutes"], 15)
        self.assertEqual(folded["excluded_by_base"], 1)
        self.assertEqual(folded["missing"], [])
        self.assertEqual(folded["verdict"], "一致")

    def test_duplicate_key_is_counted_once(self):
        folded = fold_supplements(
            [self.order_row(ticks=0, revision=1)],
            [self.supplement(1, "S1", 1, 15), self.supplement(2, "S1", 1, 15, "重复已收")],
        )[0]
        self.assertEqual(folded["included_minutes"], 15)
        self.assertEqual(folded["effective_ticks"], 5)

    def test_gap_beyond_the_mark_waits_for_review(self):
        folded = fold_supplements(
            [self.order_row(ticks=0, revision=1)],
            [self.supplement(1, "S1", 1, 15), self.supplement(2, "S1", 3, 15)],
        )[0]
        self.assertEqual(folded["included_minutes"], 30)
        self.assertEqual(folded["missing"], [{"设备": "S1", "已计到号": 0, "已收最大号": 3, "缺号": [2]}])
        self.assertEqual(folded["verdict"], "待核")

    def test_gap_below_the_mark_is_not_reported(self):
        folded = fold_supplements(
            [self.order_row(devices={"S1": 3})],
            [self.supplement(1, "S1", 1, 15), self.supplement(2, "S1", 3, 15)],
        )[0]
        self.assertEqual(folded["missing"], [])
        self.assertEqual(folded["included_minutes"], 0)

    def test_same_key_with_another_value_conflicts(self):
        folded = fold_supplements(
            [self.order_row(ticks=0, revision=1)],
            [self.supplement(1, "S1", 1, 15), self.supplement(2, "S1", 1, 30, "同号冲突")],
        )[0]
        self.assertEqual(folded["verdict"], "补记同号冲突")

    def test_unreported_device_mark_is_zero(self):
        folded = fold_supplements(
            [self.order_row(ticks=0, revision=1)],
            [self.supplement(1, "S9", 1, 15)],
        )[0]
        self.assertEqual(folded["included_minutes"], 15)
        self.assertEqual(folded["missing"], [])

    def test_non_convertible_sum_after_supplements(self):
        folded = fold_supplements(
            [self.order_row(hours="1.00", ticks=4)],
            [self.supplement(1, "S1", 1, 10)],
        )[0]
        self.assertEqual(folded["effective_minutes"], "70")
        self.assertIsNone(folded["effective_ticks"])
        self.assertEqual(folded["verdict"], "不可转换")


class SampleTest(unittest.TestCase):
    def test_sample_is_valid(self):
        validate(SPEC["sample"])

    def test_supplements_may_be_omitted(self):
        payload = base_payload()
        payload.pop("supplements")
        validate(payload)

    def test_unknown_top_field_rejected(self):
        payload = base_payload()
        payload["extra"] = []
        with self.assertRaises(ValueError):
            validate(payload)

    def test_negative_minutes_rejected(self):
        payload = base_payload()
        payload["supplements"][0]["minutes"] = -1
        with self.assertRaises(ValueError):
            validate(payload)

    def test_zero_supplement_number_rejected(self):
        payload = base_payload()
        payload["supplements"][0]["seq"] = 0
        with self.assertRaises(ValueError):
            validate(payload)

    def test_bad_device_name_rejected(self):
        payload = base_payload()
        payload["supplements"][0]["device"] = "设 备1"
        with self.assertRaises(ValueError):
            validate(payload)

    def test_device_marks_must_be_non_negative_integers(self):
        payload = base_payload()
        payload["orders"][0]["devices"] = {"S1": -1}
        with self.assertRaises(ValueError):
            validate(payload)
        payload["orders"][0]["devices"] = {"S1": Decimal("1.0")}
        with self.assertRaises(ValueError):
            validate(payload)

    def test_hours_format_checked(self):
        payload = base_payload()
        payload["orders"][0]["legacy_hours"] = "1.2500001"
        with self.assertRaises(ValueError):
            validate(payload)


@unittest.skipUnless(DATABASE_URL, "需要 GB5309_DATABASE_URL 指向可创建 schema 的 PostgreSQL")
class MigrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(DATABASE_URL)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def test_sample_matches_fixed_expect(self):
        report = solve(copy.deepcopy(SPEC["sample"]), self.engine)
        for key, value in SPEC["expect"].items():
            self.assertEqual(report["metrics"][key], value, key)

    def test_reported_mark_is_not_added_twice(self):
        report = solve(base_payload(), self.engine)
        # ZD-101 keeps the revision-5 base 2.00 with S1 reported through 4: its 1 and 4
        # are acknowledged but excluded, so the accepted hours stay 2.00 (8 ticks).
        ticket = order(report, "ZD-101")
        self.assertEqual(ticket["验收工时（分钟）"], "120")
        self.assertEqual(ticket["验收刻度"], 8)
        self.assertEqual(ticket["已计范围补记"], 2)
        self.assertEqual(ticket["号外补记（分钟）"], 0)

    def test_out_of_order_supplements_are_all_booked(self):
        report = solve(base_payload(), self.engine)
        # ZD-102 receives 1, then 3, then 2; all three add (10+5+15) to 0.75.
        ticket = order(report, "ZD-102")
        self.assertEqual(ticket["号外补记（分钟）"], 30)
        self.assertEqual(ticket["验收工时（分钟）"], "75")
        self.assertEqual(ticket["判定"], "一致")

    def test_retried_supplement_is_acknowledged_once(self):
        report = solve(base_payload(), self.engine)
        z103 = rows(report, "设备补记", 工单号="ZD-103", 补记号=1)
        self.assertEqual([row["判定"] for row in z103], ["已收", "重复已收"])
        self.assertEqual(order(report, "ZD-103")["号外补记（分钟）"], 15)
        self.assertEqual(report["metrics"]["重复补记"], 1)

    def test_missing_number_blocks_until_filled(self):
        payload = base_payload()
        # Drop the fill-in of number 2 so ZD-102 keeps numbers 1 and 3.
        payload["supplements"] = [row for row in payload["supplements"]
                                  if not (row["ticket"] == "ZD-102" and row["seq"] == 2)]
        report = solve(payload, self.engine)
        self.assertEqual(order(report, "ZD-102")["判定"], "待核")
        self.assertEqual(report["metrics"]["待核工单"], 1)
        self.assertEqual(report["metrics"]["切换门禁"], "暂缓切换")
        gaps = rows(report, "补记缺号", 工单号="ZD-102")
        self.assertEqual(gaps[0]["缺号"], [2])
        # Later supplements are still booked while the gap is open.
        self.assertEqual(order(report, "ZD-102")["号外补记（分钟）"], 15)

    def test_higher_revision_rebase_clears_the_gap(self):
        payload = base_payload()
        payload["supplements"] = [row for row in payload["supplements"]
                                  if not (row["ticket"] == "ZD-101" and row["seq"] == 3)]
        payload["events"] = [row for row in payload["events"]
                             if row["revision"] < 5 and not (row["ticket"] == "ZD-101" and row["revision"] == 4)]
        # No revision-5 rebase: number 4 beyond S1's mark of 2 leaves number 3 missing.
        report = solve(payload, self.engine)
        self.assertEqual(order(report, "ZD-101")["判定"], "待核")
        # A revision-5 whole-order change that reports number 4 as priced in clears it.
        payload["events"].append({"ticket": "ZD-101", "legacy_hours": "1.75", "revision": 5,
                                  "after_batch": 3, "devices": {"S1": 4}})
        report = solve(payload, self.engine)
        self.assertEqual(order(report, "ZD-101")["判定"], "一致")
        self.assertEqual(report["metrics"]["待核工单"], 0)
        self.assertEqual(report["metrics"]["切换门禁"], "允许切换")

    def test_same_number_with_another_value_blocks(self):
        payload = base_payload()
        payload["supplements"].append({"ticket": "ZD-103", "device": "S2", "seq": 1,
                                       "minutes": 30, "after_batch": 3})
        report = solve(payload, self.engine)
        self.assertEqual(order(report, "ZD-103")["判定"], "补记同号冲突")
        self.assertEqual(report["metrics"]["补记同号冲突"], 1)
        self.assertEqual(report["metrics"]["切换门禁"], "暂缓切换")

    def test_supplement_before_order_waits_then_books(self):
        payload = base_payload()
        payload["supplements"].append({"ticket": "ZD-300", "device": "S1", "seq": 1,
                                       "minutes": 15, "after_batch": 1})
        payload["events"].append({"ticket": "ZD-300", "legacy_hours": "0.50", "revision": 1,
                                  "after_batch": 2, "devices": {}})
        report = solve(payload, self.engine)
        ticket = order(report, "ZD-300")
        self.assertEqual(ticket["号外补记（分钟）"], 15)
        self.assertEqual(ticket["验收刻度"], 3)

    def test_non_convertible_base_stays_blocked(self):
        payload = base_payload()
        payload["events"] = [row for row in payload["events"] if row["ticket"] != "ZD-104"]
        report = solve(payload, self.engine)
        self.assertEqual(order(report, "ZD-104")["判定"], "不可转换")
        self.assertEqual(report["metrics"]["切换门禁"], "暂缓切换")

    def test_acceptance_endpoint_reports_gap(self):
        payload = base_payload()
        payload["supplements"] = [row for row in payload["supplements"]
                                  if not (row["ticket"] == "ZD-102" and row["seq"] == 2)]
        result = acceptance(payload, self.engine)
        self.assertEqual(result["门禁"], "暂缓切换")
        self.assertIn("待核工单", result["阻断项"])
        self.assertEqual(result["待核工单"][0]["工单号"], "ZD-102")
        self.assertIn("2", result["待核工单"][0]["缺号"])

    def test_acceptance_endpoint_allows_after_fill(self):
        result = acceptance(base_payload(), self.engine)
        self.assertEqual(result["门禁"], "允许切换")
        self.assertEqual(result["待核工单"], [])
        self.assertEqual(result["阻断项"], [])

    def test_supplement_beyond_executed_batches_stays_pending(self):
        payload = base_payload()
        payload["supplements"].append({"ticket": "ZD-105", "device": "S1", "seq": 1,
                                       "minutes": 15, "after_batch": 4})
        report = solve(payload, self.engine)
        self.assertEqual(report["metrics"]["待收补记"], 1)
        self.assertEqual(report["metrics"]["切换门禁"], "暂缓切换")
        self.assertIn("待收补记", report["summary"])

    def test_rerunning_same_input_is_deterministic(self):
        first = solve(base_payload(), self.engine)
        second = solve(base_payload(), self.engine)
        self.assertEqual(first, second)

    def test_acceptance_uses_one_snapshot_for_base_and_supplements(self):
        """A supplement committed mid-acceptance must not leak into the running view."""
        from src.services.repair_migration import RepairMigration

        payload = base_payload()
        migration = RepairMigration(self.engine)
        migration.install(payload["orders"], payload["events"], payload["supplements"])
        try:
            # Bring the rehearsal to its final committed state.
            migration.replay(1)
            migration.apply_supplements(1)
            migration.replay(2)
            migration.apply_supplements(2)
            migration.replay(3)
            migration.apply_supplements(3)
            with self.engine.connect().execution_options(
                    isolation_level="REPEATABLE READ") as conn, conn.begin():
                before = migration.certify(conn)
                # Another connection books a fresh out-of-order supplement while this
                # acceptance transaction holds its snapshot.
                migration.apply_supplements(3)
                with self.engine.begin() as writer:
                    writer.execute(text("""
                        INSERT INTO {} (seq, after_batch, ticket, device, sup_seq, minutes)
                        VALUES (9001, 3, 'ZD-105', 'S1', 1, 15)
                    """.format(migration.supplements)))
                migration.apply_supplements(3)
                after = migration.certify(conn)
            self.assertEqual(before["supplements"], after["supplements"])
            zd105 = next(row for row in after["orders"] if row["ticket"] == "ZD-105")
            self.assertEqual(zd105["included_minutes"], 0)
            # A new acceptance outside that snapshot does see both records.
            fresh = migration.acceptance()
            zd105 = next(row for row in fresh["orders"] if row["ticket"] == "ZD-105")
            self.assertEqual(zd105["included_minutes"], 15)
        finally:
            migration.close()

    def test_replay_and_supplements_leave_no_extra_schema(self):
        from sqlalchemy import text

        with self.engine.connect() as conn:
            before = conn.execute(text(
                "SELECT count(*) FROM information_schema.schemata WHERE schema_name LIKE 'gb5309_%'"
            )).scalar_one()
        solve(base_payload(), self.engine)
        with self.engine.connect() as conn:
            after = conn.execute(text(
                "SELECT count(*) FROM information_schema.schemata WHERE schema_name LIKE 'gb5309_%'"
            )).scalar_one()
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
