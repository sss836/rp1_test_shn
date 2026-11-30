import { ArrowRight, Factory, FlaskConical, LockKeyhole, LogOut } from "lucide-react";
import { useAuth } from "./auth";
import { LogoutNotice } from "./pages/AuthScreens";
import { roleLabels, type Role } from "./security";
import "./outgoing/display.css";

export type Workspace = "FACTORY" | "RESEARCH";
export function permitsWorkspace(role: Role, workspace: Workspace) {
  if (role === "SYSTEM_ADMIN") return true;
  return workspace === "FACTORY" ? ["FACTORY_VIEWER", "FACTORY_REVIEWER"].includes(role) : ["VIEWER", "TEST_EXECUTOR"].includes(role);
}

export function WorkspaceChoice({ choose }: { choose: (workspace: Workspace) => void }) {
  const { session, logout, logoutPending } = useAuth();
  if (!session) return null;
  return <div className="workspace-choice"><header><img src="/assets/roboparty-logo.png" alt="RoboParty" /><span>RP1 测试平台</span>
    <button disabled={logoutPending} onClick={() => void logout()}><LogOut size={16}/>退出账号</button></header>
    <main><div className="workspace-choice-inner"><small>RP1 TEST PLATFORM</small><h1>选择工作端</h1><p>{session.user.display_name} · {roleLabels[session.user.role]}</p>
      <div className="workspace-options">{(["FACTORY", "RESEARCH"] as const).map(workspace => {
        const factory = workspace === "FACTORY", allowed = permitsWorkspace(session.user.role, workspace);
        const Icon = factory ? Factory : FlaskConical;
        return <button key={workspace} disabled={!allowed} onClick={() => choose(workspace)} aria-label={factory ? "工厂端" : "研发端"}>
          <Icon/><span><strong>{factory ? "工厂端" : "研发端"}</strong>
          <small>{factory ? "整机出厂检验、测试结果、工厂台架与归档" : "研发测试计划、可靠性分析、曲线与 MTBF"}</small></span>
          {allowed ? <ArrowRight/> : <LockKeyhole aria-label="无访问权限"/>}
        </button>;
      })}</div><LogoutNotice /></div>
      <div className="workspace-robot" aria-hidden="true"><b>RP1</b><img src="/assets/rp1-hero-full.webp" alt=""/></div>
    </main></div>;
}
