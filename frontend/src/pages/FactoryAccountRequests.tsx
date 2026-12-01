import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiRequest } from "../client";
import { useAuth } from "../auth";
import { roleLabels, type Role } from "../security";

type Application = {id: string; username: string; display_name: string; role: Role; status: string; reason: string; decision_reason?: string};
const path = "/api/v1/factory/account-requests";
const states: Record<string, string> = {PENDING: "待处理", APPROVED: "已开户", REJECTED: "已驳回"};

export function FactoryAccountRequests({admin}: {admin: boolean}) {
  const cache = useQueryClient();
  const {session} = useAuth();
  const key = ["factory-account-requests", session?.user.id];
  const requests = useQuery({queryKey: key, queryFn: ({signal}) => apiRequest<Application[]>(path, {signal})});
  const [editing, setEditing] = useState<string | null>(null);
  const [approve, setApprove] = useState(true);
  const save = useMutation({
    mutationFn: ({url, body}: {url: string; body: object}) => apiRequest(url, {method: "POST", body: JSON.stringify(body), headers: {"Content-Type": "application/json"}}),
    onSuccess: async () => {
      setEditing(null);
      await Promise.all([cache.invalidateQueries({queryKey: key}), cache.invalidateQueries({queryKey: ["admin-users"]})]);
    }
  });
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = Object.fromEntries(new FormData(event.currentTarget));
    if (editing === "new") save.mutate({url: path, body: fields});
    else save.mutate({url: path + "/" + editing + "/decision", body: {...fields, status: approve ? "APPROVED" : "REJECTED"}});
  }
  return <section className="account-directory"><header className="account-heading"><div><h2>工厂账号申请</h2>
    <p>{admin ? "处理量产岗位的开户申请。" : "提交后由系统管理员开户，可在这里查看处理结果。"}</p></div>
    {!editing && <button onClick={() => {save.reset();setEditing("new");}}>申请账号</button>}</header>
    {editing && <form className="factory-application" onSubmit={submit}>
      {editing === "new" ? <><label>用户名<input name="username" required pattern="[a-z0-9][a-z0-9._\-]{0,127}" maxLength={128}/></label>
        <label>显示名称<input name="display_name" required maxLength={255}/></label><label>岗位<select name="role" defaultValue="FACTORY_VIEWER">
          <option value="FACTORY_VIEWER">量产测试执行者</option><option value="FACTORY_REVIEWER">量产测试管理员</option></select></label></> :
        <><strong>{requests.data?.find(row => row.id === editing)?.username}</strong>
          <label>处理结果<select value={approve ? "APPROVED" : "REJECTED"} onChange={e => setApprove(e.target.value === "APPROVED")}>
            <option value="APPROVED">批准开户</option><option value="REJECTED">驳回</option></select></label>
          {approve && <label>初始密码<input name="password" type="password" autoComplete="new-password" required minLength={6} maxLength={1024}/></label>}</>}
      <label>{editing === "new" ? "申请理由" : "处理意见"}<input name="reason" required maxLength={300}/></label>
      <button disabled={save.isPending}>提交</button><button type="button" disabled={save.isPending} onClick={() => setEditing(null)}>取消</button>
      {save.error && <p role="alert">{save.error.message}</p>}</form>}
    {requests.error && <p role="alert">{requests.error.message}</p>}
    {requests.data?.length === 0 && <p>暂无账号申请。</p>}
    {!!requests.data?.length && <table className="account-table"><thead><tr>{["账号", "岗位", "理由", "状态", "处理意见"].map(h => <th key={h}>{h}</th>)}</tr></thead>
      <tbody>{requests.data.map(row => <tr key={row.id}><th>{row.display_name}<small>{row.username}</small></th><td>{roleLabels[row.role]}</td>
        <td>{row.reason}</td><td>{states[row.status]}</td><td>{admin && row.status === "PENDING" ?
          <button disabled={!!editing} onClick={() => {save.reset();setApprove(true);setEditing(row.id);}}>处理申请</button> : row.decision_reason || "—"}</td></tr>)}</tbody></table>}
  </section>;
}
