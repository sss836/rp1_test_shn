#!/usr/bin/env python3
"""Read-only backlog report for the site manufacturing database.

Counts unfinished and failed mfg_outbox events per kind, PENDING result archives and
approval tasks per state. Use it before enabling Feishu to see how much history the
worker will send at once.

The script runs one READ ONLY transaction and rolls it back; it never writes. It needs
SQLAlchemy and psycopg, which the manufacturing image has, so run it inside mfg-api:

    docker compose -p rp1-site-manufacturing -f compose.yml exec -T mfg-api \
        python - --json < scripts/mfg_outbox_report.py

The connection URL comes from --database-url or MFG_DATABASE_URL and is never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

OUTBOX = """SELECT kind,
    count(*) FILTER (WHERE done_at IS NULL AND failed_at IS NULL) AS open,
    count(*) FILTER (WHERE done_at IS NULL AND failed_at IS NULL AND next_at <= now()) AS due,
    count(*) FILTER (WHERE failed_at IS NOT NULL) AS failed,
    min(next_at) FILTER (WHERE done_at IS NULL AND failed_at IS NULL) AS oldest_open
  FROM mfg_outbox
  WHERE done_at IS NULL
  GROUP BY kind ORDER BY kind"""
ARCHIVES = """SELECT source_kind, count(*) AS pending FROM mfg_result_archives
  WHERE status = 'PENDING' GROUP BY source_kind ORDER BY source_kind"""
TASKS = """SELECT kind, state, count(*) AS tasks FROM mfg_approval_tasks
  GROUP BY kind, state ORDER BY kind, state"""


def collect(url: str) -> dict:
    from sqlalchemy import create_engine, text

    engine = create_engine(url, hide_parameters=True)
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = lambda sql: [dict(r) for r in conn.execute(text(sql)).mappings()]  # noqa: E731
            outbox = rows(OUTBOX)
            archives = rows(ARCHIVES)
            tasks = rows(TASKS)
            conn.rollback()
    finally:
        engine.dispose()
    for row in outbox:
        row["oldest_open"] = row["oldest_open"].isoformat() if row["oldest_open"] else None
    return {
        "outbox": outbox,
        "outbox_totals": {key: sum(r[key] for r in outbox) for key in ("open", "due", "failed")},
        "pending_archives": {r["source_kind"]: r["pending"] for r in archives},
        "pending_archives_total": sum(r["pending"] for r in archives),
        "approval_tasks": tasks,
    }


def render(report: dict) -> str:
    lines = ["mfg_outbox（未完成 = done_at 和 failed_at 均为空；已失败 = failed_at 非空）",
             f"{'kind':<28}{'未完成':>8}{'已到期':>8}{'已失败':>8}  最早 next_at"]
    for r in report["outbox"]:
        lines.append(f"{r['kind']:<28}{r['open']:>8}{r['due']:>8}{r['failed']:>8}  {r['oldest_open'] or '—'}")
    t = report["outbox_totals"]
    lines += [f"{'合计':<28}{t['open']:>8}{t['due']:>8}{t['failed']:>8}", "",
              f"mfg_result_archives status='PENDING'：{report['pending_archives_total']}"]
    lines += [f"  {kind}: {n}" for kind, n in report["pending_archives"].items()]
    lines += ["", "mfg_approval_tasks（kind / state）"]
    lines += [f"  {r['kind']} / {r['state']}: {r['tasks']}" for r in report["approval_tasks"]] or ["  （无）"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", help="默认读取环境变量 MFG_DATABASE_URL")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    url = args.database_url or os.environ.get("MFG_DATABASE_URL")
    if not url:
        parser.error("需要 --database-url 或 MFG_DATABASE_URL")
    report = collect(url)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
