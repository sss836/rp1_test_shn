// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError } from "../client";
import { researchRobotsApi, type ResearchRobot } from "../researchRobotsApi";
import { WholeMachineResearch } from "./WholeMachineResearch";

vi.mock("../auth", () => ({ useAuth: () => ({ session: { user: { id: "research-reader", role: "VIEWER" } } }) }));
vi.mock("./HomePage", () => ({ HomePage: () => <div>原整机统计</div> }));
const clients: QueryClient[] = [];
const asOf = "2026-11-10T04:00:00Z";
const execution = "11111111-1111-4111-8111-111111111111";
const asset = "22222222-2222-4222-8222-222222222222";
const first: ResearchRobot = {
  source_id: "RND-A", robot_id: "RP1-007", station_name: "RD-01", serial_number: "000aZ", model: "24轴",
  online: true, last_seen_at: "2026-11-10T03:59:59Z", asset_id: asset,
  run: { name: "录制 A", case_code: "SYS-REL-002", started_at: "2026-11-10T03:58:00Z" },
  cases: [{ case_code: "SYS-REL-001", test_name: "站立老化", execution_id: execution }]
};
const second: ResearchRobot = {
  ...first, source_id: "RND-B", station_name: "RD-02", serial_number: null, model: null,
  online: false, last_seen_at: null, asset_id: null, cases: [],
  run: { name: "旧录制不得显示", started_at: null }
};

function mount() {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  clients.push(cache);
  const navigate = vi.fn();
  render(<QueryClientProvider client={cache}><WholeMachineResearch navigate={navigate} /></QueryClientProvider>);
  return navigate;
}
beforeEach(() => {
  vi.spyOn(researchRobotsApi, "list").mockResolvedValue({ items: [first, second], as_of_at: asOf, offline_after_seconds: 45 });
});
afterEach(() => {
  cleanup(); clients.splice(0).forEach(client => client.clear()); vi.restoreAllMocks(); vi.useRealTimers();
});

it("counts the returned robots and combines station, identity search and connection filters", async () => {
  mount();
  const a = await screen.findByRole("article", { name: "机器人 RP1-007 · RND-A" });
  expect(within(a).getByText("在线")).toBeTruthy();
  expect(within(a).getByText("站立老化")).toBeTruthy();
  const filters = within(screen.getByRole("group", { name: "研发机器人连接筛选" }));
  expect(filters.getByRole("button", { name: "全部 2" })).toBeTruthy();
  expect(filters.getByRole("button", { name: "在线 1" })).toBeTruthy();
  expect(filters.getByRole("button", { name: "离线 1" })).toBeTruthy();
  fireEvent.change(screen.getByRole("combobox", { name: "研发工位" }), { target: { value: JSON.stringify("RD-02") } });
  expect(screen.getAllByRole("article").map(item => item.getAttribute("aria-label"))).toEqual(["机器人 RP1-007 · RND-B"]);
  fireEvent.change(screen.getByRole("searchbox", { name: "搜索研发机器人" }), { target: { value: "000az" } });
  expect(screen.queryByRole("article")).toBeNull();
  fireEvent.change(screen.getByRole("combobox", { name: "研发工位" }), { target: { value: "" } });
  expect(screen.getAllByRole("article").map(item => item.getAttribute("aria-label"))).toEqual(["机器人 RP1-007 · RND-A"]);
});

it("switches focus by source and opens the exact approved execution and linked asset", async () => {
  const navigate = mount();
  const a = await screen.findByRole("article", { name: "机器人 RP1-007 · RND-A" });
  fireEvent.click(within(a).getByRole("button", { name: "查看测试记录" }));
  expect(screen.getByRole("heading", { name: "当前机器人 · RP1-007" })).toBeTruthy();
  expect(screen.getByRole("img", { name: "RP1 整机示意图" }).getAttribute("src")).toBe("/assets/humanoid-robot.webp");
  expect(screen.getByText("录制 A")).toBeTruthy();
  expect(screen.queryByText(/开始于/)).toBeNull();
  expect(screen.getByText("000aZ")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "查看测试记录" }));
  expect(navigate).toHaveBeenCalledWith("execution", execution);
  fireEvent.click(screen.getByRole("button", { name: "查看样品档案" }));
  expect(navigate).toHaveBeenCalledWith("asset", asset);
  const strip = within(screen.getByRole("group", { name: "选择聚焦机器人" }));
  fireEvent.click(strip.getByRole("button", { name: "RP1-007 · RD-02 · RND-B" }));
  expect(screen.getByText("机器人离线")).toBeTruthy();
  expect(screen.getByText("暂无可查看的已审核用例。")).toBeTruthy();
  expect(screen.getByText("请在上位机关联平台样品，已审核用例将按样品显示。")).toBeTruthy();
  expect(screen.queryByText("旧录制不得显示")).toBeNull();
  expect(screen.queryByRole("button", { name: "查看样品档案" })).toBeNull();
  expect(screen.queryByText(/温度|观测时长|电池电量/)).toBeNull();
});

