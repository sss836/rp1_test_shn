import unittest
from dataclasses import replace

from factory_ledger import (CatalogItem, Event, HybridClock, IntegrityError, StaleBasis, accept_final_submission,
                            basis_digest, head_ids, import_robot_v1, merge, plan_sync, project, readiness,
                            report_lines)

SN, CYCLE = "RP1-24-0001", "cycle-1"
CATALOG = (CatalogItem("SYS-001", "基础自检", True), CatalogItem("SYS-009", "站立", True),
           CatalogItem("SYS-011", "UFO特技", False), CatalogItem("SYS-013", "灵巧手", False))


def clock(origin, start):
    now = [start]
    hlc = HybridClock(origin, lambda: now[0])
    return hlc, now


def measure(hlc, row, verdict, parents=(), origin=None):
    return Event.create(sn=SN, cycle_id=CYCLE, row_key=row, kind="measurement", verdict=verdict,
                        hlc=hlc.tick(), parents=tuple(parents), origin=origin or hlc.origin)


def manual(hlc, row, verdict, parents, operator="张三"):
    return Event.create(sn=SN, cycle_id=CYCLE, row_key=row, kind="manual", verdict=verdict,
                        hlc=hlc.tick(), parents=tuple(parents), origin=hlc.origin, operator=operator)


def ids(events):
    return {e.event_id: e for e in events}


