import { describe, expect, it } from "vitest";

import {
  parsePluginManifestDashboard,
  validatePluginDashboardTokenRoute,
} from "./plugin-manifest";

describe("plugin dashboard token routes", () => {
  it("defaults a bound route to no scopes", () => {
    const { value, problems } = parsePluginManifestDashboard([
      { path: "/api/plugins/myapp/data", provider: "my-provider" },
    ]);
    expect(problems).toEqual([]);
    expect(value).toEqual([
      { path: "/api/plugins/myapp/data", provider: "my-provider", required_scopes: [] },
    ]);
  });

  it("keeps a legacy unbound route", () => {
    const { value, problems } = parsePluginManifestDashboard([{ path: "/api/plugins/myapp/legacy" }]);
    expect(problems).toEqual([]);
    expect(value[0].provider).toBeUndefined();
    expect(value[0].required_scopes).toEqual([]);
  });

  it("preserves scope order and drops duplicates", () => {
    const { value } = parsePluginManifestDashboard([
      { path: "/a", provider: "p", required_scopes: ["b", "a", "b"] },
    ]);
    expect(value[0].required_scopes).toEqual(["b", "a"]);
  });

  it("rejects a bare string instead of splitting it", () => {
    const { route, problem } = validatePluginDashboardTokenRoute(
      { path: "/a", required_scopes: "b" },
      3,
    );
    expect(route).toBeNull();
    expect(problem).toContain("dashboard.token_routes[3]");
    expect(problem).toContain("must be a list of scope strings");
  });

  it("rejects relative, wildcard and traversal paths", () => {
    for (const path of ["api/a", "/a/*", "/a/../b", "/a/./b", "/a/?x=1", "/a/#f", "/a/"]) {
      expect(validatePluginDashboardTokenRoute({ path }).problem, path).toBeTruthy();
    }
  });

  it("rejects unknown keys and malformed provider ids", () => {
    expect(validatePluginDashboardTokenRoute({ path: "/a", providr: "p" }).problem).toContain("unknown key");
    expect(validatePluginDashboardTokenRoute({ path: "/a", provider: "bad provider" }).problem).toContain(
      "provider",
    );
    expect(validatePluginDashboardTokenRoute({ path: "/a", provider: "/p" }).problem).toBeTruthy();
  });

  it("reports duplicate paths once per extra declaration", () => {
    const { value, problems } = parsePluginManifestDashboard([{ path: "/a" }, { path: "/a" }]);
    expect(value.map((route) => route.path)).toEqual(["/a"]);
    expect(problems).toHaveLength(1);
    expect(problems[0]).toContain("duplicate path");
  });

  it("rejects a non-list and non-mapping entries", () => {
    expect(parsePluginManifestDashboard("nope").problems).toEqual([
      "dashboard.token_routes must be a list of route mappings",
    ]);
    expect(parsePluginManifestDashboard(["/a"]).problems[0]).toContain("expected a mapping");
  });

  it("accepts an empty block as no routes", () => {
    expect(parsePluginManifestDashboard([])).toEqual({ value: [], problems: [] });
    expect(parsePluginManifestDashboard(undefined)).toEqual({ value: [], problems: [] });
  });
});