// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import OutgoingTests from "./OutgoingTests";

vi.mock("../auth", () => ({ useAuth: () => ({ session: {user: {id:"viewer",role:"FACTORY_VIEWER"}} }) }));
const sn = "RP1SN01";
const report = "5d0f2a7e-3c1b-4e8a-9f60-7b2d4c1e8a35";
const progress = {items:[
  {cycle_id:sn+"#1", sn, n:1, model:"28轴", passed:10, not_applicable:1, pending:2, conflicts:0, warnings:1, event_count:15,
   last_station:"PC-02", last_event_at:"2026-12-10T08:00:00Z", revision:1, overall:"部分功能待测试", report_id:report,
   report_state:"RENDERED", submission_state:"SUBMITTED", notification:{state:"SENT"}},
  {cycle_id:"RP1SN02#1", sn:"RP1SN02", n:1, model:null, passed:3, not_applicable:0, pending:9, conflicts:1, warnings:0, event_count:4,
   last_station:"PC-01", last_event_at:"2026-12-10T08:05:00Z", revision:null, report_id:null, report_state:null,
   submission_state:"NOT_SUBMITTED", notification:null},
]};
const ledger = {cycle:{n:1,state:"SUBMITTED"}, model:"28轴", event_count:15,
  rows:[{row_key:"SYS-007",name:"远程急停",display:"需复测",original:"不通过",status:"有效",warning:""},
        {row_key:"SYS-011",name:"UFO特技",display:"通过（不适用）",original:"未测试",status:"未测试",warning:""}],
  submissions:[{id:"s1",revision:1,overall:"部分功能待测试",executor_name:"执行者",station_id:"PC-02",
    submitted_at:"2026-12-10T08:10:00Z",report_id:report,report_state:"RENDERED"}]};
let cache: QueryClient;
beforeEach(() => {
  cache = new QueryClient({defaultOptions:{queries:{retry:false}}});
  vi.stubGlobal("fetch",vi.fn((input:RequestInfo|URL) => {
    const path = new URL(String(input), "https://localhost").pathname;
    const data = path.endsWith("/overview") ? {throughput:1,online_stations:1,fpy:{completed:0},station_submissions:[]}
      : path.endsWith("/evidence") ? {projects:[{row_key:"SYS-010",name:"行走与跑步",display:"未测试"}],
            rows:[{row_key:"SYS-010/walking",operator:"检测员甲",station:"A",actual_result:"已测距离 800 米"}],missing:["截图待补传"],files:[]}
      : path.endsWith("/ledger-progress") ? progress
      : path.endsWith("/ledger/"+sn) ? ledger
      : path.endsWith("/unit") ? {sn, model:"28轴", counts:{}, projects:[], archives:[], evidence:[]}
      : {items:[]};
    return Promise.resolve(new Response(JSON.stringify({data}), {headers:{"Content-Type":"application/json"}}));
  }));
});
afterEach(() => {cleanup();cache.clear();vi.unstubAllGlobals();});

it("shows live progress of every unit with submission, report and Feishu state", async () => {
  render(<QueryClientProvider client={cache}><OutgoingTests view="outgoing" id={null} navigate={vi.fn()}/></QueryClientProvider>);
  const submitted = (await screen.findByText(sn)).closest("tr")!;
  expect(submitted.textContent).toContain("11 / 13 项完成");
  expect(submitted.textContent).toContain("待测试 2 项");
  expect(submitted.textContent).toContain("r1 · 部分功能待测试 · 已最终提交");
  expect(submitted.textContent).toContain("飞书已发送");
  expect(within(submitted).getByRole("link",{name:"报告 PDF ↗"}).getAttribute("href"))
    .toBe(`/api/v1/factory/outgoing/ledger/${sn}/reports/${report}.pdf`);
  const open = screen.getByText("RP1SN02").closest("tr")!;
  expect(open.textContent).toContain("1 项结论冲突须裁决");
  expect(open.textContent).toContain("未最终提交");
  expect(screen.getByText(/不计入正式统计/)).toBeTruthy();
  // The live progress never shows a failing verdict; it says how many rows still need testing.
  const section = screen.getByRole("heading",{name:"整机测试实时进度"}).closest("section")!;
  expect(section.textContent).not.toContain("不通过");
});

it("shows report wording next to the original verdict on the unit page", async () => {
  render(<QueryClientProvider client={cache}><OutgoingTests view="outgoing-units" id={sn} navigate={vi.fn()}/></QueryClientProvider>);
  const row = (await screen.findByText("远程急停")).closest("tr")!;
  expect(within(row).getByText("需复测")).toBeTruthy();
  expect(within(row).getByText("不通过")).toBeTruthy();
  expect(screen.getByText("通过（不适用）")).toBeTruthy();
  expect(screen.getByRole("link",{name:"报告 PDF ↗"})).toBeTruthy();
});

it("opens real observations for an unsubmitted round without a unit or archive",async()=>{
  const navigate=vi.fn();
  render(<QueryClientProvider client={cache}><OutgoingTests view="outgoing" id={null} navigate={navigate}/></QueryClientProvider>);
  const open=(await screen.findByText("RP1SN02")).closest("tr")!;
  fireEvent.click(within(open).getByRole("button",{name:"实测详情"}));
  await screen.findByText("截图待补传");
  fireEvent.click(screen.getByText(/行走与跑步/));
  expect(screen.getByText("已测距离 800 米")).toBeTruthy();
  expect(navigate).not.toHaveBeenCalled();
});
