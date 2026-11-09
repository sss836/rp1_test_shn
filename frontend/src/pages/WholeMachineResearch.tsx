import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowLeft, ArrowRight, ExternalLink, FileText, RefreshCw, Search } from "lucide-react";
import { useAuth } from "../auth";
import { ApiError } from "../client";
import { EmptyState, ErrorState, LoadingState, PageTitle, Panel } from "../components/Workbench";
import { researchRobotsApi, type ResearchRobot, type ResearchRobotList } from "../researchRobotsApi";
import type { TargetPartCode } from "../types";
import { HomePage } from "./HomePage";
import "./wholeMachineResearch.css";

type Connection = "online" | "offline" | "unknown" | "unconnected";
type RobotEntry = { robot: ResearchRobot; connection: Connection };
type Clock = { wall: number; monotonic: number };
type Snapshot = { list: ResearchRobotList; started: Clock; received: Clock };
type ResearchView = "overview" | "focus" | "statistics";
type Navigate = (view: "assets" | "test-case" | "asset" | "execution", id?: string, part?: TargetPartCode) => void;

const views: Array<[ResearchView, string]> = [
  ["overview", "机器人总览"], ["focus", "单机聚焦"], ["statistics", "研发统计"]
];
const connectionLabels: Record<Connection, string> = {
  online: "在线", offline: "离线", unknown: "待确认", unconnected: "未接入"
};
const cardImage = "/assets/rp1-waving-robot.webp";
const focusImage = "/assets/humanoid-robot.webp";
const publicId = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

function readClock(): Clock {
  return { wall: Date.now(), monotonic: performance.now() };
}

function ageSinceRequest(snapshot: Snapshot, clock: Clock) {
  // The server snapshot was taken during the request. Count the full round
  // trip to avoid keeping a delayed heartbeat online beyond its server TTL.
  return Math.max(0, clock.wall - snapshot.started.wall, clock.monotonic - snapshot.started.monotonic,
    snapshot.received.wall - snapshot.started.wall, snapshot.received.monotonic - snapshot.started.monotonic);
}

function heartbeatAge(robot: ResearchRobot, snapshot: Snapshot) {
  return Date.parse(snapshot.list.as_of_at) - Date.parse(robot.last_seen_at ?? "");
}

function freshSnapshot(snapshot: Snapshot, elapsed: number) {
  const ttl = snapshot.list.offline_after_seconds * 1000;
  return Number.isFinite(ttl) && ttl > elapsed && Number.isFinite(Date.parse(snapshot.list.as_of_at));
}

function connectionOf(robot: ResearchRobot, snapshot: Snapshot, elapsed: number, failed: boolean): Connection {
  if (robot.last_seen_at === null) return "unconnected";
  if (failed || !freshSnapshot(snapshot, elapsed)) return "unknown";
  if (robot.online !== true) return "offline";
  const age = heartbeatAge(robot, snapshot);
  if (!Number.isFinite(age) || age < 0) return "unknown";
  return age + elapsed < snapshot.list.offline_after_seconds * 1000 ? "online" : "offline";
}

function useConnectionClock(snapshot: Snapshot | undefined, failed: boolean) {
  const [clock, setClock] = useState(readClock);
  useEffect(() => {
    if (!snapshot || failed) return;
    let timer: number | undefined;
    function update() {
      window.clearTimeout(timer);
      const current = readClock();
      setClock(current);
      if (!snapshot) return;
      const elapsed = ageSinceRequest(snapshot, current);
      if (!freshSnapshot(snapshot, elapsed)) return;
      const ttl = snapshot.list.offline_after_seconds * 1000;
      let next = ttl - elapsed;
      for (const robot of snapshot.list.items) {
        const age = heartbeatAge(robot, snapshot);
        const left = ttl - age - elapsed;
        if (robot.online === true && age >= 0 && left > 0) next = Math.min(next, left);
      }
      timer = window.setTimeout(update, Math.min(Math.ceil(next), 2_147_483_647));
    }
    update();
    window.addEventListener("focus", update);
    document.addEventListener("visibilitychange", update);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("focus", update);
      document.removeEventListener("visibilitychange", update);
    };
  }, [snapshot, failed]);
  return clock;
}

function robotKey(robot: ResearchRobot) {
  if (robot.asset_id) return "asset:" + robot.asset_id;
  return JSON.stringify([robot.source_id, robot.robot_id]);
}

