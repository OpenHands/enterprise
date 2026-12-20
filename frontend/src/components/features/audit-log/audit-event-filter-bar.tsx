import React from "react";
import { useTranslation } from "react-i18next";
import { X } from "lucide-react";
import { ACTION_LABELS } from "#/components/features/audit-log/audit-event-list";
import { SuperAdminSearchField } from "#/components/features/super-admin/super-admin-search-field";
import {
  AuditFilterParam,
  useAuditEventFilters,
} from "#/hooks/use-audit-event-filters";
import { useDebounce } from "#/hooks/use-debounce";
import { I18nKey } from "#/i18n/declaration";
import { Dropdown } from "#/ui/dropdown/dropdown";
import { DropdownOption } from "#/ui/dropdown/types";
import {
  formControlFieldClassName,
  formControlFilterTriggerClassName,
} from "#/utils/form-control-classes";
import { cn } from "#/utils/utils";

const CATEGORY_LABELS: Record<string, I18nKey> = {
  secret: I18nKey.AUDIT_LOG$CATEGORY_SECRET,
  member: I18nKey.AUDIT_LOG$CATEGORY_MEMBER,
  organization: I18nKey.AUDIT_LOG$CATEGORY_ORGANIZATION,
  api_key: I18nKey.AUDIT_LOG$CATEGORY_API_KEY,
  service_account: I18nKey.AUDIT_LOG$CATEGORY_SERVICE_ACCOUNT,
  budget: I18nKey.AUDIT_LOG$CATEGORY_BUDGET,
  auth: I18nKey.AUDIT_LOG$CATEGORY_AUTH,
  proxy: I18nKey.AUDIT_LOG$CATEGORY_PROXY,
  instance: I18nKey.AUDIT_LOG$CATEGORY_INSTANCE,
  user: I18nKey.AUDIT_LOG$CATEGORY_USER,
  auth_provider: I18nKey.AUDIT_LOG$CATEGORY_AUTH_PROVIDER,
  feature_flag: I18nKey.AUDIT_LOG$CATEGORY_FEATURE_FLAG,
  sandbox_spec: I18nKey.AUDIT_LOG$CATEGORY_SANDBOX_SPEC,
  model: I18nKey.AUDIT_LOG$CATEGORY_MODEL,
  integration: I18nKey.AUDIT_LOG$CATEGORY_INTEGRATION,
  audit_log: I18nKey.AUDIT_LOG$CATEGORY_AUDIT_LOG,
  automation: I18nKey.AUDIT_LOG$CATEGORY_AUTOMATION,
  external_agent: I18nKey.AUDIT_LOG$CATEGORY_EXTERNAL_AGENT,
};

const OUTCOME_LABELS: Record<string, I18nKey> = {
  success: I18nKey.AUDIT_LOG$OUTCOME_SUCCESS,
  failure: I18nKey.AUDIT_LOG$OUTCOME_FAILURE,
  denied: I18nKey.AUDIT_LOG$OUTCOME_DENIED,
};

/**
 * A filter that is typed: the text shows at once and reaches the URL when
 * typing pauses. The URL changes only after the route has loaded again, too
 * late for an input to take its value from it.
 */
function useTypedFilter(name: AuditFilterParam) {
  const { params, setFilters } = useAuditEventFilters();
  const urlValue = params.get(name) ?? "";
  const [text, setText] = React.useState(urlValue);
  const debouncedText = useDebounce(text.trim(), 300);
  // What this field last sent to the URL or took from it.
  const synced = React.useRef(urlValue);

  // The URL changed elsewhere, such as by Clear: show its value.
  React.useEffect(() => {
    if (urlValue !== synced.current) {
      synced.current = urlValue;
      setText(urlValue);
    }
  }, [urlValue]);

  React.useEffect(() => {
    if (debouncedText === text.trim() && debouncedText !== synced.current) {
      synced.current = debouncedText;
      setFilters({ [name]: debouncedText || null });
    }
  }, [debouncedText, text, name, setFilters]);

  return [text, setText] as const;
}

function DateFilter({ name, label }: { name: "from" | "to"; label: string }) {
  const [day, setDay] = useTypedFilter(name);

  return (
    <label className="flex items-center gap-2 text-xs text-muted">
      {label}
      <input
        type="date"
        data-testid={`audit-log-filter-${name}`}
        value={day}
        // Keeps the year to four digits, which is all the API reads.
        max="9999-12-31"
        onChange={(event) => setDay(event.target.value)}
        className={cn(formControlFieldClassName, "w-36")}
      />
    </label>
  );
}

