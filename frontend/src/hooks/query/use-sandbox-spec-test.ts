import { useEffect } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import type { AxiosError } from "axios";
import { sandboxSpecsService } from "#/api/sandbox-specs-service/sandbox-specs-service.api";
import type { SandboxSpecTest } from "#/api/sandbox-specs-service/sandbox-specs.types";
import { retrieveAxiosErrorMessage } from "#/utils/retrieve-axios-error-message";

const POLL_INTERVAL_MS = 3000;

const STARTING: SandboxSpecTest = {
  status: "starting",
  reason: null,
  detail: null,
};

/** A request failed, so the runtime never reported how the test went. */
const requestFailed = (error: AxiosError): SandboxSpecTest => ({
  status: "failed",
  reason: "unknown",
  detail: retrieveAxiosErrorMessage(error),
});

/**
 * Tests a saved sandbox spec by starting a sandbox from it. `result` follows
 * the test until it passes or fails. The sandbox is stopped when the test ends,
 * when another test replaces it, and when the page that started it goes away.
 */
export const useSandboxSpecTest = (name: string | undefined) => {
  const start = useMutation({
    mutationFn: (specName: string) =>
      sandboxSpecsService.startSandboxSpecTest(specName),
    meta: { disableToast: true },
  });
  const { mutate: stop } = useMutation({
    mutationFn: (params: { name: string; id: string }) =>
      sandboxSpecsService.stopSandboxSpecTest(params),
    meta: { disableToast: true },
  });

  // The page can move on to another spec, which this test is not about.
  const isForThisSpec = name !== undefined && start.variables === name;
  const id = isForThisSpec ? start.data : undefined;

  const poll = useQuery({
    queryKey: ["super-admin", "sandbox-spec-test", name, id],
    queryFn: () => sandboxSpecsService.getSandboxSpecTest(name!, id!),
    enabled: !!id,
    refetchInterval: (query) =>
      !query.state.error && query.state.data?.status === "starting"
        ? POLL_INTERVAL_MS
        : false,
    // A hidden tab still has a sandbox to stop once its test ends.
    refetchIntervalInBackground: true,
    // A finished test is stopped, so asking again would not repeat its result.
    staleTime: Infinity,
    retry: false,
    meta: { disableToast: true },
  });

  let result: SandboxSpecTest | null = null;
  if (isForThisSpec) {
    if (start.isError) {
      result = requestFailed(start.error);
    } else if (poll.isError) {
      result = requestFailed(poll.error);
    } else {
      result = poll.data ?? STARTING;
    }
  }
  const isRunning = result?.status === "starting";

  useEffect(() => {
    if (!name || !id || !isRunning) {
      return undefined;
    }
    return () => stop({ name, id });
  }, [name, id, isRunning]);

  return { start: start.mutate, isRunning, result };
};
