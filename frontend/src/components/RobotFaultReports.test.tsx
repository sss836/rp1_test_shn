// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import * as client from "../client";
import type { AssetSummary } from "../types";
import { RobotFaultReports } from "./RobotFaultReports";

function mount() {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(<QueryClientProvider client={cache}><RobotFaultReports
    asset={{ id: "robot-a", serial_number: "RD-1" } as AssetSummary} executions={[]} openExecution={() => {}} /></QueryClientProvider>);
}
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("reports a fall without a finished test and retries with the same frozen request", async () => {
  const attempts: RequestInit[] = [];
  const api = vi.spyOn(client, "apiRequest").mockImplementation(async (_url, opts) => {
    if (opts?.method !== "POST") return { items: [], next_cursor: null, can_report: true };
    attempts.push(opts);
    if (attempts.length === 1) throw new Error("未收到回执");
    return { id: "example-receipt" };
  });
  mount();
  fireEvent.click(await screen.findByText("上报机器人故障"));
  fireEvent.change(screen.getByLabelText("故障类型"), {target:{value:"FALL"}});
  fireEvent.change(screen.getByLabelText("工位"), {target:{value:"A8-QA"}});
  fireEvent.change(screen.getByLabelText("当时动作"), {target:{value:"转向"}});
  fireEvent.change(screen.getByLabelText("现场经过"), {target:{value:"向左摔倒，原因待查"}});
  fireEvent.click(screen.getByText("提交故障记录"));
  fireEvent.click(await screen.findByText("重试本次提交"));
  await screen.findByText("example-receipt");
  expect(attempts).toHaveLength(2);
  expect(attempts[1].headers).toEqual(attempts[0].headers);
  expect(attempts[1].body).toBe(attempts[0].body);
  expect(JSON.parse(String(attempts[0].body))).toMatchObject({kind:"FALL", execution_id:null, station:"A8-QA"});
  await waitFor(() => expect(api.mock.calls.every(([url]) => url === "/api/v1/assets/robot-a/fault-reports")).toBe(true));
});

it("shows readable observations without offering a write action to readers", async () => {
  vi.spyOn(client,"apiRequest").mockResolvedValue({can_report:false, next_cursor:null,items:[{id:"fault-ref",kind:"FALL",
    description:"转向时摔倒",reported_at:"2026-01-01T02:00:00Z",occurred_at:"2026-01-01T01:00:00Z",action:"行走",test_stopped:"YES"}]});
  mount();
  expect(await screen.findByText("转向时摔倒")).toBeTruthy();
  expect(screen.queryByText("上报机器人故障")).toBeNull();
});