class LedgerTest(unittest.TestCase):
    def test_other_station_retest_supersedes_after_reading_robot(self):
        a, _ = clock("PC-A", 1_000_000)
        b, _ = clock("PC-B", 2_000_000)
        failed = measure(a, "SYS-009", "不通过")
        robot = ids([failed])                       # A 已同步到机器人
        state = project(robot, CYCLE)["SYS-009"]    # B 连接后从机器人读到
        b.observe(failed.hlc)
        retest = measure(b, "SYS-009", "通过", head_ids(state))
        rows = project(merge(robot.values(), [retest]), CYCLE)
        self.assertEqual(rows["SYS-009"].verdict, "通过")
        self.assertEqual(rows["SYS-009"].warning, "")

    def test_hlc_orders_causal_successor_even_if_wall_clock_is_behind(self):
        a, _ = clock("PC-A", 5_000_000)
        b, _ = clock("PC-B", 1_000_000)            # B 墙钟慢了 4000 秒
        first = measure(a, "SYS-001", "不通过")
        b.observe(first.hlc)
        second = measure(b, "SYS-001", "通过", [first.event_id])
        self.assertGreater(second.hlc, first.hlc)

    def test_concurrent_measurements_resolved_by_time_with_warning(self):
        a, _ = clock("PC-A", 1_000)
        b, _ = clock("PC-B", 2_000)
        x, y = measure(a, "SYS-001", "不通过"), measure(b, "SYS-001", "通过")
        state = project(ids([x, y]), CYCLE)["SYS-001"]
        self.assertEqual((state.status, state.verdict), ("有效", "通过"))
        self.assertIn("并发", state.warning)

    def test_concurrent_manual_conflict_blocks_until_resolved(self):
        a, _ = clock("PC-A", 1_000)
        b, _ = clock("PC-B", 2_000)
        base = measure(a, "SYS-009", "待复核")
        x = manual(a, "SYS-009", "通过", [base.event_id])
        y = manual(b, "SYS-009", "不通过", [base.event_id], operator="李四")
        events = ids([base, x, y])
        rows = project(events, CYCLE)
        self.assertEqual(rows["SYS-009"].status, "冲突")
        self.assertTrue(readiness(CATALOG, rows).hard_blockers)
        decision = manual(b, "SYS-009", "通过", head_ids(rows["SYS-009"]), operator="李四")
        self.assertEqual(project(merge(events.values(), [decision]), CYCLE)["SYS-009"].verdict, "通过")

    def test_void_restores_previous_result(self):
        a, _ = clock("PC-A", 1_000)
        first = measure(a, "SYS-001", "通过")
        wrong = measure(a, "SYS-001", "不通过", [first.event_id])
        void = Event.create(sn=SN, cycle_id=CYCLE, row_key="SYS-001", kind="void", verdict=None,
                            hlc=a.tick(), parents=(wrong.event_id,), origin="PC-A", operator="张三")
        self.assertEqual(project(ids([first, wrong, void]), CYCLE)["SYS-001"].verdict, "通过")

    def test_same_id_different_content_is_integrity_error(self):
        a, _ = clock("PC-A", 1_000)
        event = measure(a, "SYS-001", "通过")
        forged = replace(event, verdict="不通过")
        with self.assertRaises(IntegrityError):
            merge([event], [forged])

    def test_reimaged_robot_is_restored_from_backend(self):
        a, _ = clock("PC-A", 1_000)
        events = ids([measure(a, "SYS-001", "通过"), measure(a, "SYS-009", "不通过")])
        plan = plan_sync({}, {}, events, robot_archive_id="new-archive", known_archive_id="old-archive",
                         current_cycle=CYCLE)
        self.assertTrue(plan.robot_reset)
        self.assertEqual({e.event_id for e in plan.to_robot}, set(events))
        self.assertEqual({e.event_id for e in plan.to_local}, set(events))

    def test_offline_backend_keeps_robot_and_local_in_sync(self):
        a, _ = clock("PC-A", 1_000)
        mine = measure(a, "SYS-001", "通过")
        plan = plan_sync(ids([mine]), {}, None, robot_archive_id="r1", known_archive_id="r1", current_cycle=CYCLE)
        self.assertEqual(plan.to_robot, (mine,))
        self.assertEqual(plan.to_backend, ())

    def test_robot_capacity_keeps_only_heads(self):
        a, _ = clock("PC-A", 1_000)
        chain, parents = [], ()
        for verdict in ("不通过", "不通过", "通过"):
            event = measure(a, "SYS-001", verdict, parents)
            chain.append(event)
            parents = (event.event_id,)
        plan = plan_sync(ids(chain), {}, None, robot_archive_id="r1", known_archive_id="r1",
                         current_cycle=CYCLE, robot_capacity=2)
        self.assertEqual(plan.to_robot, (chain[-1],))

    def test_legacy_robot_entry_import_is_stable(self):
        entry = {"row_key": "SYS-001", "observed_at": "2026-12-01T08:00:00+08:00", "record_id": "a" * 64,
                 "row": {"sample_id": SN, "verdict": "通过", "station_id": "PC-A", "operator": "张三"}}
        first, second = import_robot_v1(entry, cycle_id=CYCLE), import_robot_v1(entry, cycle_id=CYCLE)
        self.assertEqual(first.event_id, second.event_id)
        self.assertEqual(first.legacy_record_id, "a" * 64)

    def test_report_mapping_hides_fail_and_counts_not_applicable(self):
        a, _ = clock("PC-A", 1_000)
        rows = project(ids([measure(a, "SYS-001", "通过"), measure(a, "SYS-009", "不通过")]), CYCLE)
        lines, overall = report_lines(CATALOG, rows)
        self.assertEqual(overall, "部分功能待测试")
        self.assertEqual(dict((k, v) for k, _, v in lines),
                         {"SYS-001": "通过", "SYS-009": "待测试", "SYS-011": "通过（不适用）",
                          "SYS-013": "通过（不适用）"})
        self.assertNotIn("不通过", repr(lines) + overall)

    def test_all_applicable_passed_report_is_pass(self):
        a, _ = clock("PC-A", 1_000)
        rows = project(ids([measure(a, "SYS-001", "通过"), measure(a, "SYS-009", "通过")]), CYCLE)
        self.assertEqual(report_lines(CATALOG, rows)[1], "通过")

    def test_final_submission_rejects_stale_basis_and_requires_acknowledgement(self):
        a, _ = clock("PC-A", 1_000)
        b, _ = clock("PC-B", 2_000)
        seen = ids([measure(a, "SYS-001", "通过"), measure(a, "SYS-009", "不通过")])
        basis = basis_digest(seen, CYCLE)
        newer = dict(seen)
        late = measure(b, "SYS-009", "通过", head_ids(project(seen, CYCLE)["SYS-009"]))
        newer[late.event_id] = late
        with self.assertRaises(StaleBasis):
            accept_final_submission(newer, CYCLE, basis=basis, catalog=CATALOG, acknowledged=["SYS-009"])
        with self.assertRaises(ValueError):
            accept_final_submission(seen, CYCLE, basis=basis, catalog=CATALOG, acknowledged=[])
        ready = accept_final_submission(seen, CYCLE, basis=basis, catalog=CATALOG, acknowledged=["SYS-009"])
        self.assertEqual(ready.pending_rows, ("SYS-009",))


if __name__ == "__main__":
    unittest.main()
