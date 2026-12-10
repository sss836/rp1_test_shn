// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { ExposureReview } from "./ExposureReview";
import * as client from "../client";
vi.mock("../client", () => ({ apiRequest: vi.fn() }));
afterEach(() => { cleanup(); vi.resetAllMocks(); });
function mount() { return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><ExposureReview campaign="campaign" scope="OVERALL" scopeId="scope-v1" /></QueryClientProvider>); }
const data={items:[{id:"a",asset:"SN-A",seconds:60,state:"PENDING",revision:"v1",blockers:[],reason:"",started_at:"2026-01-01",ended_at:"2026-01-02"}],collected_seconds:60,next_cursor:null,can_edit:true};
it("requires one batch reason and submits the displayed revision", async () => {
  vi.mocked(client.apiRequest).mockResolvedValue(data); mount();
  const checkbox=await screen.findByRole("checkbox"); fireEvent.click(checkbox);
  expect((screen.getByRole("button",{name:"批量有效"}) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(screen.getByRole("textbox"),{target:{value:"已核实正常时段"}});
  fireEvent.click(screen.getByRole("button",{name:"批量有效"}));
  await waitFor(() => expect(client.apiRequest).toHaveBeenCalledWith(expect.any(String),expect.objectContaining({method:"POST",body:JSON.stringify({items:[{id:"a",revision:"v1"}],decision:"INCLUDED",reason:"已核实正常时段",scope_id:"scope-v1"})})));
});
it("keeps review outage separate from acquisition", async () => {
  vi.mocked(client.apiRequest).mockRejectedValue(new Error("offline")); mount();
  expect(await screen.findByRole("alert")).toHaveProperty("textContent",expect.stringContaining("不影响采集"));
});
