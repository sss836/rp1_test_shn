// @vitest-environment jsdom
// Feishu card buttons and approval detail links built by the manufacturing service with
// MFG_LINK_TARGET=platform (rp1-system-test-factory messages.page_url) must open these pages.
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Role } from "./security";
import App from "./App";

const auth = vi.hoisted(() => ({ user: { id: "qa-a", username: "qa", display_name: "测试质检", role: "FACTORY_REVIEWER" as Role, must_change_password: false } }));
vi.mock("./auth", () => ({ useAuth: () => ({ status: "authenticated", session: { user: auth.user }, logout: vi.fn() }) }));

const archive = "0b6c3d0e-8f6e-4f5a-9b3e-2f1c6a7d8e90";
const overview = { throughput: 1, pending_review: 1, pending_release: 0, online_stations: 1, includes_simulated: false };
let cache: QueryClient;
let requested: string[];

function json(data: unknown) {
  return Promise.resolve(new Response(JSON.stringify({ data }), { status: 200, headers: { "Content-Type": "application/json" } }));
}
beforeEach(() => {
  requested = [];
  window.localStorage.setItem("rp1-theme", "day");
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    requested.push(url);
    if (url === "/api/v1/factory/outgoing/overview") return json(overview);
    if (url === "/api/v1/factory/outgoing/stations") return json({ items: [{ source_id: "PC-01", online: false, last_seen_at: null }] });
    // Detail payloads have their own suites; the route test only needs the request target.
    return new Promise<Response>(() => undefined);
  }));
});
afterEach(() => { cleanup(); cache?.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals(); window.history.replaceState({}, "", "/"); });

function open(link: string) {
  window.history.replaceState({}, "", link);
  cache = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  render(<QueryClientProvider client={cache}><App /></QueryClientProvider>);
  fireEvent.click(screen.getByRole("button", { name: "工厂端" }));
}
function activeNav() {
  const nav = within(screen.getByRole("navigation", { name: "工厂端导航" }));
  return nav.getAllByRole("button").filter(button => button.getAttribute("aria-current") === "page").map(button => button.textContent);
}

it.each([
  ["待审核、不通过项、驳回卡片与审核审批", `/archives/${archive}`, "归档详情", "测试结果与报告", `/api/v1/factory/outgoing/archives/${archive}`],
  ["已放行卡片与放行审批", "/units/SN%2001%2FA", "SN 01/A", "整机台账", "/api/v1/factory/outgoing/unit?sn=SN+01%2FA"]
])("opens the %s link on its detail page", async (_name, link, heading, nav, api) => {
  open(link);
  await screen.findByRole("heading", { name: heading });
  expect(activeNav()).toEqual([nav]);
  await waitFor(() => expect(requested).toContain(api));
});

it("opens workstation and integration alert links on the factory overview with the workstation table", async () => {
  open("/?view=outgoing&kind=whole&domain=FACTORY");
  await screen.findByRole("heading", { name: "整机出厂总览" });
  expect(activeNav()).toEqual(["出厂总览"]);
  await screen.findByRole("heading", { name: "上位机在线共享" });
  expect(await screen.findByText("PC-01")).toBeTruthy();
});

it("falls back to the factory overview for the old /stations path", async () => {
  open("/stations");
  // The platform has no such route: the factory workspace falls back to its overview.
  await screen.findByRole("heading", { name: "整机出厂总览" });
});
