// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { PasswordChangeScreen } from "./AuthScreens";
import { AccountPage, AdminWorkspace } from "./SecurityPages";
import type { User } from "../security";
import { adminApi } from "../securityApi";
const auth = vi.hoisted(() => ({ changePassword: vi.fn(), role: "SYSTEM_ADMIN" }));
vi.mock("../auth", () => ({ useAuth: () => ({ session: { user: { id: "operator", username: "operator", display_name: "Operator", role: auth.role }, campaign_access: [] }, changePassword: auth.changePassword, logout: vi.fn() }) }));
const clients: QueryClient[] = [];
// jsdom does not implement the native dialog top layer.
beforeEach(() => {
 Object.defineProperties(HTMLDialogElement.prototype, {
   showModal: { configurable: true, value() { this.setAttribute("open", ""); } },
   close: { configurable: true, value() { this.removeAttribute("open"); } }
 });
});
beforeEach(() => { auth.role = "SYSTEM_ADMIN"; auth.changePassword.mockReset().mockResolvedValue(undefined); });
afterEach(() => { cleanup(); clients.splice(0).forEach(client => client.clear()); vi.restoreAllMocks(); });
function values(next: string, confirm = next, current = "previous-password") {
 fireEvent.change(screen.getByLabelText("当前密码"), { target: { value: current } });
 fireEvent.change(screen.getByLabelText(/^新密码/), { target: { value: next } });
 fireEvent.change(screen.getByLabelText("确认新密码"), { target: { value: confirm } });
 fireEvent.submit(screen.getByLabelText("当前密码").closest("form")!);
}
it.each([PasswordChangeScreen, AccountPage])("accepts a six-character password on the forced and normal change screens", async Component => {
 render(<Component />);
 expect((screen.getByLabelText(/^新密码/) as HTMLInputElement).minLength).toBe(6);
 values("123456");
 await waitFor(() => expect(auth.changePassword).toHaveBeenCalledWith("previous-password", "123456"));
});
it.each([PasswordChangeScreen, AccountPage])("rejects five characters and preserves matching-password checks", async Component => {
 render(<Component />);
 values("12345");
 expect(auth.changePassword).not.toHaveBeenCalled();
 expect(screen.getByRole("alert").textContent).toMatch(/6 个字符/);
 values("123456", "654321");
 expect(auth.changePassword).not.toHaveBeenCalled();
 expect(screen.getByRole("alert").textContent).toMatch(/不一致/);
 values("123456", "123456", "123456");
 expect(auth.changePassword).not.toHaveBeenCalled();
 expect(screen.getByRole("alert").textContent).toMatch(/不能与当前密码相同/);
});
it("sends a six-character initial password through the normal admin creation API with unchanged role and first-login setting", async () => {
 vi.spyOn(adminApi, "requests").mockResolvedValue([]);
 vi.spyOn(adminApi, "users").mockResolvedValue([]);
 const create = vi.spyOn(adminApi, "createUser").mockResolvedValue({ id: "new", username: "operator-new", display_name: "New Operator", role: "TEST_EXECUTOR", kind: "HUMAN", enabled: true, must_change_password: true });
 const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); clients.push(client);
 render(<QueryClientProvider client={client}><AdminWorkspace /></QueryClientProvider>);
 fireEvent.click(screen.getByRole("button", { name: "用户管理" }));
 fireEvent.click(screen.getByRole("button", { name: "新建账号" }));
 fireEvent.change(await screen.findByLabelText("用户名"), { target: { value: "operator-new" } });
 fireEvent.change(screen.getByLabelText("显示名称"), { target: { value: "New Operator" } });
 fireEvent.change(screen.getByLabelText("角色"), { target: { value: "TEST_EXECUTOR" } });
 const field = screen.getByLabelText("初始密码") as HTMLInputElement;
 expect(field.minLength).toBe(6);
 fireEvent.change(field, { target: { value: "123456" } });
 fireEvent.submit(field.closest("form")!);
 await waitFor(() => expect(create).toHaveBeenCalledWith({ username: "operator-new", display_name: "New Operator", role: "TEST_EXECUTOR", password: "123456", must_change_password: true }));
});

function renderDirectory() {
 const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
 clients.push(client);
 const human: User = { id: "operator", username: "operator", display_name: "当前管理员", role: "SYSTEM_ADMIN", kind: "HUMAN", enabled: true, must_change_password: false };
 const reviewer: User = { ...human, id: "factory", username: "inspector", display_name: "工厂复核员", role: "FACTORY_REVIEWER" };
 const service: User = { ...human, id: "worker", username: "worker", display_name: "后台计算服务", kind: "SERVICE", role: "TEST_EXECUTOR" };
 vi.spyOn(adminApi, "users").mockResolvedValue([human, reviewer, service]);
 render(<QueryClientProvider client={client}><AdminWorkspace factory /></QueryClientProvider>);
 return reviewer;
}
it("shows only factory staff and the two production jobs on the factory side", async () => {
 renderDirectory();
 expect(await screen.findByText("工厂复核员")).toBeTruthy();
 expect(screen.queryByText("当前管理员")).toBeNull();
 expect(screen.queryByText("后台计算服务")).toBeNull();
 fireEvent.click(screen.getByRole("button", { name: "新建账号" }));
 const select = screen.getByLabelText("角色") as HTMLSelectElement;
 expect([...select.options].map(option => option.text)).toEqual(["量产测试执行者", "量产测试管理员"]);
 expect(select.value).toBe("FACTORY_VIEWER");
});
it("requests a reason only when an action is selected and sends the original role on a change", async () => {
 const reviewer = renderDirectory();
 const change = vi.spyOn(adminApi, "changeRole").mockResolvedValue({ role: "FACTORY_VIEWER" });
 const disable = vi.spyOn(adminApi, "disableUser").mockResolvedValue({...reviewer,enabled:false});
 const row = (await screen.findByText("工厂复核员")).closest("tr")!;
 expect(screen.queryByLabelText("停用理由")).toBeNull();
 fireEvent.click(within(row).getByText("停用"));
 fireEvent.change(screen.getByLabelText("停用理由"), { target: { value: "班次调整" } });
 fireEvent.click(screen.getByText("取消"));
 expect(disable).not.toHaveBeenCalled();
 fireEvent.click(within(row).getByText("调整角色"));
 fireEvent.change(screen.getByLabelText("新角色"), { target: { value: "FACTORY_VIEWER" } });
 fireEvent.change(screen.getByLabelText("变更理由"), { target: { value: "调整为查看权限" } });
 fireEvent.click(screen.getByText("保存角色"));
 await waitFor(() => expect(change).toHaveBeenCalledWith(reviewer.id, reviewer.role, "FACTORY_VIEWER", "调整为查看权限"));
 await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
 fireEvent.click(within(row).getByText("停用"));
 expect((screen.getByText("确认停用") as HTMLButtonElement).disabled).toBe(true);
 fireEvent.change(screen.getByLabelText("停用理由"), { target: { value: "停用测试账号" } });
 fireEvent.click(screen.getByText("确认停用"));
 await waitFor(() => expect(disable).toHaveBeenCalledWith(reviewer.id, "停用测试账号"));
});
