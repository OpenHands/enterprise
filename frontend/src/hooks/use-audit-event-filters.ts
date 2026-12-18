import { useSearchParams } from "react-router";
import type { AuditEventFilters } from "#/api/organization-service/audit-events.api";

/** URL params that the API takes under the same name. */
const TEXT_PARAMS = [
  "org_id",
  "actor_role",
  "category",
  "action",
  "outcome",
  "actor_email",
  "search",
  "target_type",
  "target_id",
  "secret_history",
] as const;

/** Every URL param that holds a filter. `from` and `to` are days (YYYY-MM-DD). */
const FILTER_PARAMS = [...TEXT_PARAMS, "instance_only", "from", "to"] as const;

export type AuditFilterParam = (typeof FILTER_PARAMS)[number];

/** Midnight at the start of `day` in the viewer's time zone, like the times in the list. */
const startOfLocalDay = (day: string | null) => {
  if (!day) return null;
  const date = new Date(`${day}T00:00:00`);
  return Number.isNaN(date.getTime()) ? null : date;
};

/**
 * The filters of an Audit Log page. They live in the URL, so a reload or a
 * shared link shows the same list.
 */
export function useAuditEventFilters() {
  const [params, setSearchParams] = useSearchParams();

  const filters: AuditEventFilters = {};
  TEXT_PARAMS.forEach((name) => {
    const value = params.get(name);
    if (value) filters[name] = value;
  });
  if (params.get("instance_only") === "true") {
    filters.instance_only = true;
    // An instance-wide event has no organization, so there is none to send.
    delete filters.org_id;
  }
  const from = startOfLocalDay(params.get("from"));
  if (from) filters.occurred_at__gte = from.toISOString();
  const to = startOfLocalDay(params.get("to"));
  if (to) {
    // `to` is the last day shown: the list ends before the next one starts.
    to.setDate(to.getDate() + 1);
    filters.occurred_at__lt = to.toISOString();
  }

  /** Set the filters that have a value and remove those that are null. */
  const setFilters = (
    changes: Partial<Record<AuditFilterParam, string | null>>,
  ) =>
    setSearchParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        Object.entries(changes).forEach(([name, value]) => {
          if (value) next.set(name, value);
          else next.delete(name);
        });
        return next;
      },
      { replace: true },
    );

  return {
    /** The URL as it is, for a control to show its current value. */
    params,
    /** What to send to the API. */
    filters,
    hasFilters: FILTER_PARAMS.some((name) => params.has(name)),
    setFilters,
    clearFilters: () =>
      setFilters(Object.fromEntries(FILTER_PARAMS.map((name) => [name, null]))),
  };
}
