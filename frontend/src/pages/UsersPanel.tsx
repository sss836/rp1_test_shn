import { useEffect, useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, UsersRound, Server } from "lucide-react";
import { useAuth } from "../auth";
import { adminApi } from "../securityApi";
import { roleLabels, type Role, type User } from "../security";
import { permitsWorkspace } from "../WorkspaceChoice";
import { minLengthFor, policyHintFor, violatesPasswordPolicy } from "../passwordPolicy";
import "./users.css";

type Action = { type: "create" } | { type: "role" | "disable" | "feishu"; user: User };
const FEISHU_USER_ID = /^[A-Za-z0-9_-]{1,64}$/;
const scopes = { both: "工厂与研发", factory: "仅工厂端", research: "仅研发端" };
function scopeOf(role: Role) {
  if (role === "SYSTEM_ADMIN") return "both";
  return permitsWorkspace(role, "FACTORY") ? "factory" : "research";
}
function RoleOptions({ factoryOnly }: { factoryOnly: boolean }) {
  return Object.entries(roleLabels).filter(([value]) => !factoryOnly || scopeOf(value as Role) === "factory").map(([value, label]) => <option key={value} value={value}>{label}</option>);
}

function AccountDialog({ action, close, saved, factoryOnly }: { factoryOnly: boolean; action: Action; close: () => void; saved: (message: string) => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const cache = useQueryClient();
  const [role, setRole] = useState<Role>(action.type === "role" ? action.user.role : factoryOnly ? "FACTORY_VIEWER" : "VIEWER");
  const [reason, setReason] = useState("");
  const [forceChange, setForceChange] = useState(true);
  const [feishu, setFeishu] = useState(action.type === "feishu" ? action.user.feishu_user_id ?? "" : "");
  const factory = scopeOf(role) === "factory";
  const title = { create: "新建账号", role: "调整角色", disable: "停用账号", feishu: "绑定飞书账号" }[action.type];
  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    return () => el.close();
  }, []);
  const save = useMutation({
    mutationFn: async (fields: FormData) => {
      if (action.type === "role") {
        await adminApi.changeRole(action.user.id, action.user.role, role, reason.trim());
        return "已更新 " + action.user.username + " 的角色。";
      }
      if (action.type === "feishu") {
        const value = feishu.trim() || null;
        await adminApi.setFeishuUserId(action.user.id, value, reason.trim());
        return value ? `已将 ${action.user.username} 绑定到飞书 user_id ${value}。` : `已解除 ${action.user.username} 的飞书绑定。`;
      }
      if (action.type === "disable") {
        await adminApi.disableUser(action.user.id, reason.trim());
        return "已停用 " + action.user.username + "。";
      }
      const username = String(fields.get("username")).trim();
      const password = String(fields.get("password"));
      if (violatesPasswordPolicy(password, role)) throw new Error(`初始密码${policyHintFor(role)}。`);
      await adminApi.createUser({ username, display_name: String(fields.get("display_name")).trim(), role,
        password, must_change_password: factory || forceChange });
      return "已创建账号 " + username + "。";
    },
    onSuccess: async message => {
      await cache.invalidateQueries({ queryKey: ["admin-users"] });
      saved(message);
    }
  });
  const feishuValue = feishu.trim();
  const feishuInvalid = action.type === "feishu" && (feishuValue === (action.user.feishu_user_id ?? "")
    || (feishuValue !== "" && (!FEISHU_USER_ID.test(feishuValue) || /^o[un]_/.test(feishuValue))));
  const invalid = action.type !== "create" && (!reason.trim() || (action.type === "role" && role === action.user.role) || feishuInvalid);
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!save.isPending && !invalid) save.mutate(new FormData(event.currentTarget));
  }
  return <dialog ref={dialog} className="account-dialog" aria-labelledby="account-dialog-title"
    onCancel={e => { e.preventDefault(); if (!save.isPending) close(); }}>
    <form onSubmit={submit}>
      <h2 id="account-dialog-title">{title}</h2>
      {action.type !== "create" && <p className="account-target">{action.user.display_name} · {action.user.username}</p>}
      {action.type === "create" && <>
        <label>用户名<input name="username" autoComplete="off" required maxLength={128} pattern="[a-z0-9][a-z0-9._\-]{0,127}" /></label>
        <label>显示名称<input name="display_name" required maxLength={255} /></label>
      </>}
      {action.type === "feishu" && <label>飞书 user_id<input value={feishu} onChange={e => setFeishu(e.target.value)} maxLength={64} autoComplete="off" placeholder="例如 f7cb567e；留空表示解除绑定" />
        <small>填租户内的 user_id，不要填 ou_ 开头的 open_id 或 on_ 开头的 union_id。审批是否生效以绑定时的平台账号和角色为准。</small></label>}
      {action.type !== "disable" && action.type !== "feishu" && <label>{action.type === "create" ? "角色" : "新角色"}
        <select value={role} onChange={e => setRole(e.target.value as Role)}><RoleOptions factoryOnly={factoryOnly} /></select></label>}
      {action.type === "create" ? <>
        <label>初始密码<input type="password" name="password" autoComplete="new-password" required minLength={minLengthFor(role)} maxLength={1024} placeholder={policyHintFor(role)} /></label>
        <label className="account-check"><input type="checkbox" checked={factory || forceChange} disabled={factory} onChange={e => setForceChange(e.target.checked)} />首次登录强制改密</label>
      </> : <>
        <label>{{ role: "变更理由", disable: "停用理由", feishu: "变更理由" }[action.type]}<textarea required rows={3} maxLength={action.type === "role" ? 300 : 2048} value={reason} onChange={e => setReason(e.target.value)} /></label>
        <p className="account-target">{{ role: "变更生效后，该账号需要重新登录。", disable: "确认后将撤销该账号的当前会话，并停止其访问。", feishu: "绑定变化在量产服务下一次处理审批前生效，并写入审计记录。" }[action.type]}</p>
      </>}
      {save.error && <p className="form-error" role="alert">{save.error.message}</p>}
      <footer><button type="button" disabled={save.isPending} onClick={close}>取消</button>
        <button className={action.type === "disable" ? "account-danger" : "account-primary"} disabled={invalid || save.isPending}>
          {save.isPending ? "提交中…" : { create: "创建账号", role: "保存角色", disable: "确认停用", feishu: "保存绑定" }[action.type]}</button></footer>
    </form>
  </dialog>;
}

