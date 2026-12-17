import { useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiRequest, requestId } from "../client";
import { ErrorState, LoadingState, PageTitle } from "../components/Workbench";
import type { User } from "../security";

const endpoint = "/api/v1/work-orders";
const siteHeaders = { "X-RP1-System": "MFG" };

type Order = {
  id: string;
  order_no: string;
  model: string;
  planned_qty: number;
  planned_date: string | null;
  note: string;
  status: string;
};
type OrderList = { items: Order[] };

export function WorkOrders({ user }: { user: User }) {
  const cache = useQueryClient();
  const queryKey = ["outgoing", user.id, "work-orders"];
  const orders = useQuery({
    queryKey,
    queryFn: ({ signal }) => apiRequest<OrderList>(endpoint, { headers: siteHeaders, signal }),
    retry: false,
  });
  const [adding, setAdding] = useState(false);
  const [created, setCreated] = useState("");
  const submission = useRef<{ body: string; key: string } | null>(null);
  const canCreate = user.role === "SYSTEM_ADMIN" || user.role === "FACTORY_REVIEWER";
  const create = useMutation({
    mutationFn: ({ body, key }: { body: string; key: string }) => apiRequest<Order>(endpoint, {
      method: "POST",
      headers: { ...siteHeaders, "Idempotency-Key": key },
      body,
    }),
    onSuccess: order => {
      cache.setQueryData<OrderList>(queryKey, previous => ({
        items: [order, ...(previous?.items ?? []).filter(item => item.id !== order.id)],
      }));
      void cache.invalidateQueries({ queryKey });
      submission.current = null;
      setAdding(false);
      setCreated(order.order_no);
    },
  });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canCreate || create.isPending) return;
    const fields = new FormData(event.currentTarget);
    const body = JSON.stringify({
      order_no: String(fields.get("order_no")).trim(),
      model: fields.get("model"),
      planned_qty: Number(fields.get("planned_qty")),
      planned_date: fields.get("planned_date") || null,
      note: String(fields.get("note")).trim(),
    });
    // Replay the same submission if the response was lost after the database committed.
    if (submission.current?.body !== body) submission.current = { body, key: requestId() };
    create.mutate(submission.current);
  }

  return <div className="outgoing-page">
    <PageTitle eyebrow="PRODUCTION ORDERS" title="生产工单" trailing={
      canCreate && !adding && orders.data && <button type="button" onClick={() => {
        create.reset();
        setCreated("");
        setAdding(true);
      }}>新建工单</button>
    }/>
    {created && <p role="status">已创建工单 {created}</p>}
    {adding && canCreate && <section aria-labelledby="new-order-title">
      <h2 id="new-order-title">新建工单</h2>
      <form onSubmit={submit}>
        <fieldset className="order-fields" disabled={create.isPending}>
          <label>工单编号<input name="order_no" required maxLength={100} pattern={".*\\S.*"}/></label>
          <label>机型<select name="model" required defaultValue="">
            <option value="" disabled>选择机型</option><option>24轴</option><option>28轴</option>
          </select></label>
          <label>计划数量<input type="number" name="planned_qty" required min={1} max={10000000} step={1}/></label>
          <label>计划日期（选填）<input type="date" name="planned_date"/></label>
          <label className="order-note">备注（选填）<textarea name="note" rows={2} maxLength={2000}/></label>
        </fieldset>
        {create.error && <p role="alert">{create.error.message}</p>}
        <div className="out-shortcuts">
          <button type="submit" disabled={create.isPending}>{create.isPending ? "正在保存" : "保存工单"}</button>
          <button type="button" disabled={create.isPending} onClick={() => setAdding(false)}>取消</button>
        </div>
      </form>
    </section>}
    {orders.isError && <ErrorState error={orders.error} retry={() => void orders.refetch()}/>}
    {orders.isPending && <LoadingState label="正在读取生产工单"/>}
    {orders.data && <section aria-labelledby="order-list-title">
      <div className="order-list-heading"><h2 id="order-list-title">工单列表</h2>
        <button type="button" disabled={orders.isFetching} onClick={() => void orders.refetch()}>刷新</button>
      </div>
      {orders.data.items.length === 0 ? <p>暂无生产工单。</p> :
        <div className="out-scroll" tabIndex={0}><table>
          <thead><tr>{["工单编号", "机型", "计划数量", "计划日期", "状态", "备注"].map(title =>
            <th key={title} scope="col">{title}</th>)}</tr></thead>
          <tbody>{orders.data.items.map(order => <tr key={order.id}>
            <th scope="row">{order.order_no}</th><td>{order.model}</td><td>{order.planned_qty}</td>
            <td>{order.planned_date ?? "—"}</td>
            <td><span className={order.status === "OPEN" ? "out-badge good" : "out-badge"}>
              {order.status === "OPEN" ? "进行中" : order.status === "CLOSED" ? "已关闭" : order.status}
            </span></td>
            <td>{order.note || "—"}</td>
          </tr>)}</tbody>
        </table></div>}
    </section>}
  </div>;
}
