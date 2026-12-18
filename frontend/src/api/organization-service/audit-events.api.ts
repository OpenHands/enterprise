import { openHands } from "../open-hands-axios";

/**
 * One changed field of an audited change. `old` and `new` are present only
 * for fields the server allows to be shown; any other field is named only.
 */
export interface AuditEventChange {
  field: string;
  old?: unknown;
  new?: unknown;
}

/**
 * One audited change (`AuditEventItem`). The instance-wide API also says which
 * organization it happened in (`InstanceAuditEventItem`).
 */
export interface AuditEvent {
  /** Only from the instance-wide API. Null for an instance-wide event. */
  org_id?: string | null;
  /** The name when the event happened: it stays after a rename or a delete. */
  org_name?: string | null;
  event_id: string;
  occurred_at: string;
  action: string;
  category: string;
  outcome: string;
  actor_type: string;
  actor_user_id: string | null;
  actor_email: string | null;
  actor_role: string | null;
  auth_method: string | null;
  target_type: string | null;
  target_id: string | null;
  target_name: string | null;
  changes: AuditEventChange[];
  metadata: Record<string, unknown>;
  ip: string | null;
  user_agent: string | null;
  /** Also on the server log lines of the request. Null on older events. */
  request_id: string | null;
  source: string;
}

export interface AuditEventPage {
  items: AuditEvent[];
  next_page_id: string | null;
}

/**
 * Filters of an audit log. Each one narrows the list. `org_id`, `instance_only`
 * and `actor_role` are for the instance-wide log only.
 */
export interface AuditEventFilters {
  org_id?: string;
  /** Only the events with no organization. */
  instance_only?: boolean;
  actor_role?: string;
  /** ISO time with an offset: only the events at or after it. */
  occurred_at__gte?: string;
  /** ISO time with an offset: only the events before it. */
  occurred_at__lt?: string;
  category?: string;
  action?: string;
  outcome?: string;
  /** The actor's whole email address. */
  actor_email?: string;
  /** Part of the actor's email address or of the target's name. */
  search?: string;
  target_type?: string;
  target_id?: string;
  /**
   * The name an organization secret has now: only its events, under every
   * name it has had. For an organization's log only.
   */
  secret_history?: string;
}

/** Who created an organization secret and who changed it last. */
export interface OrgSecretAuditSummary {
  name: string;
  /** Null for a secret that is older than audit logging. */
  created: AuditEvent | null;
  last_changed: AuditEvent;
}

/** The file an export downloads: CSV for a spreadsheet, NDJSON for a SIEM. */
export type AuditExportFormat = "csv" | "ndjson";

/** How many days audit events are kept before they are deleted. */
export interface AuditLogRetention {
  retention_days: number;
}

const PAGE_SIZE = 50;

const RETENTION_PATH = "/api/admin/audit-log-retention";

/**
 * The audit log of an organization. Needs the `view_audit_log` permission
 * and the `enable_audit_log` feature flag. The retention needs neither: any
 * signed-in user can read it, and a Super Admin sets it. The instance-wide log
 * needs a Super Admin and the same feature flag.
 */
export const auditEventsService = {
  /** One page of events, newest first. `pageId` is a previous page's `next_page_id`. */
  list: async (
    orgId: string,
    filters: AuditEventFilters,
    pageId: string | null,
    limit = PAGE_SIZE,
  ) => {
    const { data } = await openHands.get<AuditEventPage>(
      `/api/organizations/${orgId}/audit-events`,
      {
        params: {
          limit,
          ...filters,
          ...(pageId ? { page_id: pageId } : {}),
        },
      },
    );
    return data;
  },

  /** One page of the events of every organization and of the instance. */
  listAll: async (filters: AuditEventFilters, pageId: string | null) => {
    const { data } = await openHands.get<AuditEventPage>(
      "/api/admin/audit-events",
      {
        params: {
          limit: PAGE_SIZE,
          ...filters,
          ...(pageId ? { page_id: pageId } : {}),
        },
      },
    );
    return data;
  },

  /**
   * The address the browser downloads the events that match `filters` from,
   * as one file. `orgId` is null for the instance-wide log. The server records
   * each download as an event.
   */
  exportUrl: (
    orgId: string | null,
    filters: AuditEventFilters,
    format: AuditExportFormat,
  ) => {
    const params = new URLSearchParams({ format });
    Object.entries(filters).forEach(([name, value]) =>
      params.set(name, String(value)),
    );
    const path = orgId
      ? `/api/organizations/${orgId}/audit-events`
      : "/api/admin/audit-events";
    return `${path}/export?${params.toString()}`;
  },

  /**
   * Who created each secret of an organization and who changed it last, from
   * the audit log. A secret with no event is not listed.
   */
  listSecretSummaries: async (orgId: string) => {
    const { data } = await openHands.get<{ items: OrgSecretAuditSummary[] }>(
      `/api/organizations/${orgId}/audit-events/secrets`,
    );
    return data.items;
  },

  getRetention: async () => {
    const { data } = await openHands.get<AuditLogRetention>(RETENTION_PATH);
    return data;
  },

  updateRetention: async (retention: AuditLogRetention) => {
    const { data } = await openHands.put<AuditLogRetention>(
      RETENTION_PATH,
      retention,
    );
    return data;
  },
};
