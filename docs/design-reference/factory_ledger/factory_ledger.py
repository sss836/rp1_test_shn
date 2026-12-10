"""整机量产测试记录账本：三端（机器人 / 上位机 / 后台）共用的纯逻辑参考实现。

只包含确定性计算，不做 I/O：
- 事件不可变、按内容寻址；三端同步 = 取并集（grow-only set）；
- 每个项目的有效结论由同一函数 project() 计算，任何一端算出的结果一致；
- 最终提交只在后台成立，带 basis 摘要做乐观并发校验；
- 报告呈现策略与原始结论分离：原始结论不改写，报告只做展示映射。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping

# “未测试”不是事件，没有任何有效事件即为未测试。
VERDICTS = frozenset({"通过", "不通过", "中断", "待复核", "不适用"})
KINDS = frozenset({"measurement", "manual", "void"})
NON_PASS = frozenset({"不通过", "中断", "待复核"})


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


class IntegrityError(ValueError):
    """同一 event_id 在不同端内容不一致，或事件字段无效。"""


@dataclass(frozen=True)
class Event:
    sn: str
    cycle_id: str
    row_key: str
    kind: str                       # measurement | manual | void
    verdict: str | None             # void 为 None
    hlc: tuple[int, int, str]       # (wall_ms, counter, origin)
    parents: tuple[str, ...]        # 产生本事件时该项目的有效头；void 指向被作废的事件
    origin: str                     # 上位机安装编号 / 工位编号
    operator: str = ""
    summary_sha256: str = ""        # 实测摘要正文的哈希，正文与证据另存
    evidence: tuple[str, ...] = ()  # 原始证据 sha256 列表（证据在产生它的上位机与后台）
    legacy_record_id: str = ""      # 从机器人 schema 1 导入时保留原 record_id
    event_id: str = field(default="", compare=False)

    def payload(self) -> dict:
        return {
            "sn": self.sn, "cycle_id": self.cycle_id, "row_key": self.row_key, "kind": self.kind,
            "verdict": self.verdict, "hlc": list(self.hlc), "parents": sorted(self.parents),
            "origin": self.origin, "operator": self.operator, "summary_sha256": self.summary_sha256,
            "evidence": sorted(self.evidence), "legacy_record_id": self.legacy_record_id,
        }

    @classmethod
    def create(cls, **values) -> "Event":
        event = cls(**values)
        event.validate()
        return cls(**values, event_id=hashlib.sha256(canonical(event.payload())).hexdigest())

    def validate(self) -> None:
        if self.kind not in KINDS:
            raise IntegrityError("事件类型无效")
        if self.kind == "void":
            if self.verdict is not None or len(self.parents) != 1:
                raise IntegrityError("作废事件必须且只能指向一条事件，且不带结论")
        elif self.verdict not in VERDICTS:
            raise IntegrityError("结论无效")
        if self.kind == "manual" and not self.operator:
            raise IntegrityError("人工结论必须记录执行者")

    def verify(self) -> None:
        self.validate()
        if self.event_id != hashlib.sha256(canonical(self.payload())).hexdigest():
            raise IntegrityError(f"事件 {self.event_id[:12]} 的编号与内容不符")


class HybridClock:
    """混合逻辑时钟：因果在后的事件 hlc 一定更大，即使各上位机墙钟有偏差。"""

    def __init__(self, origin: str, now_ms: Callable[[], int]):
        self.origin, self.now_ms, self.last = origin, now_ms, (0, 0)

    def observe(self, hlc: tuple[int, int, str]) -> None:
        if (hlc[0], hlc[1]) > self.last:
            self.last = (hlc[0], hlc[1])

    def tick(self) -> tuple[int, int, str]:
        wall = self.now_ms()
        last_wall, counter = self.last
        self.last = (wall, 0) if wall > last_wall else (last_wall, counter + 1)
        return (*self.last, self.origin)


def merge(*sources: Iterable[Event]) -> dict[str, Event]:
    """三端同步的唯一合并规则：按 event_id 取并集；同编号不同内容即完整性错误。"""
    merged: dict[str, Event] = {}
    for source in sources:
        for event in source:
            event.verify()
            prior = merged.get(event.event_id)
            if prior is not None and prior != event:
                raise IntegrityError(f"事件 {event.event_id[:12]} 在不同端内容不一致")
            merged[event.event_id] = event
    return merged


@dataclass(frozen=True)
class RowState:
    row_key: str
    status: str                     # 未测试 | 有效 | 冲突
    verdict: str | None
    head: Event | None
    frontier: tuple[Event, ...] = ()
    warning: str = ""


def project(events: Mapping[str, Event], cycle_id: str) -> dict[str, RowState]:
    """计算本轮每个项目的有效结论（多值寄存器语义）。"""
    rows: dict[str, list[Event]] = {}
    for event in events.values():
        if event.cycle_id == cycle_id:
            rows.setdefault(event.row_key, []).append(event)
    result = {}
    for row_key, items in rows.items():
        voided = {e.parents[0] for e in items if e.kind == "void"}
        live = [e for e in items if e.kind != "void" and e.event_id not in voided]
        superseded = {parent for e in live for parent in e.parents}
        frontier = tuple(sorted((e for e in live if e.event_id not in superseded), key=lambda e: e.hlc))
        if not frontier:
            result[row_key] = RowState(row_key, "未测试", None, None)
        elif len(frontier) == 1 or len({e.verdict for e in frontier}) == 1:
            result[row_key] = RowState(row_key, "有效", frontier[-1].verdict, frontier[-1], frontier)
        elif all(e.kind == "measurement" for e in frontier):
            result[row_key] = RowState(row_key, "有效", frontier[-1].verdict, frontier[-1], frontier,
                                       warning="不同上位机并发测量且结论不同，按时间取最新，原记录均保留")
        else:
            result[row_key] = RowState(row_key, "冲突", None, None, frontier,
                                       warning="不同上位机给出相互未知的人工结论，须执行者裁决")
    return result


def head_ids(state: RowState | None) -> tuple[str, ...]:
    """新事件的 parents：当前有效头；冲突时为全部前沿，表示裁决覆盖它们。"""
    if state is None:
        return ()
    return tuple(e.event_id for e in state.frontier) if state.status == "冲突" else (
        (state.head.event_id,) if state.head else ())


def basis_digest(events: Mapping[str, Event], cycle_id: str) -> str:
    ids = sorted(i for i, e in events.items() if e.cycle_id == cycle_id)
    return hashlib.sha256(canonical(ids)).hexdigest()


# ---------------- 同步计划 ----------------

@dataclass(frozen=True)
class SyncPlan:
    to_robot: tuple[Event, ...]
    to_backend: tuple[Event, ...]
    to_local: tuple[Event, ...]
    robot_reset: bool
    notes: tuple[str, ...]


def plan_sync(local: Mapping[str, Event], robot: Mapping[str, Event] | None,
              backend: Mapping[str, Event] | None, *, robot_archive_id: str | None,
              known_archive_id: str | None, current_cycle: str, robot_capacity: int = 2048) -> SyncPlan:
    """robot/backend 为 None 表示本次不可达；不可达的一端保持原状，下次再补。"""
    union = merge(local.values(), (robot or {}).values(), (backend or {}).values())
    notes, robot_reset = [], False
    if robot is not None and known_archive_id and robot_archive_id != known_archive_id:
        robot_reset = True
        notes.append("机器人档案编号已变化（重刷镜像或档案被删除），将从上位机/平台记录恢复")
    elif robot is not None and backend is not None and set(backend) - set(robot) and not robot_archive_id:
        robot_reset = True
        notes.append("机器人没有档案但平台已有本机记录，将恢复到机器人")
    to_robot = ()
    if robot is not None:
        # 机器人只保留当前轮次的全部事件（容量有限，历史轮次以后台为准）。
        wanted = [e for i, e in union.items() if e.cycle_id == current_cycle and i not in robot]
        if len([e for e in robot.values() if e.cycle_id == current_cycle]) + len(wanted) > robot_capacity:
            notes.append("当前轮次事件超过机器人档案容量，机器人只保存各项目有效头")
            heads = {s.head.event_id for s in project(union, current_cycle).values() if s.head}
            wanted = [e for e in wanted if e.event_id in heads]
        to_robot = tuple(sorted(wanted, key=lambda e: e.hlc))
    to_backend = tuple(sorted((e for i, e in union.items() if i not in backend), key=lambda e: e.hlc)) \
        if backend is not None else ()
    to_local = tuple(sorted((e for i, e in union.items() if i not in local), key=lambda e: e.hlc))
    return SyncPlan(to_robot, to_backend, to_local, robot_reset, tuple(notes))


def import_robot_v1(entry: dict, *, cycle_id: str, origin: str = "robot-schema-1") -> Event:
    """把机器人 schema 1（每项只存最新一条）的条目转换为 measurement 事件，保留原 record_id。"""
    row = entry["row"]
    wall_ms = int(_parse_ms(entry["observed_at"]))
    return Event.create(
        sn=row["sample_id"], cycle_id=cycle_id, row_key=entry["row_key"], kind="measurement",
        verdict=row["verdict"], hlc=(wall_ms, 0, row.get("station_id") or origin), parents=(),
        origin=row.get("station_id") or origin, operator=row.get("operator", ""),
        summary_sha256=hashlib.sha256(canonical(row)).hexdigest(), legacy_record_id=entry["record_id"])


def _parse_ms(stamp: str) -> float:
    from datetime import datetime
    value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise IntegrityError("时间必须带时区")
    return value.timestamp() * 1000


# ---------------- 最终提交与报告 ----------------

@dataclass(frozen=True)
class CatalogItem:
    row_key: str
    name: str
    applicable: bool                # 按机型（24/28 轴）确定


@dataclass(frozen=True)
class Readiness:
    hard_blockers: tuple[str, ...]  # 必须处理，不能生成报告
    reminders: tuple[str, ...]      # 提醒执行者；执行者可确认后仍生成报告
    pending_rows: tuple[str, ...]   # 报告中将显示“待测试”的项目


def readiness(catalog: Iterable[CatalogItem], rows: Mapping[str, RowState]) -> Readiness:
    hard, remind, pending = [], [], []
    for item in catalog:
        state = rows.get(item.row_key)
        if state and state.status == "冲突":
            hard.append(f"{item.row_key} {item.name}：多台上位机结论冲突，须先裁决")
            continue
        if not item.applicable:
            continue
        verdict = state.verdict if state and state.status == "有效" else None
        if verdict in {"通过", "不适用"}:
            continue
        pending.append(item.row_key)
        remind.append(f"{item.row_key} {item.name}：{verdict or '未测试'}")
    return Readiness(tuple(hard), tuple(remind), tuple(pending))


class StaleBasis(ValueError):
    """后台已有提交方未看到的新记录（HTTP 409），提交方须重新同步并再次确认。"""


def accept_final_submission(backend_events: Mapping[str, Event], cycle_id: str, *, basis: str,
                            catalog: Iterable[CatalogItem], acknowledged: Iterable[str]) -> Readiness:
    """后台在同一事务内调用：basis 不一致即拒绝；有未通过项而未逐项确认也拒绝。"""
    if basis != basis_digest(backend_events, cycle_id):
        raise StaleBasis("平台已有本上位机未同步的测试记录，请重新读取后再确认提交")
    ready = readiness(catalog, project(backend_events, cycle_id))
    if ready.hard_blockers:
        raise ValueError("；".join(ready.hard_blockers))
    if set(ready.pending_rows) != set(acknowledged):
        raise ValueError("未通过或未完成项目须由执行者逐项确认后才能生成报告")
    return ready


def report_lines(catalog: Iterable[CatalogItem], rows: Mapping[str, RowState]) -> tuple[list[tuple[str, str, str]], str]:
    """报告展示映射：不写“不通过”；未通过/未完成显示“待测试”；不适用且未做按通过计。"""
    lines, pending = [], False
    for item in catalog:
        state = rows.get(item.row_key)
        verdict = state.verdict if state and state.status == "有效" else None
        if not item.applicable or verdict == "不适用":
            shown = "通过（不适用）"
        elif verdict == "通过":
            shown = "通过"
        else:
            shown, pending = "待测试", True
        lines.append((item.row_key, item.name, shown))
    return lines, "部分功能待测试" if pending else "通过"
