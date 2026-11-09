import { apiRequest } from "./client";

export type ResearchRobot = {
  source_id: string | null;
  robot_id: string | null;
  station_name: string | null;
  serial_number: string | null;
  model: string | null;
  online: boolean;
  last_seen_at: string | null;
  asset_id: string | null;
  asset_code?: string | null;
  asset_name?: string | null;
  run: { name: string; case_code?: string | null; started_at: string | null } | null;
  cases: Array<{ case_code: string; test_name: string; execution_id: string }>;
};

export type ResearchRobotList = {
  items: ResearchRobot[];
  as_of_at: string;
  offline_after_seconds: number;
  truncated?: boolean;
};

export const researchRobotsApi = {
  list(signal?: AbortSignal) {
    return apiRequest<ResearchRobotList>("/api/v1/whole-machine/robots?include_registered=true", { signal, cache: "no-store", timeoutMs: 12_000 });
  }
};
