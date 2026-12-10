// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import * as client from "../client";
import { RobotTestRecords } from "./RobotTestRecords";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });
it("lists a pending blocked test for this robot and opens the exact archive",async () => {
  const fetch = vi.spyOn(client,"apiRequest").mockResolvedValue({items:[{id:"archive-a",code:"AR-A",test_name:"转向行走",station:"RD",tester:"测试员",started_at:null,declared_seconds:1.5,submission_status:"PENDING",verdict:"blocked"}],next_cursor:null});
  const open = vi.fn();
  render(<QueryClientProvider client={new QueryClient()}><RobotTestRecords id="sample-a" open={open}/></QueryClientProvider>);
  fireEvent.click(await screen.findByText("转向行走"));
  expect(open).toHaveBeenCalledWith("archive-a");
  expect(screen.getByText("1.5 秒")).toBeTruthy();
  expect(screen.getByText("待审核")).toBeTruthy();
  expect(screen.getByText("受阻 / 无法完成")).toBeTruthy();
  expect(fetch.mock.calls[0][0]).toBe("/api/v1/assets/sample-a/test-records");
});
