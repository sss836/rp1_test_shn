import { useInfiniteQuery } from "@tanstack/react-query";
import { apiRequest } from "../client";
import { formatDate } from "../navigation";
import { ErrorState, LoadMore, Panel } from "./Workbench";

type Item = { id: string; code: string; test_name: string; station: string; tester: string | null; started_at: string | null; declared_seconds: number | null; verdict: string | null; submission_status: string | null };
type Page = { items: Item[]; next_cursor: number | null };
const statuses: Record<string, string> = { PENDING: "待审核", APPROVED: "已批准", REJECTED: "已驳回" };
const verdicts: Record<string, string> = { passed: "通过", failed: "不通过", blocked: "受阻 / 无法完成" };

function displayDuration(seconds: number) {
  const ms = Math.round(seconds * 1000);
  const hours = Math.floor(ms / 3600000), minutes = Math.floor(ms / 60000) % 60, rest = ms % 60000 / 1000;
  return [hours ? `${hours} 小时` : "", minutes ? `${minutes} 分` : "", rest || !ms ? `${rest} 秒` : ""].filter(Boolean).join(" ");
}

export function RobotTestRecords({ id, open }: { id: string; open: (id: string) => void }) {
  const q = useInfiniteQuery({queryKey:["robot-test-records",id], initialPageParam:null as number | null,
    queryFn:({pageParam,signal}) => apiRequest<Page>(`/api/v1/assets/${encodeURIComponent(id)}/test-records` + (pageParam == null ? "" : `?before=${pageParam}`),{signal}),
    getNextPageParam:p => p.next_cursor ?? undefined});
  const rows = q.data?.pages.flatMap(p => p.items) ?? [];
  return <Panel title="上位机测试提交记录" eyebrow="RESEARCH SUBMISSIONS">
    <p>按本机的研发样品身份归集。可见范围内的待审、驳回和已批准记录都保留，有效运行时长为测试员申报值。</p>
    {q.isLoading && <p>正在读取提交记录…</p>}
    {q.isError && <ErrorState error={q.error} retry={() => void q.refetch()} />}
    {q.isSuccess && !rows.length && <p>暂无可见的已提交记录。</p>}
    {rows.length > 0 && <div className="table-scroll"><table className="data-table">
    <thead><tr>{["测试 / 档案","开始时间","测试员 / 工位","申报时长","现场结论","归档审核"].map(t => <th key={t}>{t}</th>)}</tr></thead>
    <tbody>{rows.map(r => <tr key={r.id}><td><button type="button" className="link-button" onClick={() => open(r.id)}>{r.test_name}</button><small>{r.code}</small></td><td>{r.started_at ? formatDate(r.started_at) : "未申报"}</td><td>{r.tester || "未记录"} · {r.station}</td><td>{r.declared_seconds == null ? "未申报" : displayDuration(r.declared_seconds)}</td><td>{verdicts[r.verdict ?? ""] ?? "未记录"}</td><td>{statuses[r.submission_status ?? ""] ?? "待核实"}</td></tr>)}</tbody></table></div>}
    {rows.length > 0 && <LoadMore hasMore={!!q.hasNextPage} loading={q.isFetchingNextPage} failed={q.isFetchNextPageError} onLoad={() => void q.fetchNextPage()} />}
  </Panel>;
}