export function UsersPanel({ standalone = false }: { standalone?: boolean }) {
  const { session } = useAuth();
  const query = useQuery({ queryKey: ["admin-users"], queryFn: ({ signal }) => adminApi.users(signal) });
  const [kind, setKind] = useState<User["kind"]>("HUMAN");
  const [scope, setScope] = useState("all");
  const [action, setAction] = useState<Action | null>(null);
  const [notice, setNotice] = useState("");
  const people = kind === "HUMAN";
  const rows = query.data?.filter(user => (!standalone || scopeOf(user.role) === "factory") && user.kind === kind && (!people || scope === "all" || scopeOf(user.role) === scope));
  const Title = standalone ? "h1" : "h2";
  function open(next: Action) { setNotice(""); setAction(next); }
  return <section className={standalone ? "account-directory factory-accounts" : "account-directory"} aria-labelledby="account-directory-title">
    <header className="account-heading"><div><Title id="account-directory-title" data-page-heading={standalone || undefined} tabIndex={-1}>用户管理</Title>
      <p>{standalone ? "量产测试管理员与量产测试执行者" : "管理工厂端和研发端的账号与访问权限。"}</p></div>
      <button className="account-primary" onClick={() => open({ type: "create" })}><Plus size={17} aria-hidden="true" />新建账号</button></header>
    {notice && <p className="account-notice" role="status">{notice}</p>}
    <div className="account-list">
      {!standalone && <div className="account-toolbar"><div className="account-kinds" role="group" aria-label="账号类型">
        {(["HUMAN", "SERVICE"] as const).map(type => {
          const Icon = type === "HUMAN" ? UsersRound : Server;
          return <button key={type} aria-pressed={kind === type} onClick={() => setKind(type)}><Icon size={17} aria-hidden="true"/>
            {type === "HUMAN" ? "人员账号" : "服务账号"}{query.data && <span>{query.data.filter(user => user.kind === type).length}</span>}</button>;
        })}</div>
        {people && <select aria-label="按工作端筛选" value={scope} onChange={e => setScope(e.target.value)}><option value="all">全部工作端</option>
          {Object.entries(scopes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select>}</div>}
      {query.error && <p className="account-empty" role="alert">{query.error.message} <button onClick={() => void query.refetch()}>重新读取</button></p>}
      {query.isPending && <p className="account-empty" role="status">正在读取账号…</p>}
      {rows && (rows.length === 0 ? <p className="account-empty">当前条件下没有账号。</p> :
        <table className="account-table"><thead><tr>{(standalone ? ["账号", "岗位", "飞书 user_id", "状态", "操作"] : people ? ["账号", "访问范围", "角色", "飞书 user_id", "状态", "操作"] : ["账号", "访问范围", "角色", "状态", "操作"]).map(name => <th scope="col" key={name}>{name}</th>)}</tr></thead>
          <tbody>{rows.map(user => {
            const own = user.id === session?.user.id;
            const scopeKey = scopeOf(user.role);
            return <tr key={user.id}><th scope="row"><strong>{user.display_name}</strong>{user.display_name !== user.username && <small>{user.username}</small>}</th>
              {!standalone && <td data-label="访问范围"><span className={'account-scope ' + (people ? scopeKey : '')}>{people ? scopes[scopeKey] : "服务接口"}</span></td>}
              <td data-label={standalone ? "岗位" : "角色"}>{roleLabels[user.role]}</td>
              {people && <td data-label="飞书 user_id">{user.feishu_user_id ? <code>{user.feishu_user_id}</code> : <span className="account-muted">未绑定</span>}</td>}
              <td data-label="状态"><span className={'account-state ' + (user.enabled ? 'enabled' : '')}>{user.enabled ? "已启用" : "已停用"}</span>
                {people && user.enabled && user.must_change_password && <small>待改密</small>}</td>
              <td data-label="操作">{own ? <div className="account-actions"><span className="account-muted">当前账号</span>
                <button onClick={() => open({ type: "feishu", user })}>绑定飞书</button></div> : !user.enabled ? "—" : <div className="account-actions">
                {people && <button onClick={() => open({ type: "role", user })}>调整角色</button>}
                {people && <button onClick={() => open({ type: "feishu", user })}>绑定飞书</button>}
                <button onClick={() => open({ type: "disable", user })}>停用</button></div>}</td></tr>;
          })}</tbody></table>)}
    </div>
    {action && <AccountDialog factoryOnly={standalone} action={action} close={() => setAction(null)} saved={message => { setNotice(message); setAction(null); }} />}
  </section>;
}
