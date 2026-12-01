import { Archive, ArrowLeftRight, Box, Building2, ClipboardList, FileText, LayoutGrid, LogOut, ShieldCheck, UserRound } from "lucide-react";
import type { View } from "../navigation";
import { roleLabels, type User } from "../security";

const menus = [
  { view: "outgoing", label: "出厂总览", icon: LayoutGrid },
  { view: "outgoing-units", label: "整机台账", icon: Box },
  { view: "outgoing-catalog", label: "出厂检验目录", icon: ClipboardList },
  { view: "outgoing-results", label: "测试结果与报告", icon: FileText },
  { view: "factory", label: "工厂测试", icon: Archive }
] as const;
export function FactoryNavigation({ view, user, navigate, choose, logout, busy }: {
  view: View; user: User; navigate: (view: View) => void; choose: () => void; logout: () => void; busy: boolean;
}) {
  const selected = ["archives", "archive", "curves", "import", "home"].includes(view) ? "factory" : view;
  return <aside className="mfg-sidebar">
    <img className="mfg-wordmark" src="/assets/roboparty-logo.png" alt="RoboParty" />
    <div className="mfg-identity"><Building2/><span><strong>工厂端</strong><small>MANUFACTURING</small></span></div>
    <nav aria-label="工厂端导航">{menus.map(({ view: key, label, icon: Icon }, index) =>
      <div key={key}>{(index === 0 || index === 4) && <small>{index === 0 ? "整机出厂检验" : "平台工厂记录"}</small>}
        <button type="button" onClick={() => navigate(key)} aria-current={selected === key ? "page" : undefined}><Icon/>{label}</button></div>)}</nav>
    <div className="mfg-account"><button onClick={() => navigate("account")}><UserRound/><span>{user.display_name}<small>{roleLabels[user.role]}</small></span></button>
      {["SYSTEM_ADMIN", "FACTORY_REVIEWER"].includes(user.role) && <button aria-current={view === "admin" ? "page" : undefined} onClick={() => navigate("admin")}><ShieldCheck/>{user.role === "SYSTEM_ADMIN" ? "用户管理" : "账号申请"}</button>}
      <button onClick={choose}><ArrowLeftRight/>切换工作端</button><button disabled={busy} onClick={logout}><LogOut/>退出账号</button></div>
  </aside>;
}
export function factoryPageLabel(view: View) {
  return menus.find(item => item.view === view)?.label ?? ({account: "账户设置", admin: "用户管理", home: "机器人总览", import: "上传测试记录", curves: "曲线分析", archive: "归档详情"} as Partial<Record<View,string>>)[view] ?? "工厂测试";
}
