/**
 * Manifest-level dashboard token routes (plugin.yaml: `dashboard.token_routes`).
 *
 * A route binds an exact path under the plugin's dashboard mount to the token provider that the same
 * plugin registered (PR #151760). Omitting `provider` keeps the legacy unbound route. Defaults:
 * `required_scopes` is empty and a missing/null `provider` means unbound.
 *
 * The rules mirror `hermes_cli.plugins_manifest.parse_dashboard_token_routes`; the Python side is
 * authoritative for loads, this one lets the desktop validate/display the same declarations.
 */

export interface PluginDashboardTokenRoute {
  /** Exact, absolute route path — no wildcards, query, or dot segments. */
  readonly path: string;
  /** Token provider registered by this same plugin. Omit for a legacy unbound route. */
  readonly provider?: string;
  /** Scopes the presenting token must carry; defaults to none. */
  readonly required_scopes?: readonly string[];
}

export interface PluginManifestDashboard {
  readonly token_routes?: readonly PluginDashboardTokenRoute[];
}

export const PROVIDER_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
export const ROUTE_KEYS = ["path", "provider", "required_scopes"] as const;

export type ParseResult<T> = { value: T; problems: string[] };

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function isProviderIdentifier(value: unknown): value is string {
  return typeof value === "string" && PROVIDER_ID_PATTERN.test(value);
}

export function validatePluginDashboardTokenRoute(
  entry: unknown,
  index = 0,
): { route: PluginDashboardTokenRoute | null; problem: string | null } {
  const where = `dashboard.token_routes[${index}]`;
  if (!isRecord(entry)) {
    return { route: null, problem: `${where}: expected a mapping with a 'path'` };
  }
  const unknown = Object.keys(entry).filter((key) => !(ROUTE_KEYS as readonly string[]).includes(key)).sort();
  if (unknown.length > 0) {
    return {
      route: null,
      problem: `${where}: unknown key(s) ${unknown.map((key) => JSON.stringify(key)).join(", ")} `
        + "(allowed: path, provider, required_scopes)",
    };
  }
  const path = entry.path;
  if (typeof path !== "string" || path.length === 0) {
    return { route: null, problem: `${where}: 'path' must be a non-empty string` };
  }
  if (path.length > 512) {
    return { route: null, problem: `${where}: 'path' is longer than 512 characters` };
  }
  if (!path.startsWith("/")) {
    return { route: null, problem: `${where}: 'path' must start with '/' (got ${JSON.stringify(path)})` };
  }
  if (/[?#{}*\\]/.test(path)) {
    return {
      route: null,
      problem: `${where}: 'path' must be an exact path and may not contain '?', '#', '{', '}', '*' or a backslash `
        + `(got ${JSON.stringify(path)})`,
    };
  }
  if (path.split("/").some((segment) => segment === "." || segment === "..")) {
    return { route: null, problem: `${where}: 'path' must not contain '.' or '..' segments (got ${JSON.stringify(path)})` };
  }
  if (path.length > 1 && path.endsWith("/")) {
    return { route: null, problem: `${where}: 'path' must not end with '/' (got ${JSON.stringify(path)})` };
  }
  const provider = entry.provider;
  if (provider !== undefined && provider !== null && !isProviderIdentifier(provider)) {
    return {
      route: null,
      problem: `${where}: 'provider' ${JSON.stringify(provider)} must match `
        + "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
    };
  }
  const rawScopes = entry.required_scopes;
  let scopes: readonly string[] = [];
  if (rawScopes !== undefined && rawScopes !== null) {
    if (!Array.isArray(rawScopes)) {
      return {
        route: null,
        problem: `${where}: 'required_scopes' must be a list of scope strings `
          + `(got ${typeof rawScopes})`,
      };
    }
    const clean: string[] = [];
    for (const scope of rawScopes) {
      if (typeof scope !== "string" || scope.length === 0) {
        return { route: null, problem: `${where}: every 'required_scopes' entry must be a non-empty string` };
      }
      if (scope.length > 128) {
        return { route: null, problem: `${where}: scope ${JSON.stringify(scope)} is longer than 128 characters` };
      }
      if (!clean.includes(scope)) {
        clean.push(scope);
      }
    }
    scopes = clean;
  }
  return {
    route: {
      path,
      ...(provider === undefined || provider === null ? {} : { provider }),
      required_scopes: scopes,
    },
    problem: null,
  };
}

export function parsePluginManifestDashboard(raw: unknown): ParseResult<PluginDashboardTokenRoute[]> {
  if (raw === undefined || raw === null) {
    return { value: [], problems: [] };
  }
  if (!Array.isArray(raw)) {
    return { value: [], problems: ["dashboard.token_routes must be a list of route mappings"] };
  }
  const routes: PluginDashboardTokenRoute[] = [];
  const problems: string[] = [];
  const pathIndex = new Map<string, number>();
  raw.forEach((entry, index) => {
    const { route, problem } = validatePluginDashboardTokenRoute(entry, index);
    if (route === null) {
      problems.push(problem ?? `dashboard.token_routes[${index}]: invalid entry`);
      return;
    }
    const previous = pathIndex.get(route.path);
    if (previous !== undefined) {
      problems.push(`dashboard.token_routes[${index}]: duplicate path ${JSON.stringify(route.path)} `
        + `(already declared at index ${previous})`);
      return;
    }
    pathIndex.set(route.path, index);
    routes.push(route);
  });
  return { value: routes, problems };
}