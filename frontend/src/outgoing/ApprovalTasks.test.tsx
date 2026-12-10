// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import OutgoingTests from "./OutgoingTests";

vi.mock("../auth", () => ({ useAuth: () => ({ session: {user: {id:"qa",role:"FACTORY_REVIEWER"}} }) }));
const sn = "QA-001";
const result = {id:"first",serial_number:sn,model:"24轴",revision:1,status:"REJECTED",
  source_kind:"real",source_id:"PC-01",submission_mode:"partial",submitted_at:"2026-12-08T00:00:00Z"};
const unit = {sn, model:"24轴", counts:{"通过":2,"不通过":1,"不适用":1}, summary_state:"PENDING_REVIEW",
  release_state:"NOT_RELEASED", projects:[{case_code:"SYS-004",test_name:"电机参数",verdict:"不通过",status:"PENDING"}],
  archives:[{...result,id:"retest",status:"PENDING"},result],evidence:[]};
let paths: string[];
let cache: QueryClient;
beforeEach(() => {
  paths = [];
  cache = new QueryClient({defaultOptions:{queries:{retry:false}}});
  vi.stubGlobal("fetch",vi.fn((input:RequestInfo|URL) => {
    const url = new URL(String(input), "https://localhost");
    paths.push(url.pathname);
    const data = url.pathname.endsWith("/overview")
      ? {throughput:1,pending_review:9,pending_release:8,online_stations:0,fpy:{completed:0},station_submissions:[{submissions:2}]}
      : url.pathname.endsWith("/unit") ? unit
      : url.pathname.endsWith("/units") ? {items:[unit]} : {items:[]};
    return Promise.resolve(new Response(JSON.stringify({data}), {headers:{"Content-Type":"application/json"}}));
  }));
});
afterEach(() => {cleanup();cache.clear();vi.unstubAllGlobals();});

it("shows submission totals to a factory reviewer without loading the approval queue",async () => {
  render(<QueryClientProvider client={cache}><OutgoingTests view="outgoing" id={null} navigate={vi.fn()}/></QueryClientProvider>);
  expect((await screen.findByText("测试提交记录")).parentElement?.textContent).toContain("2");
  expect((await screen.findAllByText("2 / 3 项通过")).length).toBeGreaterThan(0);
  expect(screen.queryByText(/审核|放行/)).toBeNull();
  expect(paths.some(p=>p.includes("approval"))).toBe(false);
});

it("shows measured verdicts and both submissions for one SN irrespective of review status",async () => {
  render(<QueryClientProvider client={cache}><OutgoingTests view="outgoing-units" id={sn} navigate={vi.fn()}/></QueryClientProvider>);
  const project=(await screen.findByText("SYS-004")).closest("tr")!;
  expect(within(project).getByText("不通过")).toBeTruthy();
  fireEvent.click(screen.getByRole("button",{name:"提交历史"}));
  expect(screen.getAllByRole("button",{name:"查看归档"})).toHaveLength(2);
  expect(screen.queryByText(/待审核|已驳回|未放行/)).toBeNull();
});
