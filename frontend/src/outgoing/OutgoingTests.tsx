import { useState, type FormEvent, type ReactNode } from "react";
import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { useAuth } from "../auth";
import { ApiError, apiRequest } from "../client";
import { ErrorState, LoadingState, PageTitle } from "../components/Workbench";
import { formatDate, type OutgoingView, type View } from "../navigation";
import catalog from "./catalog.json";
import { WorkOrders } from "./WorkOrders";

const root = "/api/v1/factory/outgoing";
const projects = catalog.rows.filter(row => row.level === "项目");
const labels: Record<string,string> = {
  READY:"就绪", UPLOADING:"上传中", FAILED:"失败", full:"完整提交", partial:"部分提交"
};
const verdicts = ["通过", "不通过", "待复核", "中断", "未测试", "不适用"] as const;
type VerdictCounts = Partial<Record<(typeof verdicts)[number], number>>;
type Navigate = (view: View, id?: string) => void;
type Unit = {sn:string; model:string; robot_id?:string; order_no?:string; counts?:VerdictCounts; last_tested_at?:string; simulated?:boolean};
type Result = {id:string; serial_number?:string; source_id:string; source_kind:string; model:string; revision:number; submitted_at:string; submission_mode?:string; submitter_name?:string; filename?:string};
type Evidence = {id:string; state:string; archive_id?:string};
type UnitDetail = Unit & {projects:{case_code:string; test_name:string; verdict:string; archive_id?:string}[]; archives:Result[]; evidence:Evidence[]};
type Row = {id:number; cells:string[]; source_archive_id?:string};
type RecordDetail = Result & {filename:string; sha256:string; rows:Row[]; effective_rows?:Row[]; evidence:Evidence[]};
type Listing<T> = {items:T[];next_cursor:string|null};
type Overview = {throughput:number; station_submissions?: {submissions:number}[]; fpy?: {completed:number}; online_stations:number; includes_simulated:boolean};
type LedgerCountsRow = {passed:number; not_applicable:number; pending:number; conflicts:number; warnings:number};
type LedgerProgressRow = LedgerCountsRow & {cycle_id:string; sn:string; n:number; model?:string|null; event_count:number;
  last_event_at?:string|null; last_station?:string|null; revision?:number|null; overall?:string|null; report_id?:string|null;
  report_state?:string|null; submission_state:string; notification?:{state:string; error?:string|null}|null};
type LedgerRow = {row_key:string; name:string; display:string; original:string; status:string; warning:string};
type LedgerSubmission = {id:string; revision:number; overall:string; executor_name?:string; station_id?:string|null;
  submitted_at:string; report_id:string; report_state:string};
