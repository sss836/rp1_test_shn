import { describe, expect, it } from "vitest";
import { formatDate, formatDuration, isShowcaseValue, locationHref, readLocation } from "./navigation";

describe("read-model navigation", () => {
  it("round-trips a drill-down route and asset kind", () => {
    const href = locationHref({ view: "execution", kind: "MODULE", id: "EX-01", part: null });
    expect(readLocation(href)).toEqual({
      view: "execution",
      kind: "MODULE",
      id: "EX-01",
      part: null
    });
  });

  it("round-trips the factory and unknown business partitions independently of asset kind", () => {
    for (const domain of ["FACTORY", "UNCLASSIFIED"] as const) {
      const href = locationHref({ view: domain === "FACTORY" ? "factory" : "archives", kind: "MODULE", id: null, part: null, domain });
      expect(readLocation(href).domain).toBe(domain);
    }
    expect(readLocation("?view=archives&domain=invalid").domain).toBeUndefined();
  });

  it("preserves source identity when robot IDs repeat across installations", () => {
    const route = { view: "factory" as const, kind: "WHOLE_MACHINE" as const, id: "same-robot", part: null, source: "PC-02", domain: "FACTORY" as const };
    expect(readLocation(locationHref(route))).toEqual(route);
  });

  it("falls back to the home route for unknown views", () => {
    expect(readLocation("?view=fixture&kind=whole")).toEqual({
      view: "home",
      kind: "WHOLE_MACHINE",
      id: null,
      part: null
    });
  });

  it("builds a part-filtered asset center route", () => {
    const href = locationHref({ view: "assets", kind: "MODULE", id: null, part: "SLEG" });
    expect(href).toContain("view=assets");
    expect(href).toContain("kind=module");
    expect(href).toContain("part=SLEG");
  });

  it("preserves the independent waist/hip asset route", () => {
    expect(readLocation(locationHref({ view: "assets", kind: "MODULE", id: null, part: "WAISTHIP" })).part).toBe("WAISTHIP");
  });

  it.each(["account", "access-request", "admin", "benches"] as const)(
    "round-trips the %s security route",
    (view) => {
      const href = locationHref({ view, kind: "WHOLE_MACHINE", id: null, part: null });
      expect(readLocation(href).view).toBe(view);
    }
  );
});

describe("duration presentation", () => {
  it("uses seconds as the API source unit", () => {
    expect(formatDuration(5400)).toBe("1.50 h");
    expect(formatDuration(90)).toBe("1.5 min");
  });

  it("does not invent a value for missing duration", () => {
    expect(formatDuration(undefined)).toBe("—");
  });

  it("does not throw when an upstream timestamp is malformed", () => {
    expect(formatDate("not-a-date")).toBe("无效时间");
  });
});

it("keeps the native factory archive link distinct from robot and research execution IDs", () => {
  const route = readLocation("?view=factory&kind=whole&domain=FACTORY&factory_archive=11111111-1111-4111-8111-111111111111");
  expect(route.factoryArchive).toBe("11111111-1111-4111-8111-111111111111");
  expect(route.id).toBeNull();
  const params = new URLSearchParams(locationHref(route));
  expect(params.get("factory_archive")).toBe(route.factoryArchive);
  expect(params.get("domain")).toBe("FACTORY");
});

describe("showcase identity", () => {
  it("marks only explicitly prefixed demo records", () => {
    expect(isShowcaseValue("SHOWCASE-RP1-023")).toBe(true);
    expect(isShowcaseValue("DEMO-ASSET-01")).toBe(true);
    expect(isShowcaseValue("RP1-023")).toBe(false);
  });
});

it("opens native unit and report links after choosing the factory workspace", () => {
  expect(readLocation("", "/units/SN%2001")).toMatchObject({view:"outgoing-units", domain:"FACTORY", id:"SN 01"});
  expect(readLocation("", "/archives/result-1")).toMatchObject({view:"outgoing-results", id:"result-1"});
  expect(readLocation("", "/units")).toMatchObject({view:"outgoing-units", id:null});
  expect(readLocation("?view=assets", "/units/SN-A").view).toBe("assets");
});
