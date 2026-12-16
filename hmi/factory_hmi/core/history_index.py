"""Persistent local read model; acquisition and sealed facts remain unchanged."""

import json
import sqlite3
from contextlib import closing


class HistoryIndex:
    VIEW_VERSION = "local-business-v4"

    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS runs(test_id TEXT PRIMARY KEY,started TEXT,sn TEXT,bench TEXT,domain TEXT,payload TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS ledger_rows(test_id TEXT PRIMARY KEY,line BLOB NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS run_order ON runs(started DESC,test_id DESC)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS metadata(k TEXT PRIMARY KEY,v TEXT)")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA cache_size=-2048")
        return db

    @staticmethod
    def _csv_row(item):
        from factory_hmi.execution_history import history_csv

        return b"".join(history_csv([item])).split(b"\n", 1)[1]

    def ledger_chunks(self):
        """Caller holds the publication lock. No per-row business view rebuild."""
        from factory_hmi.execution_history import history_csv

        with closing(self.connect()) as db:
            missing = db.execute(
                "SELECT 1 FROM runs LEFT JOIN ledger_rows USING(test_id) WHERE line IS NULL LIMIT 1"
            ).fetchone()
            if missing:
                # Older binaries may have added rows since the read model was built.
                rows = db.execute(
                    "SELECT payload FROM runs ORDER BY started DESC,test_id DESC"
                )
                yield from history_csv(json.loads(row[0]) for row in rows)
                return
            yield from history_csv([])
            cursor = db.execute(
                "SELECT line FROM runs JOIN ledger_rows USING(test_id) ORDER BY started DESC,test_id DESC"
            )
            while batch := cursor.fetchmany(128):
                yield b"".join(line for (line,) in batch)

    def put(self, item):
        from factory_hmi.execution_history import instant

        when = instant(item.get("started_at"))
        started = when.isoformat() if when is not None else ""
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO ledger_rows VALUES (?,?)",
                (item["test_id"], self._csv_row(item)),
            )
            db.execute(
                "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?)",
                (
                    item["test_id"],
                    started,
                    item.get("sample_id", ""),
                    item.get("bench_id", ""),
                    item.get("data_domain", "UNCLASSIFIED"),
                    json.dumps(item, ensure_ascii=False),
                ),
            )

    def replace_all(self, items):
        """One commit replaces the read model. Never touch sealed executions."""
        from factory_hmi.execution_history import instant

        db = self.connect()
        try:
            db.execute("CREATE TEMP TABLE rebuilt AS SELECT * FROM runs WHERE 0")
            db.execute(
                "CREATE TEMP TABLE new_rows AS SELECT * FROM ledger_rows WHERE 0"
            )
            with db:
                for item in items:
                    db.execute(
                        "INSERT INTO new_rows VALUES (?,?)",
                        (item["test_id"], self._csv_row(item)),
                    )
                    when = instant(item.get("started_at"))
                    db.execute(
                        "INSERT INTO rebuilt VALUES(?,?,?,?,?,?)",
                        (
                            item["test_id"],
                            when.isoformat() if when else "",
                            item.get("sample_id", ""),
                            item.get("bench_id", ""),
                            item.get("data_domain", "UNCLASSIFIED"),
                            json.dumps(item, ensure_ascii=False),
                        ),
                    )
                db.execute("DELETE FROM ledger_rows")
                db.execute("INSERT INTO ledger_rows SELECT * FROM new_rows")
                db.execute("DELETE FROM runs")
                db.execute("INSERT INTO runs SELECT * FROM rebuilt")
                db.executemany(
                    "INSERT OR REPLACE INTO metadata VALUES(?,?)",
                    [("initialized", "1"), ("view_version", self.VIEW_VERSION)],
                )
        finally:
            db.close()

    def initialized(self):
        with closing(self.connect()) as db, db:
            values = dict(
                db.execute(
                    "SELECT k,v FROM metadata WHERE k IN ('initialized','view_version')"
                )
            )
        return (
            values.get("initialized") == "1"
            and values.get("view_version") == self.VIEW_VERSION
        )

    def finish_rebuild(self):
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO metadata VALUES ('initialized','1')")
            db.execute(
                "INSERT OR REPLACE INTO metadata VALUES ('view_version',?)",
                (self.VIEW_VERSION,),
            )

    def page(
        self,
        *,
        limit=100,
        offset=0,
        start_at="",
        end_at="",
        sn="",
        data_domain="",
        bench="",
        cursor=None,
    ):
        if limit is None or not 1 <= limit <= 500 or offset < 0:
            raise ValueError("history page limit must be 1..500")
        from factory_hmi.execution_history import history_bounds

        begin, finish = history_bounds(start_at, end_at)
        start_at = begin.isoformat() if begin else ""
        end_at = finish.isoformat() if finish else ""
        clauses = []
        args = []
        for sql, value in [
            ("started>=?", start_at),
            ("started<?", end_at),
            ("instr(lower(sn),lower(?))>0", sn.strip()),
            ("domain=?", data_domain),
            ("instr(lower(bench),lower(?))>0", bench.strip()),
        ]:
            if value:
                clauses.append(sql)
                args.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with closing(self.connect()) as db, db:
            total = db.execute("SELECT count(*) FROM runs" + where, args).fetchone()[0]
            if cursor:
                import base64

                try:
                    value = json.loads(
                        base64.b64decode(cursor, altchars=b"-_", validate=True)
                    )
                    if (
                        not isinstance(value, list)
                        or len(value) != 2
                        or not all(isinstance(v, str) for v in value)
                    ):
                        raise ValueError("expected a timestamp and execution ID")
                    t, k = value
                except (TypeError, ValueError) as exc:
                    raise ValueError("invalid history cursor") from exc
                clauses.append("(started,test_id)<(?,?)")
                args.extend([t, k])
                where = " WHERE " + " AND ".join(clauses)
                offset = 0
            rows = db.execute(
                "SELECT started,test_id,payload FROM runs"
                + where
                + " ORDER BY started DESC,test_id DESC LIMIT ? OFFSET ?",
                (*args, limit + 1, offset),
            ).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = None
        if more and rows:
            import base64

            next_cursor = base64.urlsafe_b64encode(
                json.dumps(rows[-1][:2]).encode()
            ).decode()
        return {
            "items": [json.loads(row[2]) for row in rows],
            "total": total,
            "offset": offset,
            "limit": limit,
            "next_cursor": next_cursor,
        }
