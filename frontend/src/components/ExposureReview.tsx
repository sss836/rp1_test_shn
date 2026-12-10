import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiRequest } from "../client";

type Item = { id: string; asset: string; seconds: number; state: string; revision: string; blockers: string[]; reason: string; started_at: string | null; ended_at: string | null };
type Result = { items: Item[]; collected_seconds: number; next_cursor: string | null; can_edit: boolean };
const names: Record<string, string> = { INCLUDED: "有效", EXCLUDED: "排除", PENDING: "待认定" };
export function ExposureReview({ campaign, scope, scopeId }: { campaign: string; scope: string; scopeId?: string | null }) {
  const queryClient = useQueryClient();
  const path = `/api/v1/campaigns/${campaign}/mtbf/${encodeURIComponent(scope)}/exposure-review`;
  const [cursor, setCursor] = useState<string | null>(null);
  const query = useQuery({ queryKey: ["exposure-review", campaign, scope, scopeId, cursor], queryFn: ({ signal }) => apiRequest<Result>(`${path}?${new URLSearchParams({ ...(cursor ? { cursor } : {}), ...(scopeId ? { scope_id: scopeId } : {}) })}`, { signal }) });
  const [selected, setSelected] = useState<Record<string, string>>({});
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  async function apply(decision: string) {
    setBusy(true); setMessage("");
    try {
      const result = await apiRequest<{ recalculation: string }>(path, { method: "POST", body: JSON.stringify({ items: Object.entries(selected).map(([id, revision]) => ({ id, revision })), decision, reason, scope_id: scopeId }) });
      setSelected({}); setReason(""); await query.refetch(); await queryClient.invalidateQueries({ queryKey: ["mtbf-conclusions"] }); setMessage(result.recalculation === "queued" ? "本批次已保存，统计正在重新计算。采集不受影响。" : "本批次已保存；本范围尚未启用统计配置，采集不受影响。");
    } catch (error) { setMessage(error instanceof Error ? error.message : "保存失败，请刷新核对后重试"); }
    finally { setBusy(false); }
  }
  return <section aria-label="暴露时段认定">
    <h2>暴露时段认定</h2>
    <p>采集事实不等于有效时长。已认定时段自动归集；证据不足或规则不明确的时段保留待认定，不影响本地采集。</p>
    {!scopeId && <p role="alert">当前结论缺少范围版本身份，已禁用认定。<button onClick={() => void queryClient.invalidateQueries({ queryKey: ["mtbf-conclusions"] })}>刷新结论</button></p>}
    {query.isError && <p role="alert">认定清单暂不可用或统计版本已变化，不影响采集。<button onClick={() => { void queryClient.invalidateQueries({ queryKey: ["mtbf-conclusions"] }); void query.refetch(); }}>刷新结论并重试</button></p>}
    {query.data && <>
      <p>当前清单已采集 {(Number(query.data.collected_seconds) / 3600).toFixed(2)} h；{Object.entries(names).map(([state, name]) => `${name} ${(query.data!.items.filter(x => x.state === state).reduce((n,x) => n + Number(x.seconds),0) / 3600).toFixed(2)} h`).join("；")}</p>
      <p>当前页最多500段，以下合计只统计当前页。</p>
      <p>每批最多100段。纳入仅支持已批准的简单规则；复杂规则需专项认定。此处时长为原始区间合计，正式统计以去重计算快照为准。</p>
      <div style={{ maxHeight: 360, overflow: "auto" }}>{query.data.items.map(item => <label key={item.id} style={{ display: "block" }}>
        <input type="checkbox" disabled={busy || !scopeId || !query.data?.can_edit || (!selected[item.id] && Object.keys(selected).length >= 100)} checked={Boolean(selected[item.id])} onChange={event => setSelected(old => { const next = { ...old }; if (event.target.checked) next[item.id] = item.revision; else delete next[item.id]; return next; })} />
        {item.asset} · {item.started_at ?? "时间缺失"} · {(Number(item.seconds)/3600).toFixed(2)} h · {names[item.state]} {item.blockers.length ? `（${item.blockers.join("；")}）` : "（可按已发布规则纳入）"} {item.reason && `原因：${item.reason}`}
      </label>)}</div>
      <button disabled={busy || !cursor} onClick={() => { setSelected({}); setCursor(null); }}>最新时段</button>
      <button disabled={busy || !query.data.next_cursor} onClick={() => { setSelected({}); setCursor(query.data!.next_cursor); }}>更早时段</button>
      <label>本批次认定依据 / 排除原因<input value={reason} maxLength={1000} disabled={busy} onChange={e => setReason(e.target.value)} /></label>
      {Object.entries(names).map(([decision,name]) => <button key={decision} disabled={busy || !scopeId || !query.data?.can_edit || !reason.trim() || !Object.keys(selected).length} onClick={() => void apply(decision)}>{decision === "PENDING" ? "恢复待认定" : `批量${name}`}</button>)}
    </>}
    {message && <p role="status">{message}</p>}
  </section>;
}
