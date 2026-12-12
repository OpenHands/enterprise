import { afterAll, beforeAll, describe, expect, it } from "vitest";

import {
  buildExportFilename,
  conversationSortValue,
  formatBudget,
  formatDateTime,
  formatShortDate,
  nextSortState,
  rowsToCsv,
  sortRows,
  userUsageSortValue,
} from "#/components/features/admin-dashboard/usage-dashboard-utils";
import { I18nKey } from "#/i18n/declaration";

describe("formatShortDate", () => {
  // Date-only API strings parse as UTC midnight; labels must not shift
  // with the viewer's timezone (west of UTC, 2026-07-01 would read Jun 30).
  it("renders the UTC calendar date regardless of local timezone", () => {
    expect(formatShortDate("2026-07-01")).toBe("Jul 1");
    expect(formatShortDate("2026-06-23")).toBe("Jun 23");
    expect(formatShortDate("2026-12-31")).toBe("Dec 31");
  });

  it("renders UTC-midnight timestamps on their UTC day", () => {
    expect(formatShortDate("2026-07-01T00:00:00Z")).toBe("Jul 1");
  });
});

describe("formatDateTime", () => {
  const originalTimeZone = process.env.TZ;

  beforeAll(() => {
    process.env.TZ = "America/Los_Angeles";
  });

  afterAll(() => {
    if (originalTimeZone === undefined) {
      delete process.env.TZ;
    } else {
      process.env.TZ = originalTimeZone;
    }
  });

  it("converts timezone-less UTC timestamps to local time", () => {
    expect(formatDateTime("2026-06-16T12:00:00")).toBe("Jun 16, 2026, 5:00 AM");
  });

  it("preserves explicit timezone offsets", () => {
    expect(formatDateTime("2026-06-16T12:00:00+02:00")).toBe(
      "Jun 16, 2026, 3:00 AM",
    );
  });
});

describe("rowsToCsv", () => {
  it("joins headers and rows with commas and newlines", () => {
    const csv = rowsToCsv(
      ["date", "value"],
      [
        ["2026-07-01", 3],
        ["2026-07-02", 5],
      ],
    );
    expect(csv).toBe("date,value\n2026-07-01,3\n2026-07-02,5");
  });

  it("quotes and escapes fields containing commas, quotes, or newlines", () => {
    const csv = rowsToCsv(
      ["model_name", "note"],
      [["gpt-4, turbo", 'has "quotes"\nand newline']],
    );
    expect(csv).toBe(
      'model_name,note\n"gpt-4, turbo","has ""quotes""\nand newline"',
    );
  });

  it("returns just the header row when there are no data rows", () => {
    expect(rowsToCsv(["a", "b"], [])).toBe("a,b");
  });
});

describe("formatBudget", () => {
  it("labels a user whose budget override is disabled as Unlimited", () => {
    expect(formatBudget({ budget_is_disabled: true }, (key) => key)).toBe(
      I18nKey.SETTINGS$BUDGETS_UNLIMITED,
    );
  });
});

describe("buildExportFilename", () => {
  it("builds a timestamped csv filename with the given prefix", () => {
    const filename = buildExportFilename("model_usage");
    expect(filename).toMatch(/^model_usage_\d{8}_\d{6}\.csv$/);
  });
});

describe("sortRows", () => {
  const rows = [
    { id: "b", value: 2 },
    { id: "empty", value: null },
    { id: "a", value: 10 },
  ];

  it("sorts numbers in both directions and keeps empty values last", () => {
    expect(sortRows(rows, (row) => row.value, "asc").map((r) => r.id)).toEqual([
      "b",
      "a",
      "empty",
    ]);
    expect(sortRows(rows, (row) => row.value, "desc").map((r) => r.id)).toEqual(
      ["a", "b", "empty"],
    );
  });

  it("sorts text case-insensitively", () => {
    const names = [{ name: "bob" }, { name: "Alice" }, { name: "carol" }];
    expect(
      sortRows(names, (row) => row.name, "asc").map((r) => r.name),
    ).toEqual(["Alice", "bob", "carol"]);
  });

  it("does not mutate the input", () => {
    const input = [...rows];
    sortRows(input, (row) => row.value, "asc");
    expect(input).toEqual(rows);
  });
});

describe("nextSortState", () => {
  it("flips the order when the active column is clicked again", () => {
    expect(
      nextSortState({ sortBy: "spend", sortOrder: "desc" }, "spend"),
    ).toEqual({ sortBy: "spend", sortOrder: "asc" });
  });

  it("starts text columns A to Z and other columns high to low", () => {
    const current = { sortBy: "spend", sortOrder: "asc" as const };
    expect(nextSortState(current, "user_email").sortOrder).toBe("asc");
    expect(nextSortState(current, "total_tokens").sortOrder).toBe("desc");
  });
});

describe("conversationSortValue", () => {
  const row = {
    total_tokens: 10,
    accumulated_cost: 1,
    agent_kind: "acp",
    llm_model: "claude-sonnet",
    created_at: "2026-07-01T00:00:00Z",
    updated_at: "2026-07-01T02:00:00Z",
  };

  it("measures duration from start to last update", () => {
    expect(conversationSortValue(row, "duration")).toBe(2 * 60 * 60 * 1000);
  });

  it("sorts the agent column by its displayed label", () => {
    expect(conversationSortValue(row, "agent")).toBe("Claude");
  });

  it("falls back to the last update time", () => {
    expect(conversationSortValue(row, "unknown")).toBe(
      Date.parse("2026-07-01T02:00:00Z"),
    );
  });
});

describe("userUsageSortValue", () => {
  const user = {
    conversation_count: 0,
    spend_mtd: 0,
    spend_ytd: 0,
    spend_lifetime: 0,
  };

  it("ranks an unlimited budget above every limit", () => {
    expect(
      userUsageSortValue({ ...user, budget_is_disabled: true }, "budget"),
    ).toBe(Number.POSITIVE_INFINITY);
    expect(
      userUsageSortValue({ ...user, budget_monthly_limit: 50 }, "budget"),
    ).toBe(50);
  });
});
