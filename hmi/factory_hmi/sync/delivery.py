"""Validation and recovery decisions for the reliability_v1 archive channel."""
from collections.abc import Mapping
from typing import Any


class ReceiptError(ValueError):
    """A response that does not prove the remote write succeeded."""


class YieldTransfer(Exception):
    """Yield after a confirmed chunk. Resume by reading the server offsets."""


def segment_offsets(parts: list[dict], response: Any) -> list[int]:
    rows = response.get("segments") if isinstance(response, Mapping) else None
    if not parts or not isinstance(rows, list) or len(rows) != len(parts):
        raise ReceiptError("分段回执数量不一致")
    offsets = []
    for sequence, (part, row) in enumerate(zip(parts, rows)):
        if (not isinstance(part, Mapping) or not isinstance(row, Mapping)
                or type(row.get("sequence")) is not int or type(part.get("sequence")) is not int
                or part["sequence"] != sequence or row["sequence"] != sequence):
            raise ReceiptError("归档分段回执顺序不一致")
        size, received = part.get("size_bytes"), row.get("received_bytes")
        if type(size) is not int or type(received) is not int or not 0 <= received <= size:
            raise ReceiptError("分段回执偏移不在原始分段范围内")
        offsets.append(received)
    return offsets


def review_text(detail: Mapping, submission_revision: int, status: str) -> str:
    if status == "PENDING":
        return "待审批"
    if status not in {"APPROVED", "REJECTED"}:
        return ""
    label = "已批准" if status == "APPROVED" else "已驳回"
    history = detail.get("factory_review_history") if detail.get("data_domain") == "FACTORY" else detail.get("revisions")
    for row in reversed(history if isinstance(history, list) else []):
        if not isinstance(row, Mapping) or not submission_revision or str(row.get("revision")) != str(submission_revision):
            continue
        decision = str(row.get("decision") or row.get("status") or "").upper()
        if decision and decision not in {status, "APPROVE" if status == "APPROVED" else "REJECT"}:
            continue
        reason = row.get("review_reason") or row.get("reason") or "未提供审核意见"
        stamp = row.get("reviewed_at") or row.get("created_at")
        # Keep the visible rationale, not an unrestricted local copy of reviewer identities.
        return " · ".join(str(value) for value in (label, f"v{submission_revision}", reason, stamp) if value)[:2000]
    return label + " · 未提供本版审核意见"
