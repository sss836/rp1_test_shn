// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import type { Role, User } from "../security";
import { WorkOrders } from "./WorkOrders";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); document.cookie = "rp1_csrf=; Max-Age=0"; });

function open(role: Role) {
  const user: User = { id: "qa", username: "qa", display_name: "测试", role, kind: "HUMAN", enabled: true, must_change_password: false };
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}>
    <WorkOrders user={user}/>
  </QueryClientProvider>);
}

it.each(["SYSTEM_ADMIN", "FACTORY_REVIEWER"] as const)("allows %s to create and replay a lost response", async role => {
  const posts: { body: string; headers: Headers }[] = [];
  const saved = { id: "wo-1", order_no: "QA-001", model: "28轴", planned_qty: 3, planned_date: null, note: "", status: "OPEN" };
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    expect(url).toBe("/api/v1/work-orders");
    const headers = new Headers(init.headers);
    expect(headers.get("X-RP1-System")).toBe("MFG");
    if (init.method !== "POST") return Response.json({data:{items:posts.length ? [saved] : []}});
    posts.push({body:String(init.body), headers});
    if (posts.length === 1) return Response.json({error:{code:"mfg_unavailable",message:"请重试"}}, {status:502});
    return Response.json({data:saved}, {status:201});
  }));
  document.cookie = "rp1_csrf=fixture";
  open(role);
  fireEvent.click(await screen.findByRole("button", {name:"新建工单"}));
  fireEvent.change(screen.getByLabelText("工单编号"), {target:{value:" QA-001 "}});
  fireEvent.change(screen.getByLabelText("机型"), {target:{value:"28轴"}});
  fireEvent.change(screen.getByLabelText("计划数量"), {target:{value:"3"}});
  fireEvent.click(screen.getByRole("button", {name:"保存工单"}));
  expect((await screen.findByRole("alert")).textContent).toBe("请重试");
  fireEvent.click(screen.getByRole("button", {name:"保存工单"}));
  expect((await screen.findByRole("status")).textContent).toContain("已创建工单 QA-001");
  expect(within(await screen.findByRole("table")).getAllByText("QA-001")).toHaveLength(1);
  expect(JSON.parse(posts[0].body)).toEqual({order_no:"QA-001",model:"28轴",planned_qty:3,planned_date:null,note:""});
  expect(posts[0].headers.get("X-CSRF-Token")).toBe("fixture");
  const key = posts[0].headers.get("Idempotency-Key");
  expect(key).toBeTruthy();
  expect(posts[1].headers.get("Idempotency-Key")).toBe(key);
});

it("shows the list without a create action to a manufacturing operator", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({data:{items:[]}})));
  open("FACTORY_VIEWER");
  await screen.findByText("暂无生产工单。");
  expect(screen.queryByRole("button", {name:"新建工单"})).toBeNull();
});