type LedgerDetail = {cycle?:{n:number; state:string}; model?:string|null; event_count?:number; rows?:LedgerRow[]; submissions?:LedgerSubmission[]};
// Live ledger states from mfg-api /factory/robot-ledgers (submission, report rendering, Feishu card).
const ledgerLabels: Record<string,string> = {
  NOT_SUBMITTED:"未最终提交", SUBMITTED:"已最终提交", NEW_RECORDS_AFTER_SUBMISSION:"提交后有新记录，需重新提交",
  PENDING:"报告生成中", FAILED:"飞书发送失败", WAITING_REPORT:"报告生成中", QUEUED:"飞书排队中", SENDING:"飞书发送中",
  SENT:"飞书已发送", UNCONFIGURED:"未配置飞书群"
};
function ledgerLabel(value?:string|null) {return value ? ledgerLabels[value] ?? value : "—";}
function label(value?:string) {return value ? labels[value] ?? value : "—";}
function Badge({value}:{value?:string}) {
  const tone = ["不通过","FAILED"].includes(value ?? "") ? "bad" : ["通过","READY"].includes(value ?? "") ? "good" : ["待复核","中断"].includes(value ?? "") ? "pending" : "";
  return <span className={"out-badge "+tone}>{label(value)}</span>;
}
function TestProgress({counts}: {counts?: VerdictCounts}) {
  if (!counts || Object.keys(counts).length === 0) return <>暂无项目统计</>;
  const applicable = verdicts.reduce((n, verdict) => n + (verdict === "不适用" ? 0 : counts[verdict] ?? 0), 0);
  return <>{counts["通过"] ?? 0} / {applicable} 项通过
    {verdicts.filter(v => ["不通过","待复核","中断"].includes(v) && counts[v]).map(v =>
      <span key={v}> · {counts[v]} 项<Badge value={v}/></span>)}</>;
}
function useRead<T>(path:string, refresh: number | false = false) {
  const {session}=useAuth();
  return useQuery({queryKey:["outgoing",session?.user.id,path],queryFn:({signal})=>apiRequest<T>(root+path,{signal,timeoutMs:20000}),retry:false,refetchInterval:refresh,staleTime:0,gcTime:0});
}
function Read<T>({query,children}:{query:UseQueryResult<T>;children:(data:T)=>ReactNode}) {
  if(query.error instanceof ApiError && query.error.code==="mfg_unconfigured")return <section role="status"><h2>量产数据源待接入</h2><p>配置量产只读账号后，这里将显示整机记录与报告。出厂检验目录和平台工厂测试可继续使用。</p><button onClick={()=>void query.refetch()}>重新读取</button></section>;
  if(query.isError)return <ErrorState error={query.error} retry={()=>void query.refetch()}/>;
  if(!query.data)return <LoadingState label="正在读取量产记录"/>;
  return <>{children(query.data)}<div className="out-refresh">读取于 {formatDate(new Date(query.dataUpdatedAt).toISOString())}<button disabled={query.isFetching} onClick={()=>void query.refetch()}>刷新</button></div></>;
}
function Table({heads,children}:{heads:string[];children:ReactNode}) {
  return <div className="out-scroll" tabIndex={0}><table><thead><tr>{heads.map(h=><th scope="col" key={h}>{h}</th>)}</tr></thead><tbody>{children}</tbody></table></div>;
}
function ArchiveTable({items,open}:{items:Result[];open:(id:string)=>void}) {
  if(!items.length)return <p>暂无匹配的量产提交记录。</p>;
  return <Table heads={["SN / 版本","工位 / 来源","提交时间","操作"]}>{items.map(a=><tr key={a.id}>
    <td>{a.serial_number && <strong>{a.serial_number} · </strong>}V{a.revision} · {label(a.submission_mode)}</td><td>{a.source_id} · {a.source_kind==="simulated"?"模拟":a.source_kind==="real"?"实机":"未提供"}</td>
    <td>{formatDate(a.submitted_at)}</td><td><button onClick={()=>open(a.id)}>查看归档</button></td></tr>)}</Table>;
}
function Catalog({id,navigate}:{id:string|null;navigate:Navigate}) {
  const project=projects.find(p=>p.case_code===id);
  if(id && !project)return <p>未找到此检验项目。<button onClick={()=>navigate("outgoing-catalog")}>返回目录</button></p>;
  if(project){
    const children=catalog.rows.filter(r=>r.case_code===id && r.level==="子项");
    return <><PageTitle eyebrow={project.case_code} title={project.test_name} trailing={<button onClick={()=>navigate("outgoing-catalog")}>返回目录</button>}/>
      <section><h2>出厂检验标准</h2><dl className="out-meta"><dt>检验类别</dt><dd>{project.category}</dd><dt>适用机型</dt><dd>{id==="SYS-011"?"24 轴":id==="SYS-013"?"28 轴":"24 轴 / 28 轴"}</dd></dl><p>{project.criterion}</p></section>
      {children.length>0 && <section><h2>子项与判据</h2><Table heads={["原始检查 ID","测试项目","通过标准"]}>{children.map(r=><tr key={r.source_id}><td>{r.source_id}</td><td>{r.test_name}</td><td>{r.criterion}</td></tr>)}</Table></section>}</>;
  }
  return <><PageTitle eyebrow="INSPECTION CATALOG" title="出厂检验目录" description={projects.length+" 个项目 · "+(catalog.rows.length-projects.length)+" 个子项"}/>
    <div className="out-catalog">{projects.map(p=><button key={p.case_code} onClick={()=>navigate("outgoing-catalog",p.case_code)}><small>{p.case_code} · {p.category}</small><strong>{p.test_name}</strong><span>{p.case_code==="SYS-011"?"仅 24 轴适用":p.case_code==="SYS-013"?"仅 28 轴适用":"24 轴 / 28 轴"}</span></button>)}</div></>;
}
function Records({mode,navigate,compact=false}:{mode:"units"|"archives";navigate:Navigate;compact?:boolean}) {
  const units=mode==="units";
  const [filters,setFilters]=useState(""),[cursors,setCursors]=useState<string[]>([]);
  const params=new URLSearchParams(filters);
  if(cursors.length)params.set("cursor",cursors[cursors.length-1]);
  const query=useRead<Listing<Unit|Result>>("/"+mode+"?"+params);
  function search(event:FormEvent<HTMLFormElement>){
    event.preventDefault();
    const next=new URLSearchParams();
    for(const [key,value] of new FormData(event.currentTarget))if(typeof value==="string" && value.trim())next.set(key,value.trim());
    setFilters(next.toString());setCursors([]);
  }
  return <section><h2>{compact?"整机测试台账":units?"查询整机":"结果查询"}</h2>
    {!compact && <form className="out-filter" onSubmit={search}><label>{units?"整机 SN / 机器人编号":"整机 SN"}<input name={units?"q":"serial_number"} maxLength={96}/></label>
      <label>{units?"工单":"上位机编号"}<input name={units?"work_order":"source_id"} maxLength={96}/></label>
      {units && <label>项目结果<select name="summary_state"><option value="">全部</option><option value="HAS_FAIL">存在不通过项</option></select></label>}<button>查询</button></form>}
    <Read query={query}>{page=><>{units? page.items.length?<Table heads={["整机 SN","机型","所属工单","最新项目结果","最近提交时间","操作"]}>{(page.items as Unit[]).slice(0,compact?6:undefined).map(u=><tr key={u.sn}>
      <td><strong>{u.sn}</strong>{u.simulated && " · 含模拟"}</td><td>{u.model}</td><td>{u.order_no||"—"}</td><td><TestProgress counts={u.counts}/></td><td>{u.last_tested_at ? formatDate(u.last_tested_at) : "—"}</td>
      <td><button onClick={()=>navigate("outgoing-units",u.sn)}>检验详情</button></td></tr>)}</Table>:<p>暂无匹配的量产整机。</p>:<ArchiveTable items={page.items as Result[]} open={id=>navigate("outgoing-results",id)}/>}
      <div className="out-pager">{compact?<button onClick={()=>navigate("outgoing-units")}>全部整机</button>:<>
      {cursors.length>0 && <button onClick={()=>setCursors(c=>c.slice(0,-1))}>上一页</button>}{page.next_cursor && <button onClick={()=>setCursors(c=>[...c,page.next_cursor!])}>下一页</button>}</>}</div></>}</Read></section>;
}
function OverviewPage({navigate}:{navigate:Navigate}) {
  const query=useRead<Overview>("/overview", 30_000);
  return <><PageTitle eyebrow="FACTORY OVERVIEW" title="整机出厂总览" description="按整机 SN 查看检验结果、提交历史与测试报告。"/>
    <Read query={query}>{o=><><div className="out-metrics">{[["已建档整机",o.throughput],["测试提交记录",o.station_submissions?.reduce((n,s)=>n+s.submissions,0) ?? "—"],["已完成全部项目测试",o.fpy?.completed ?? "—"],["在线工位",o.online_stations]].map(([name,v])=><div key={name}><small>{name}</small><strong>{v}</strong></div>)}</div>{o.includes_simulated && <p>量产服务汇总包含模拟记录。</p>}</>}</Read>
    {query.isSuccess && <StationSharing />}
    {query.isSuccess && <LedgerProgress navigate={navigate}/>}
    {query.isSuccess && <div className="out-overview-body"><Records mode="units" compact navigate={navigate}/><OverviewFocus navigate={navigate}/></div>}<div className="out-shortcuts"><button onClick={()=>navigate("outgoing-catalog")}>出厂检验目录 →</button><button onClick={()=>navigate("factory")}>工厂测试与现场台架 →</button></div></>;
}
type SharedStation = {
  source_id: string; online: boolean; last_seen_at: string | null;
  last_presence?: {robots?: {robot_id?: string; online?: boolean; run?: {name?: string}}[]};
};
function StationSharing() {
  const query = useRead<{items: SharedStation[]}>("/stations", 30_000);
  return <section><h2>上位机在线共享</h2><Read query={query}>{({items}) => items.length ?
    <Table heads={["工位", "连接状态", "机器人与当前测试", "最近上报"]}>{items.map(station => {
      const connected = station.last_presence?.robots?.filter(robot => robot.online && robot.robot_id) ?? [];
      return <tr key={station.source_id}><td>{station.source_id}</td><td>{station.online ? "在线" : "离线"}</td>
        <td>{station.online ? connected.map(robot => [robot.robot_id, robot.run?.name].filter(Boolean).join(" · ")).join("、") || "暂无已连接机器人" : "—"}</td>
        <td>{station.last_seen_at ? formatDate(station.last_seen_at) : "尚未上报"}</td></tr>;
    })}</Table> : <p>等待上位机首次连接。量产账号登录后会自动共享，之后每 5 分钟更新一次。</p>}</Read></section>;
}
function LedgerReportLink({sn,id}:{sn:string;id:string}) {
  return <a className="out-report" href={root+"/ledger/"+encodeURIComponent(sn)+"/reports/"+encodeURIComponent(id)+".pdf"} target="_blank" rel="noreferrer">报告 PDF ↗</a>;
}
function LedgerCounts({row}:{row:LedgerCountsRow}) {
  const total=row.passed+row.not_applicable+row.pending+row.conflicts;
  return <>{row.passed+row.not_applicable} / {total} 项完成
    {row.pending>0 && <span> · 待测试 {row.pending} 项</span>}
    {row.conflicts>0 && <span> · <span className="out-badge bad">{row.conflicts} 项结论冲突须裁决</span></span>}
    {row.warnings>0 && <span> · {row.warnings} 项多工位结论不同</span>}</>;
}
function LedgerSubmissionState({row}:{row:LedgerProgressRow}) {
  if(!row.revision)return <>{ledgerLabel(row.submission_state)}</>;
  const rendered=row.report_state==="RENDERED";
  return <>r{row.revision} · {row.overall} · {ledgerLabel(row.submission_state)}<br/>
    {rendered ? ledgerLabel(row.notification?.state) : ledgerLabel(row.report_state)}
    {rendered && row.report_id && <LedgerReportLink sn={row.sn} id={row.report_id}/>}</>;
}
function LedgerProgress({navigate}:{navigate:Navigate}) {
  const query=useRead<{items:LedgerProgressRow[]}>("/ledger-progress", 15_000);
  return <section><h2>整机测试实时进度</h2>
    <p>任一上位机同步的记录都汇总到这里；最终提交前是进行中数据，不计入正式统计。</p>
    <Read query={query}>{({items})=>items.length ? <Table heads={["整机 SN · 轮次","机型","测试进度","最近记录","提交、报告与飞书","操作"]}>{items.map(row=><tr key={row.cycle_id}>
      <td><strong>{row.sn}</strong> · 第 {row.n} 轮</td><td>{row.model||"—"}</td><td><LedgerCounts row={row}/></td>
      <td>{row.last_station||"—"}{row.last_event_at ? " · "+formatDate(row.last_event_at) : ""}</td>
      <td><LedgerSubmissionState row={row}/></td>
      <td><button onClick={()=>navigate("outgoing-units",row.sn)}>逐项进度</button></td></tr>)}</Table> : <p>暂无进行中的整机测试记录。</p>}</Read></section>;
}
function LedgerSection({sn}:{sn:string}) {
  const query=useRead<LedgerDetail>("/ledger/"+encodeURIComponent(sn), 30_000);
  return <section><h2>实时测试台账</h2><Read query={query}>{d=>!d.rows?.length ? <p>暂无该整机的实时台账记录。</p> : <>
    <p>第 {d.cycle?.n ?? 1} 轮 · {d.event_count ?? 0} 条记录{d.model ? " · "+d.model : ""}。“报告显示”是出厂报告中的写法；“实际结论”是原始记录，供内部复测跟进。</p>
    <Table heads={["项目编号","出厂检验项目","报告显示","实际结论","说明"]}>{d.rows.map(r=><tr key={r.row_key}>
      <td>{r.row_key}</td><td>{r.name}</td><td>{r.display}</td><td><Badge value={r.original}/></td><td>{r.warning||"—"}</td></tr>)}</Table>
    {d.submissions?.length ? <Table heads={["报告版本","整体结论","提交人 / 工位","提交时间","报告"]}>{d.submissions.map(s=><tr key={s.id}>
      <td>r{s.revision}</td><td>{s.overall}</td><td>{s.executor_name||"—"} / {s.station_id||"—"}</td><td>{formatDate(s.submitted_at)}</td>
      <td>{s.report_state==="RENDERED" ? <LedgerReportLink sn={sn} id={s.report_id}/> : ledgerLabel(s.report_state)}</td></tr>)}</Table>
      : <p>尚未最终提交，未生成报告。</p>}</>}</Read></section>;
}
function OverviewFocus({navigate}:{navigate:Navigate}) {
  const query = useRead<Listing<Unit>>("/units?summary_state=HAS_FAIL");
  return <aside className="out-focus"><h2>待跟进整机</h2><img src="/assets/rp1-hero-front.webp" alt=""/>
    <Read query={query}>{({items})=>items.length ? <div><strong>{items[0].sn}</strong><p>{items[0].model} · {items[0].order_no || "工单未提供"}</p>
      <TestProgress counts={items[0].counts}/><p><button onClick={()=>navigate("outgoing-units",items[0].sn)}>查看逐项结果</button></p></div> : <p>暂无存在不通过项的整机。</p>}</Read></aside>;
}
function RawRows({id}:{id:string}) {
  const query=useRead<RecordDetail>("/archives/"+encodeURIComponent(id));
  const [effective,setEffective]=useState(false),[expanded,setExpanded]=useState<number|null>(null);
  return <Read query={query}>{a=>{
    const rows=(effective?a.effective_rows:a.rows)??[], row=rows.find(r=>r.id===expanded);
    if(row)return <><button onClick={()=>setExpanded(null)}>返回原始记录</button><dl className="out-meta">{catalog.columns.map((c,i)=><div key={c}><dt>{c}</dt><dd>{row.cells[i]||"—"}</dd></div>)}</dl></>;
    return <><p>{a.filename} · SHA256 <code>{a.sha256}</code></p>{a.effective_rows && <label><input type="checkbox" checked={effective} onChange={e=>setEffective(e.target.checked)}/> 显示完整快照（含沿用行）</label>}
      <Table heads={["操作",...(effective?["来源归档"]:[]),...catalog.columns]}>{rows.map(r=><tr key={r.id}><td><button onClick={()=>setExpanded(r.id)}>查看全行</button></td>{effective && <td>{r.source_archive_id}</td>}{r.cells.map((v,i)=><td key={i}>{v||"—"}</td>)}</tr>)}</Table></>;
  }}</Read>;
}
type ManifestFile = {path:string;kind:string;bytes:number;sha256:string;source_kind:string};
function Manifest({id}:{id:string}) {
  const query=useRead<{files:ManifestFile[];software_version:string}>("/evidence/"+encodeURIComponent(id)+"/manifest");
  return <Read query={query}>{m=><><p>软件版本 {m.software_version}</p><Table heads={["文件","类型","大小","SHA256","原件"]}>{m.files.map(f=><tr key={f.path}><td>{f.path}</td><td>{f.kind}</td><td>{f.bytes} B</td><td><code>{f.sha256}</code></td><td><a href={root+"/evidence/"+encodeURIComponent(id)+"/file?"+new URLSearchParams({name:f.path})} download>下载</a></td></tr>)}</Table></>}</Read>;
}
function EvidenceList({items}:{items:Evidence[]}) {
  const [open,setOpen]=useState("");
  if(open)return <><button onClick={()=>setOpen("")}>返回文件清单</button><Manifest id={open}/></>;
  if(!items.length)return <p>该记录尚无证据文件。</p>;
  return <Table heads={["证据编号","状态","清单"]}>{items.map(e=><tr key={e.id}><td>{e.id}</td><td><Badge value={e.state}/></td><td>{e.state==="READY" && <button onClick={()=>setOpen(e.id)}>查看文件</button>}</td></tr>)}</Table>;
}
function ReportLink({id}:{id:string}) {
  return <a className="out-report" href={root+"/archives/"+encodeURIComponent(id)+"/latest-report.pdf"} target="_blank" rel="noreferrer">查看最新 PDF 报告 ↗</a>;
}
function UnitRecord({sn,navigate}:{sn:string;navigate:Navigate}) {
  const query=useRead<UnitDetail>("/unit?"+new URLSearchParams({sn}));
  const [tab,setTab]=useState("项目结果");
  return <><PageTitle eyebrow="UNIT INSPECTION" title={sn} trailing={<button onClick={()=>navigate("outgoing-units")}>返回整机台账</button>}/>
    <Read query={query}>{u=>{
      const a=u.archives[0];
      return <div className="out-inspection"><aside><div className="out-portrait"><img src="/assets/rp1-hero-portrait.webp" alt="RP1 整机"/></div><h2>整机测试记录</h2><dl className="out-meta">
        <dt>机型 / 工位</dt><dd>{u.model} / {a?.source_id||"—"}</dd><dt>工单</dt><dd>{u.order_no||"—"}</dd><dt>提交版本</dt><dd>{a?"V"+a.revision+" · "+label(a.submission_mode):"尚无提交"}</dd><dt>最新项目结果</dt><dd><TestProgress counts={u.counts}/></dd></dl>{a && <ReportLink id={a.id}/>}</aside>
        <section><h2>逐项检验结果</h2><div className="out-verdicts">{verdicts.map(v=><span key={v}><Badge value={v}/> {u.projects.filter(project=>project.verdict===v).length}</span>)}</div><nav aria-label="检验详情">{["项目结果","原始 17 列","提交历史","证据文件"].map(t=><button key={t} aria-pressed={t===tab} onClick={()=>setTab(t)}>{t}</button>)}</nav>
          {tab==="项目结果" && <Table heads={["项目编号","出厂检验项目","测试判定","依据"]}>{u.projects.map(p=><tr key={p.case_code}><td>{p.case_code}</td><td>{p.test_name}</td><td><Badge value={p.verdict}/></td><td>{p.archive_id && <button onClick={()=>navigate("outgoing-results",p.archive_id)}>来源记录</button>}</td></tr>)}</Table>}
          {tab==="原始 17 列" && (a?<RawRows key={a.id} id={a.id}/>:<p>尚无已提交的原始记录。</p>)}
          {tab==="提交历史" && <ArchiveTable items={u.archives} open={id=>navigate("outgoing-results",id)}/>}
          {tab==="证据文件" && <EvidenceList items={u.evidence}/>}</section></div>;
    }}</Read><LedgerSection sn={sn}/></>;
}
function ArchiveRecord({id,navigate}:{id:string;navigate:Navigate}) {
  const query=useRead<RecordDetail>("/archives/"+encodeURIComponent(id));
  return <><PageTitle eyebrow="FACTORY RESULT" title="归档详情" trailing={<button onClick={()=>navigate("outgoing-results")}>返回结果查询</button>}/>
    <Read query={query}>{a=><><section><h2>{a.serial_number} · V{a.revision}</h2><p>{a.model} · {a.source_id} · {label(a.submission_mode)} · {formatDate(a.submitted_at)}</p><ReportLink id={id}/>
    </section><section><h2>原始记录</h2><RawRows id={id}/></section><section><h2>证据文件</h2><EvidenceList items={a.evidence}/></section></>}</Read></>;
}
export default function OutgoingTests({view,id,navigate}:{view:OutgoingView;id:string|null;navigate:Navigate}) {
  const {session} = useAuth();
  if (view === "outgoing-orders" && session) {
    return <WorkOrders key={session.user.id} user={session.user}/>;
  }
  const units=view==="outgoing-units";
  return <div className="outgoing-page">{view==="outgoing"?<OverviewPage navigate={navigate}/>:view==="outgoing-catalog"?<Catalog id={id} navigate={navigate}/>:id?
    (units?<UnitRecord key={id} sn={id} navigate={navigate}/>:<ArchiveRecord key={id} id={id} navigate={navigate}/>):<>
    <PageTitle eyebrow={units?"PRODUCTION UNITS":"RESULTS & REPORTS"} title={units?"整机台账":"测试结果与报告"}/><Records mode={units?"units":"archives"} navigate={navigate}/></>}</div>;
}