function robotName(robot: ResearchRobot) {
  return robot.asset_name || robot.robot_id || robot.asset_code || "整机样品";
}

function ConnectionBadge({ connection }: { connection: Connection }) {
  return <span className={"research-connection " + connection}><i aria-hidden="true" />{connectionLabels[connection]}</span>;
}

function RobotCard({ entry, selected, open }: { entry: RobotEntry; selected: boolean; open: () => void }) {
  const { robot, connection } = entry;
  const sampleOnly = connection === "unconnected";
  const label = sampleOnly ? "样品 " + robot.asset_code : "机器人 " + [robot.robot_id, robot.source_id].filter(Boolean).join(" · ");
  return <article className="research-robot-card" data-selected={selected} aria-label={label}>
    <div className="research-card-top"><span>{sampleOnly ? "样品档案" : "研发"}</span><ConnectionBadge connection={connection} /></div>
    <div className="research-card-model">
      <img src={cardImage} width="42" height="75" alt="" loading="lazy" />
      <h2>{robotName(robot)}</h2>
      {robot.asset_code && <p>样品编号 <code>{robot.asset_code}</code></p>}
      {(robot.asset_name || robot.asset_code) && robot.robot_id && <p>机器人 ID <code>{robot.robot_id}</code></p>}
      <p>{sampleOnly ? robot.model || "机型待确认" : [robot.station_name || "工位未登记", robot.model].filter(Boolean).join(" · ")}</p>
    </div>
    <div className="research-card-cases">
      <h3>已审核用例{robot.cases.length > 3 && <small>另有 {robot.cases.length - 3} 项</small>}</h3>
      {robot.cases.length ? <ul>{robot.cases.slice(0, 3).map(item => <li key={item.execution_id}><FileText aria-hidden="true" /><code title={item.case_code}>{item.case_code}</code><span title={item.test_name}>{item.test_name}</span></li>)}</ul> : <p>暂无已审核用例</p>}
    </div>
    <button type="button" className="research-card-open" onClick={open}>
      {sampleOnly ? "聚焦样品" : "查看测试记录"}<ArrowRight aria-hidden="true" />
    </button>
  </article>;
}

function RobotFocus({ entries, entry, select, navigate, back }: {
  entries: RobotEntry[];
  entry: RobotEntry;
  select: (key: string) => void;
  navigate: Navigate;
  back: () => void;
}) {
  const { robot, connection } = entry;
  const key = robotKey(robot);
  const recording = connection === "online" ? robot.run : null;
  const assetId = robot.asset_id && publicId.test(robot.asset_id) ? robot.asset_id : null;
  const uuidSource = robot.source_id && publicId.test(robot.source_id) ? robot.source_id : null;
  const heading = connection === "unconnected" ? "当前样品" : "当前机器人";
  const recordingState = {
    online: "暂无本地录制",
    offline: "机器人离线",
    unknown: "连接状态待确认，暂无法读取录制",
    unconnected: "在上位机关联平台样品并上报后显示录制状态"
  }[connection];
  return <>
    <div className="research-robot-strip" role="group" aria-label="选择聚焦机器人">
      {entries.map(item => <button type="button" key={robotKey(item.robot)} aria-pressed={robotKey(item.robot) === key}
        aria-label={[robotName(item.robot), item.robot.asset_code || item.robot.station_name || "工位未登记", item.robot.source_id].filter(Boolean).join(" · ")}
        onClick={() => select(robotKey(item.robot))}>
        <img src={cardImage} width="37" height="65" alt="" loading="lazy" />
        <span>
          <strong>{robotName(item.robot)}</strong>
          <small>{item.robot.asset_code || item.robot.station_name || "工位未登记"}</small>
          <ConnectionBadge connection={item.connection} />
        </span>
      </button>)}
    </div>
    <div className="research-focus-grid">
      <Panel title={heading + " · " + robotName(robot)} eyebrow="WHOLE-MACHINE SCOPE" className="research-focus-panel"
        trailing={<button type="button" className="link-button" onClick={back}><ArrowLeft aria-hidden="true" />返回总览</button>}>
        <div className="research-focus-body">
          <div className="research-focus-visual"><span>整机 / SYS</span><img src={focusImage} width="918" height="1200" alt="RP1 整机示意图" /></div>
          <div className="research-focus-identity">
            <header><h3>整机身份</h3><ConnectionBadge connection={connection} /></header>
            <dl>
              <div><dt>样品编号</dt><dd>{robot.asset_code || "未关联"}</dd></div>
              <div><dt>机器人 ID</dt><dd>{robot.robot_id || "未接入"}</dd></div>
              <div><dt>上位机来源</dt><dd title={robot.source_id ?? undefined}>{uuidSource ? <>
                <span aria-hidden="true">…{uuidSource.slice(-8)}</span>
                <span className="visually-hidden">{uuidSource}</span>
              </> : robot.source_id || "未接入"}</dd></div>
              <div><dt>工位</dt><dd>{robot.station_name || "未登记"}</dd></div>
              <div><dt>机型</dt><dd>{robot.model || "未登记"}</dd></div>
              <div><dt>实机 SN</dt><dd>{robot.serial_number || (assetId ? "待绑定" : "未关联")}</dd></div>
            </dl>
            <section className="research-local-recording" aria-label="当前本地录制">
              <h4>当前本地录制</h4>
              {recording ? <>
                <strong>{recording.name}</strong>
                {recording.case_code && <code>{recording.case_code}</code>}
              </> : <p>{recordingState}</p>}
            </section>
            {assetId && <button type="button" className="link-button" onClick={() => navigate("asset", assetId)}>查看样品档案<ExternalLink aria-hidden="true" /></button>}
          </div>
        </div>
      </Panel>
      <Panel title="已审核用例" eyebrow="TEST CASE HISTORY" className="research-case-panel">
        {robot.cases.length ? <ul className="research-case-history">{robot.cases.map(item => <li key={item.execution_id}>
          <code>{item.case_code}</code><h3>{item.test_name}</h3>
          {publicId.test(item.execution_id) && <button type="button" className="link-button" onClick={() => navigate("execution", item.execution_id)}>查看测试记录<ExternalLink aria-hidden="true" /></button>}
        </li>)}</ul> : <p className="research-case-empty">暂无可查看的已审核用例。{!assetId && <span>请在上位机关联平台样品，已审核用例将按样品显示。</span>}</p>}
      </Panel>
    </div>
  </>;
}

