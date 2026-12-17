// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import OutgoingTests from "./OutgoingTests";

vi.mock("../auth", () => ({ useAuth: () => ({ session: {user: {id:"viewer",role:"FACTORY_VIEWER"}} }) }));
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

it("separates the original attachment, current report and prior images",async()=>{
  const date="2026-12-17T01:00:00Z";
  const item={id:"v2",source_id:"A-1",submitted_at:date,submitter_name:"质检员",robot_id:"R1",
    state:"就绪",uuid:"abc123",profile:"image",applicability:"适用",measurements:[
      {code:"SYS-015",measurement_id:"abc",saved:date,status:"未完成",restored:false,
       up:{received:9,sent:10,mbps:87.5,avg_ms:10,max_ms:50}}]};
  const detail={sn:"SN01",projects:[],archives:[item],evidence:[{archive_id:"v2",state:"READY",id:"evidence2"}],
    inspections:[item,{...item,id:"v1",uuid:"archived",state:"历史原件",measurements:[]}]};
  vi.stubGlobal("fetch", vi.fn(async (url:string)=>{
    const path=new URL(url,location.href).pathname;
    const data=path.endsWith("/unit")?detail:path.endsWith("/manifest")?
      {files:[{path:"original.pdf",kind:"report_pdf"}]}:{items:[]};
    return new Response(JSON.stringify({data}),{headers:{"Content-Type":"application/json"}});
  }));
  render(<QueryClientProvider client={new QueryClient()}><OutgoingTests view="outgoing-units" id="SN01" navigate={vi.fn()}/></QueryClientProvider>);
  expect((await screen.findByText(/下载本次上位机原始 PDF/)).getAttribute("href")).toContain("evidence2/file?name=original.pdf");
  expect(screen.getByText(/此 SN 最新汇总/).getAttribute("href")).toContain("v2/latest-report.pdf");
  fireEvent.click(screen.getByText("镜像与无线"));
  expect(screen.getByText("恢复未确认")).toBeTruthy();
  expect(screen.getByText(/87.5 Mbit/).textContent).toContain("丢包 10%");
  fireEvent.change(screen.getByLabelText(/查看来源/),{target:{value:"v1"}});
  expect(screen.queryByText("恢复未确认")).toBeNull();
  expect(screen.getByText(/历史归档没有结构化/)).toBeTruthy();
});