it("keeps the full source UUID available beside the compact visible suffix", async () => {
  const source = "33333333-3333-4333-8333-123456789abc";
  vi.mocked(researchRobotsApi.list).mockResolvedValue({
    items: [{ ...first, source_id: source }], as_of_at: asOf, offline_after_seconds: 45
  });
  mount();
  const card = await screen.findByRole("article", { name: "机器人 RP1-007 · " + source });
  fireEvent.click(within(card).getByRole("button", { name: "查看测试记录" }));
  const short = screen.getByText("…56789abc");
  expect(short.getAttribute("aria-hidden")).toBe("true");
  expect(short.parentElement?.getAttribute("title")).toBe(source);
  expect(screen.getByText(source).classList.contains("visually-hidden")).toBe(true);
});

it("keeps approved history and withdraws online and recording claims on a failed refresh", async () => {
  mount();
  const a = await screen.findByRole("article", { name: "机器人 RP1-007 · RND-A" });
  fireEvent.click(within(a).getByRole("button", { name: "查看测试记录" }));
  vi.mocked(researchRobotsApi.list).mockRejectedValueOnce(new Error("来源不可用"));
  fireEvent.click(screen.getByRole("button", { name: "刷新研发机器人" }));
  await screen.findByRole("alert");
  expect(screen.queryByText("录制 A")).toBeNull();
  expect(screen.queryByText("在线", { exact: true })).toBeNull();
  expect(screen.getByText("站立老化")).toBeTruthy();
  expect(screen.getByText("连接状态待确认，暂无法读取录制")).toBeTruthy();
});

it("withdraws the cached robots and records when permission is revoked", async () => {
  mount();
  await screen.findByRole("article", { name: "机器人 RP1-007 · RND-A" });
  vi.mocked(researchRobotsApi.list).mockRejectedValueOnce(new ApiError("当前账号不可查看研发机器人", 403, "forbidden"));
  fireEvent.click(screen.getByRole("button", { name: "刷新研发机器人" }));
  await screen.findByText("当前账号不可查看研发机器人");
  expect(screen.queryByRole("article")).toBeNull();
  expect(screen.queryByText("站立老化")).toBeNull();
});

it("expires a heartbeat and clears the recording at its TTL before the next poll", async () => {
  vi.useFakeTimers(); vi.setSystemTime(new Date(asOf));
  vi.mocked(researchRobotsApi.list).mockResolvedValue({
    items: [{ ...first, last_seen_at: "2026-11-10T03:59:16Z" }], as_of_at: asOf, offline_after_seconds: 45
  });
  mount();
  await act(async () => { await vi.advanceTimersByTimeAsync(20); });
  const a = screen.getByRole("article", { name: "机器人 RP1-007 · RND-A" });
  fireEvent.click(within(a).getByRole("button", { name: "查看测试记录" }));
  expect(screen.getByText("录制 A")).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  expect(screen.getByText("机器人离线")).toBeTruthy();
  expect(screen.queryByText("录制 A")).toBeNull();
  expect(researchRobotsApi.list).toHaveBeenCalledTimes(1);
});

it("marks truncated counts as a page and retains the original statistics view", async () => {
  vi.mocked(researchRobotsApi.list).mockResolvedValue({ items: [first], as_of_at: asOf, offline_after_seconds: 45, truncated: true });
  mount();
  expect((await screen.findByRole("status")).textContent).toContain("计数与筛选均以本页为范围");
  fireEvent.click(screen.getByRole("button", { name: "研发统计" }));
  expect(screen.getByText("原整机统计")).toBeTruthy();
  expect(screen.queryByRole("article")).toBeNull();
});