export function WholeMachineResearch({ navigate }: { navigate: Navigate }) {
  const { session } = useAuth();
  const [view, setView] = useState<ResearchView>("overview");
  const [filter, setFilter] = useState<"all" | Connection>("all");
  const [search, setSearch] = useState("");
  const [station, setStation] = useState("");
  const [selection, setSelection] = useState<string | null>(null);
  const query = useQuery({
    queryKey: ["research-whole-machine-robots", session?.user.id, session?.user.role],
    queryFn: async ({ signal }): Promise<Snapshot> => {
      const started = readClock();
      const list = await researchRobotsApi.list(signal);
      return { list, started, received: readClock() };
    },
    enabled: view !== "statistics",
    retry: false,
    refetchInterval: 5000
  });
  const denied = query.error instanceof ApiError && [401, 403].includes(query.error.status);
  const snapshot = denied ? undefined : query.data;
  const clock = useConnectionClock(view !== "statistics" ? snapshot : undefined, query.isError);
  const elapsed = snapshot ? ageSinceRequest(snapshot, clock) : 0;
  const entries: RobotEntry[] = snapshot?.list.items.map(robot => ({
    robot, connection: connectionOf(robot, snapshot, elapsed, query.isError)
  })) ?? [];
  const counts: Record<Connection, number> = { online: 0, offline: 0, unknown: 0, unconnected: 0 };
  for (const entry of entries) counts[entry.connection]++;
  const registered = new Set(entries.map(({ robot }) => robot.asset_id).filter(Boolean)).size;
  const reported = entries.length - counts.unconnected;
  const stations = [...new Set(entries.filter(entry => entry.connection !== "unconnected")
    .map(({ robot }) => robot.station_name || null))];
  const term = search.trim().toLocaleLowerCase();
  const visible = entries.filter(({ robot, connection }) =>
    (filter === "all" || filter === connection)
    && (!station || (connection !== "unconnected" && station === JSON.stringify(robot.station_name || null)))
    && [robot.asset_code, robot.asset_name, robot.robot_id, robot.serial_number, robot.station_name, robot.source_id, robot.model]
      .some(value => (value ?? "").toLocaleLowerCase().includes(term))
  );
  const selected = entries.find(({ robot }) => robotKey(robot) === selection) ?? entries[0];
  const focus = (key: string) => { setSelection(key); setView("focus"); };
  const filters: Array<{ value: "all" | Connection; label: string; count: number }> = [
    { value: "all", label: "全部", count: entries.length },
    { value: "online", label: "在线", count: counts.online },
    { value: "offline", label: "离线", count: counts.offline },
    { value: "unconnected", label: "未接入", count: counts.unconnected }
  ];
  if (counts.unknown > 0 || filter === "unknown") filters.push({ value: "unknown", label: "待确认", count: counts.unknown });
  return <section className="research-robot-workspace">
    <div className="research-overview-heading">
      {view !== "statistics" && <PageTitle eyebrow="RELIABILITY TEST CONTROL" title="整机系统测试总控" />}
      <nav className="whole-home-tabs research-view-tabs" aria-label="整机研发视图">
        {views.map(([value, label]) => <button key={value} type="button" aria-pressed={view === value} onClick={() => setView(value)}>{label}</button>)}
      </nav>
      {view !== "statistics" && <button type="button" className="whole-refresh" disabled={query.isFetching} onClick={() => void query.refetch()}>
        <RefreshCw aria-hidden="true" />{query.isFetching ? "读取中" : "刷新研发机器人"}
      </button>}
    </div>
    {view === "statistics" ? <>
      <p className="whole-focus-scope">研发可靠性测试按已关联的测试范围汇总。工厂整机结果在“工厂测试”中单独查看。</p>
      <HomePage assetKind="WHOLE_MACHINE" navigate={navigate} />
    </> : <>
      {snapshot && <div className="research-overview-summary" aria-label="研发机器人连接统计">
        <span>样品档案 <strong>{registered}</strong> 份</span>
        <span>已上报 <strong>{reported}</strong> 台</span>
        <span className="online"><i aria-hidden="true" />在线 <strong>{counts.online}</strong> 台</span>
        <span><i aria-hidden="true" />离线 <strong>{counts.offline}</strong> 台</span>
        <span>未接入 <strong>{counts.unconnected}</strong> 份</span>
        {counts.unknown > 0 && <span className="unknown"><i aria-hidden="true" />待确认 <strong>{counts.unknown}</strong> 台</span>}
        <span className="research-summary-scope">研发样品档案 · 上位机上报 · 已审核执行记录</span>
      </div>}
      {snapshot?.list.truncated && <p className="whole-connection-notice" role="status">当前仅显示前 {entries.length} 项，计数与筛选均以本页为范围。</p>}
      {query.isError && snapshot && <p className="whole-connection-notice" role="alert">连接状态读取失败，在线状态和本地录制暂不可用。已收到的样品和用例记录仍可查看。</p>}
      {snapshot && !query.isError && reported > 0 && !freshSnapshot(snapshot, elapsed)
        && <p className="whole-connection-notice" role="status">连接状态已过期，等待下一次读取。</p>}
      {query.isPending ? <LoadingState label="正在读取研发样品和机器人" /> : !snapshot ? <ErrorState error={query.error} retry={() => void query.refetch()} /> : !entries.length
        ? <EmptyState title="暂无研发样品或机器人" description="已建档的研发整机样品和上位机上报的机器人会显示在这里。" />
        : view === "focus" && selected ? <RobotFocus entries={entries} entry={selected} select={setSelection} navigate={navigate} back={() => setView("overview")} />
        : <>
          <div className="research-filter-bar">
            <div role="group" aria-label="研发机器人连接筛选">
              {filters.map(({ value, label, count }) => <button key={value} type="button" aria-pressed={filter === value} onClick={() => setFilter(value)}>{label} <strong>{count}</strong></button>)}
            </div>
            <label className="research-search"><Search aria-hidden="true" /><input type="search" aria-label="搜索研发样品和机器人" placeholder="搜索样品 / 机器人 / 工位" maxLength={200} value={search} onChange={event => setSearch(event.target.value)} /></label>
            <select aria-label="研发工位" value={station} onChange={event => setStation(event.target.value)}>
              <option value="">全部工位</option>
              {stations.map(name => <option key={JSON.stringify(name)} value={JSON.stringify(name)}>{name ?? "未登记工位"}</option>)}
            </select>
          </div>
          {visible.length ? <div className="research-robot-grid">{visible.map(entry => <RobotCard key={robotKey(entry.robot)} entry={entry}
            selected={robotKey(entry.robot) === selection} open={() => focus(robotKey(entry.robot))} />)}</div> : <p className="research-case-empty">没有符合筛选条件的样品或机器人。</p>}
        </>}
    </>}
  </section>;
}
