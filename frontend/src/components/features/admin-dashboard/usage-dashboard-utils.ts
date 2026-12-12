/* eslint-disable i18next/no-literal-string */
import { parseDateAsUTC } from "#/utils/format-time-delta";
import { I18nKey } from "#/i18n/declaration";

export const TIME_WINDOWS = [
  { label: "7d", value: "7d" },
  { label: "30d", value: "30d" },
  { label: "90d", value: "90d" },
  { label: "YTD", value: "ytd" },
];

export const AGENT_COLORS = [
  "#3B82F6",
  "#F59E0B",
  "#10B981",
  "#8B5CF6",
  "#EF4444",
  "#06B6D4",
  "#F97316",
];

export const formatTokens = (tokens: number) => {
  if (tokens >= 1000000) return `${(tokens / 1000000).toFixed(1)}M`;
  if (tokens >= 1000) return `${(tokens / 1000).toFixed(1)}K`;
  return tokens.toString();
};

export const formatCost = (cost: number) => {
  if (cost >= 1000) return `$${(cost / 1000).toFixed(1)}k`;
  return `$${cost.toFixed(2)}`;
};

export const formatShortDate = (dateStr: string) => {
  const date = new Date(dateStr);
  return date.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    // Date-only strings parse as UTC midnight; local rendering shifts
    // every label a day back for viewers west of UTC.
    timeZone: "UTC",
  });
};

export const formatDateTime = (dateStr: string) => {
  const date = parseDateAsUTC(dateStr);
  return date.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
};

export const formatDateTimeOrDash = (value?: string | null) =>
  value ? formatDateTime(value) : "-";

export const formatDuration = (start?: string | null, end?: string | null) => {
  if (!start || !end) return "-";
  const startMs = new Date(start).getTime();
  const endMs = new Date(end).getTime();
  if (Number.isNaN(startMs) || Number.isNaN(endMs)) return "-";
  const diffMs = Math.max(0, endMs - startMs);
  const totalMinutes = Math.floor(diffMs / 60000);
  const totalHours = Math.floor(totalMinutes / 60);
  if (totalHours >= 24) {
    const days = Math.floor(totalHours / 24);
    const hours = totalHours % 24;
    return `${days}d ${hours}h`;
  }
  if (totalHours > 0) {
    return `${totalHours}h ${totalMinutes % 60}m`;
  }
  return `${totalMinutes}m`;
};

export const formatPrLabel = (prNumber: number, repository?: string | null) =>
  repository ? `${repository} #${prNumber}` : `#${prNumber}`;

export const formatBudget = (
  user: {
    budget_monthly_limit?: number | null;
    budget_is_disabled?: boolean;
  },
  translate: (key: I18nKey) => string,
) => {
  if (user.budget_is_disabled)
    return translate(I18nKey.SETTINGS$BUDGETS_UNLIMITED);
  if (user.budget_monthly_limit == null) return "-";
  return formatCost(user.budget_monthly_limit);
};

export const formatAgentLabel = (conversation: {
  agent_kind?: string | null;
  llm_model?: string | null;
}) => {
  const agentKind = conversation.agent_kind ?? null;
  if (agentKind === "acp") {
    const llmModel = conversation.llm_model ?? "";
    const llmModelLower = llmModel.toLowerCase();
    if (!llmModel) return "ACP";
    if (llmModelLower.includes("claude")) return "Claude";
    if (llmModelLower.includes("codex")) return "Codex";
    if (llmModelLower.includes("gpt") || llmModelLower.includes("openai")) {
      return "OpenAI";
    }
    if (llmModelLower.includes("gemini")) return "Gemini";
    return llmModel;
  }
  if (agentKind === "openhands") return "OpenHands";
  return agentKind || "-";
};

export type SortOrder = "asc" | "desc";
export type SortValue = string | number | null | undefined;

// Columns whose first click sorts A→Z; every other column starts high→low.
const ASCENDING_FIRST_SORT_KEYS = new Set([
  "user",
  "user_email",
  "org_name",
  "title",
  "llm_model",
  "agent",
  "trigger",
  "model_name",
]);

export const nextSortState = (
  current: { sortBy: string | null; sortOrder: SortOrder },
  key: string,
): { sortBy: string; sortOrder: SortOrder } => {
  if (current.sortBy === key) {
    return {
      sortBy: key,
      sortOrder: current.sortOrder === "asc" ? "desc" : "asc",
    };
  }
  return {
    sortBy: key,
    sortOrder: ASCENDING_FIRST_SORT_KEYS.has(key) ? "asc" : "desc",
  };
};