function DropdownFilter({
  name,
  placeholder,
  options,
  onSearchChange,
}: {
  name: AuditFilterParam;
  placeholder: string;
  options: DropdownOption[];
  onSearchChange?: (term: string) => void;
}) {
  const { params, setFilters } = useAuditEventFilters();
  const value = params.get(name);

  return (
    <div className="w-48">
      <Dropdown
        // The dropdown keeps its own selection: start it again when the URL
        // changes, such as by Clear.
        key={value}
        testId={`audit-log-filter-${name}`}
        clearable
        placeholder={placeholder}
        menuMinWidth={260}
        options={options}
        // A value from a link that is not among the options shows as it is.
        defaultValue={
          value
            ? (options.find((option) => option.value === value) ?? {
                value,
                label: value,
              })
            : undefined
        }
        onSearchChange={onSearchChange}
        onChange={(option) => setFilters({ [name]: option?.value ?? null })}
      />
    </div>
  );
}

interface AuditEventFilterBarProps {
  /** The email addresses the Actor filter offers. */
  actorEmails: string[];
  /** The text typed into the Actor filter, to look addresses up by. */
  onActorSearchChange: (term: string) => void;
}

/** The filters of an Audit Log page. Each one narrows the list. */
export function AuditEventFilterBar({
  actorEmails,
  onActorSearchChange,
}: AuditEventFilterBarProps) {
  const { t } = useTranslation();
  const { params, hasFilters, setFilters, clearFilters } =
    useAuditEventFilters();
  const [search, setSearch] = useTypedFilter("search");

  const labelled = (labels: Record<string, I18nKey>) =>
    Object.entries(labels).map(([value, label]) => ({
      value,
      label: t(label),
    }));
  // A link such as "View history" names one target. It has no control here.
  const target =
    params.get("secret_history") ??
    params.get("target_id") ??
    params.get("target_type");

  return (
    <div
      data-testid="audit-log-filters"
      className="flex flex-wrap items-center gap-2"
    >
      <DateFilter name="from" label={t(I18nKey.AUDIT_LOG$FILTER_FROM)} />
      <DateFilter name="to" label={t(I18nKey.AUDIT_LOG$FILTER_TO)} />
      <DropdownFilter
        name="category"
        placeholder={t(I18nKey.AUDIT_LOG$FILTER_CATEGORY)}
        options={labelled(CATEGORY_LABELS)}
      />
      <DropdownFilter
        name="action"
        placeholder={t(I18nKey.AUDIT_LOG$COLUMN_ACTION)}
        options={labelled(ACTION_LABELS).sort((a, b) =>
          a.label.localeCompare(b.label),
        )}
      />
      <DropdownFilter
        name="actor_email"
        placeholder={t(I18nKey.AUDIT_LOG$COLUMN_ACTOR)}
        options={actorEmails.map((email) => ({ value: email, label: email }))}
        onSearchChange={onActorSearchChange}
      />
      <DropdownFilter
        name="outcome"
        placeholder={t(I18nKey.AUDIT_LOG$OUTCOME)}
        options={labelled(OUTCOME_LABELS)}
      />
      <SuperAdminSearchField
        testId="audit-log-filter-search"
        value={search}
        placeholder={t(I18nKey.AUDIT_LOG$FILTER_SEARCH)}
        onChange={setSearch}
        className="min-w-48 flex-1"
      />
      {target && (
        <button
          type="button"
          data-testid="audit-log-filter-target"
          onClick={() =>
            setFilters({
              target_type: null,
              target_id: null,
              secret_history: null,
            })
          }
          className={cn(formControlFilterTriggerClassName, "max-w-64")}
        >
          <span className="truncate">
            {t(I18nKey.AUDIT_LOG$FILTER_TARGET, { target })}
          </span>
          <X className="size-4 shrink-0" aria-hidden />
        </button>
      )}
      {hasFilters && (
        <button
          type="button"
          data-testid="audit-log-filters-clear"
          onClick={clearFilters}
          className="cursor-pointer px-1 text-sm text-muted underline hover:text-white"
        >
          {t(I18nKey.AUDIT_LOG$FILTER_CLEAR)}
        </button>
      )}
    </div>
  );
}
