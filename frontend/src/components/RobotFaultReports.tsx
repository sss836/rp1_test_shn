import { useRef, useState, type FormEvent } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { apiRequest, ApiError, requestId } from "../client";
import { formatDate } from "../navigation";
import type { AssetSummary, ExecutionListItem } from "../types";
import { ErrorState, LoadMore, Panel } from "./Workbench";
import "./robotFaultReports.css";

const kinds = { FALL: "摔倒", UNSTABLE: "失稳 / 险些摔倒", PROTECTION: "保护停机", OTHER: "其他异常" };
const stop = { YES: "已中断", NO: "未中断", UNKNOWN: "待核实" };
type Entry = { kind: keyof typeof kinds; occurred_at: string; station: string; action: string; description: string; test_stopped: keyof typeof stop; evidence_note: string; execution_id: string | null };
type Report = Entry & { id: string; reporter_name: string; reported_at: string };
type Page = { items: Report[]; can_report: boolean; next_cursor: number | null };

function localNow() {
  const now = new Date();
  return new Date(now.getTime() - now.getTimezoneOffset() * 60_000).toISOString().slice(0, 19);
}

export function RobotFaultReports({ asset, executions, openExecution }: {
  asset: AssetSummary; executions: ExecutionListItem[]; openExecution: (id: string) => void;
}) {
  const root = `/api/v1/assets/${encodeURIComponent(asset.id)}/fault-reports`;
  const ledger = useInfiniteQuery({
    queryKey: ["robot-fault-reports", asset.id],
    initialPageParam: null as number | null,
    queryFn: ({ pageParam, signal }) => apiRequest<Page>(root + (pageParam == null ? "" : `?before=${pageParam}`), { signal }),
    getNextPageParam: page => page.next_cursor ?? undefined
  });
  const [editing, setEditing] = useState(false);
  const [when, setWhen] = useState("");
  const [error, setError] = useState("");
  const [receipt, setReceipt] = useState("");
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);
  const [frozen, setFrozen] = useState<{ key: string; body: Entry } | null>(null);
  async function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current) return;
    const data = new FormData(event.currentTarget);
    const value = (name: string) => String(data.get(name) ?? "").trim();
    const attempt = frozen ?? { key: requestId(), body: {
      kind: value("kind") as Entry["kind"], occurred_at: new Date(when).toISOString(), station: value("station"),
      action: value("action"), description: value("description"), test_stopped: value("test_stopped") as Entry["test_stopped"],
      evidence_note: value("evidence_note"), execution_id: value("execution_id") || null
    } };
    inFlight.current = true; setBusy(true); setError(""); setFrozen(attempt);
    try {
      const row = await apiRequest<Report>(root, { method: "POST", body: JSON.stringify(attempt.body),
        headers: { "Idempotency-Key": attempt.key }, timeoutMs: 15000 });
      setReceipt(row.id); setEditing(false); setFrozen(null);
      await ledger.refetch();
    } catch (e) {
      const definitive = e instanceof ApiError && [400, 403, 404, 422].includes(e.status);
      if (definitive) setFrozen(null);
      const detail = e instanceof Error ? e.message : "上报失败";
      setError(definitive ? detail : detail + "。回执未确认，请保留本页，重试本次提交。");
    } finally { inFlight.current = false; setBusy(false); }
  }
  const reports = ledger.data?.pages.flatMap(p => p.items) ?? [];
  return <Panel title="现场故障记录" eyebrow="RESEARCH FAULT REPORTS">
    {receipt && <p role="status">已登记。故障编号 <code>{receipt}</code>，可填入本次测试的核实备注。</p>}
    {ledger.isError && <ErrorState error={ledger.error} retry={() => void ledger.refetch()} />}
    {!editing && ledger.data?.pages[0]?.can_report && <button type="button" onClick={() => {
      setWhen(localNow()); setEditing(true); setReceipt(""); setError("");
    }}>上报机器人故障</button>}
    {editing && <form className="robot-fault-form" onSubmit={send}><fieldset disabled={!!frozen || busy}><legend>记录现场现象 · SN {asset.serial_number}</legend>
      <label>故障类型<select name="kind" required defaultValue=""><option value="" disabled>请选择</option>{Object.entries(kinds).map(([k,v]) => <option key={k} value={k}>{v}</option>)}</select></label>
      <label>发生时间（本机时间）<input type="datetime-local" step="1" value={when} onChange={e => setWhen(e.target.value)} required /></label>
      <label>工位<input name="station" maxLength={100} required /></label>
      <label>当时动作<input name="action" placeholder="例如空载行走、转向" maxLength={100} required /></label>
      <label>测试是否中断<select name="test_stopped" defaultValue="UNKNOWN">{Object.entries(stop).map(([k,v]) => <option key={k} value={k}>{v}</option>)}</select></label>
      <label>关联测试<select name="execution_id" defaultValue=""><option value="">尚未归档 / 不关联</option>{executions.map(e => <option key={e.id} value={e.id}>{e.code} · {e.test_case_name}</option>)}</select></label>
      <label>现场经过<textarea name="description" maxLength={1000} required placeholder="记录看到的现象，原因可以暂时未知。" /></label>
      <label>证据线索（选填）<input name="evidence_note" maxLength={500} placeholder="如原始记录编号、录像文件名和时间点。此处不上传文件。" /></label>
    </fieldset>
    {error && <p role="alert">{error}</p>}
    <button type="submit" disabled={busy}>{busy ? "提交中…" : frozen ? "重试本次提交" : "提交故障记录"}</button>
    {!frozen && <button type="button" onClick={() => setEditing(false)}>取消</button>}
    </form>}
    {ledger.isLoading && <p>正在读取该机的现场记录…</p>}
    {ledger.isSuccess && !reports.length && <p>该机暂无人工上报的故障记录。</p>}
    {reports.map(r => <details className="robot-fault-item" key={r.id}><summary>{formatDate(r.occurred_at)} · {kinds[r.kind]} · {r.action} · {stop[r.test_stopped]}</summary>
      <p>{r.description}</p><div>工位 {r.station} · 上报人 {r.reporter_name} · 提交于 {formatDate(r.reported_at)}</div>
      {r.evidence_note && <p>证据线索：{r.evidence_note}</p>}
      {r.execution_id && <button type="button" onClick={() => openExecution(r.execution_id!)}>查看关联测试</button>}
      <p>故障编号 <code>{r.id}</code></p>
    </details>)}
    {reports.length > 0 && <LoadMore hasMore={!!ledger.hasNextPage} loading={ledger.isFetchingNextPage} failed={ledger.isFetchNextPageError} onLoad={() => void ledger.fetchNextPage()} />}
    <p>此处保留现场观察。正式 MTBF 故障次数按另行核实的独立故障统计。</p>
  </Panel>;
}