const timestampOrNull = (value?: string | null) => {
  if (!value) return null;
  const ms = parseDateAsUTC(value).getTime();
  return Number.isNaN(ms) ? null : ms;
};

/** Sorts a copy of `rows`. Empty values go last in both directions. */
export const sortRows = <T>(
  rows: T[],
  getValue: (row: T) => SortValue,
  sortOrder: SortOrder,
): T[] => {
  const direction = sortOrder === "asc" ? 1 : -1;
  return [...rows].sort((left, right) => {
    const a = getValue(left);
    const b = getValue(right);
    const aEmpty = a === null || a === undefined || a === "";
    const bEmpty = b === null || b === undefined || b === "";
    if (aEmpty || bEmpty) return Number(aEmpty) - Number(bEmpty);
    if (a === b) return 0;
    if (typeof a === "number" && typeof b === "number") {
      return (a - b) * direction;
    }
    return (
      String(a).localeCompare(String(b), undefined, { sensitivity: "base" }) *
      direction
    );
  });
};

export const conversationSortValue = (
  row: {
    user_email?: string | null;
    org_name?: string | null;
    title?: string | null;
    llm_model?: string | null;
    agent_kind?: string | null;
    trigger?: string | null;
    total_tokens: number;
    accumulated_cost: number;
    created_at?: string | null;
    updated_at?: string | null;
  },
  sortBy: string,
): SortValue => {
  switch (sortBy) {
    case "user_email":
      return row.user_email;
    case "org_name":
      return row.org_name;
    case "title":
      return row.title;
    case "llm_model":
      return row.llm_model;
    case "agent":
      return formatAgentLabel(row);
    case "trigger":
      return row.trigger;
    case "total_tokens":
      return row.total_tokens;
    case "accumulated_cost":
      return row.accumulated_cost;
    case "duration": {
      const start = timestampOrNull(row.created_at);
      const end = timestampOrNull(row.updated_at);
      return start === null || end === null ? null : end - start;
    }
    case "created_at":
      return timestampOrNull(row.created_at);
    default:
      return timestampOrNull(row.updated_at);
  }
};

export const userUsageSortValue = (
  user: {
    user_name?: string | null;
    user_email?: string | null;
    org_name?: string | null;
    conversation_count: number;
    first_conversation_at?: string | null;
    last_conversation_at?: string | null;
    first_login_at?: string | null;
    last_login_at?: string | null;
    spend_mtd: number;
    spend_ytd: number;
    spend_lifetime: number;
    budget_monthly_limit?: number | null;
    budget_is_disabled?: boolean;
    prs_merged?: number | null;
  },
  sortBy: string,
): SortValue => {
  switch (sortBy) {
    case "user":
      return user.user_name ?? user.user_email;
    case "org_name":
      return user.org_name;
    case "conversation_count":
      return user.conversation_count;
    case "first_conversation_at":
      return timestampOrNull(user.first_conversation_at);
    case "last_conversation_at":
      return timestampOrNull(user.last_conversation_at);
    case "first_login_at":
      return timestampOrNull(user.first_login_at);
    case "last_login_at":
      return timestampOrNull(user.last_login_at);
    case "spend_mtd":
      return user.spend_mtd;
    case "spend_ytd":
      return user.spend_ytd;
    case "spend_lifetime":
      return user.spend_lifetime;
    case "budget":
      // An unlimited budget is the largest budget.
      return user.budget_is_disabled
        ? Number.POSITIVE_INFINITY
        : user.budget_monthly_limit;
    case "prs_merged":
      return user.prs_merged;
    default:
      return null;
  }
};

export const formatMergedStatus = (merged?: boolean | null) => {
  if (merged === true) return "Yes";
  if (merged === false) return "No";
  return "-";
};

const escapeCsvField = (value: string | number) => {
  const stringValue = String(value);
  if (/[",\n]/.test(stringValue)) {
    return `"${stringValue.replace(/"/g, '""')}"`;
  }
  return stringValue;
};

/**
 * Convert tabular data into a CSV string, escaping fields that contain
 * commas, quotes, or newlines per RFC 4180.
 */
export const rowsToCsv = (
  headers: string[],
  rows: (string | number)[][],
): string => {
  const lines = [headers, ...rows].map((row) =>
    row.map(escapeCsvField).join(","),
  );
  return lines.join("\n");
};

export const buildExportFilename = (prefix: string) => {
  const timestamp = new Date()
    .toISOString()
    .replace(/[-:]/g, "")
    .replace(/\..+/, "")
    .replace("T", "_");
  return `${prefix}_${timestamp}.csv`;
};
