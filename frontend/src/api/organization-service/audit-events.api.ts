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

/** Filters of the instance-wide audit log. Each one narrows the list. */
export interface AuditEventFilters {
  org_id?: string;
  /** Only the events with no organization. */
  instance_only?: boolean;
  action?: string;
  actor_role?: string;
}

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
  list: async (orgId: string, pageId: string | null) => {
    const { data } = await openHands.get<AuditEventPage>(
      `/api/organizations/${orgId}/audit-events`,
      {
        params: { limit: PAGE_SIZE, ...(pageId ? { page_id: pageId } : {}) },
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
