import { describe, expect, it } from "vitest";
import {
  EMPTY_SANDBOX_SPEC_FORM,
  buildSandboxSpecPayload,
  summarizeResources,
  toFormState,
  validateSandboxSpecForm,
} from "#/components/features/super-admin/sandbox-spec-form";
import { CONFIGMAP_RUNTIME, LARGE_RUNTIME } from "./sandbox-spec-fixtures";

const valid = { ...EMPTY_SANDBOX_SPEC_FORM, name: "big", image: "img:1" };

describe("sandbox spec form", () => {
  it("round-trips an existing runtime through the form", () => {
    const { name, source, is_private: isPrivate, ...fields } = LARGE_RUNTIME;

    expect(buildSandboxSpecPayload(toFormState(LARGE_RUNTIME))).toEqual(fields);
    expect([name, source, isPrivate]).toEqual(["large", "db", true]);
  });

  it("omits empty optional values from the payload", () => {
    expect(buildSandboxSpecPayload(valid)).toEqual({
      image: "img:1",
      working_dir: "/home/openhands/workspace",
      command: [],
      args: [],
      environment: {},
      resources: null,
      idle_seconds: null,
      persistent_storage_size: null,
      count: null,
      run_as_user: null,
      run_as_group: null,
      fs_group: null,
      fuse_s3_mount: null,
    });
  });

  it("splits environment lines on the first equals sign and ignores blank lines", () => {
    const payload = buildSandboxSpecPayload({
      ...valid,
      environment: "A=1\n\n  B = x=y \nC=",
    });

    expect(payload.environment).toEqual({ A: "1", B: " x=y", C: "" });
  });

  it("sends only the resource sections that have values", () => {
    const payload = buildSandboxSpecPayload({ ...valid, memoryLimit: " 4Gi " });

    expect(payload.resources).toEqual({
      requests: null,
      limits: { memory: "4Gi" },
    });
  });

  it("accepts a complete new runtime", () => {
    expect(validateSandboxSpecForm(valid, { isNew: true })).toEqual({});
  });

  it.each([
    [{ name: "" }, "name", "required"],
    [{ name: "bad name" }, "name", "invalid"],
    [{ name: "-lead" }, "name", "invalid"],
    [{ image: " " }, "image", "required"],
    [{ workingDir: "" }, "workingDir", "required"],
    [{ idleSeconds: "0" }, "idleSeconds", "integer"],
    [{ idleSeconds: "1.5" }, "idleSeconds", "integer"],
    [{ count: "-1" }, "count", "integer"],
    [{ runAsUser: "abc" }, "runAsUser", "integer"],
  ])("rejects %j", (override, field, kind) => {
    const errors = validateSandboxSpecForm(
      { ...valid, ...override },
      { isNew: true },
    );

    expect(errors[field as keyof typeof errors]).toBe(kind);
  });

  it("accepts zero warm instances", () => {
    expect(
      validateSandboxSpecForm({ ...valid, count: "0" }, { isNew: true }),
    ).toEqual({});
  });

  it("does not validate the name of an existing runtime", () => {
    expect(
      validateSandboxSpecForm({ ...valid, name: "" }, { isNew: false }),
    ).toEqual({});
  });

  it("points at the first malformed environment line", () => {
    const errors = validateSandboxSpecForm(
      { ...valid, environment: "A=1\n\nnot-a-pair\n=x" },
      { isNew: true },
    );

    expect(errors).toEqual({ environment: "invalid", environmentLine: 3 });
  });

  it("summarizes limits, falling back to requests", () => {
    expect(summarizeResources(LARGE_RUNTIME)).toBe("2 · 4Gi");
    expect(
      summarizeResources({
        ...LARGE_RUNTIME,
        resources: { requests: { cpu: "1" }, limits: { memory: "4Gi" } },
      }),
    ).toBe("1 · 4Gi");
    expect(summarizeResources(CONFIGMAP_RUNTIME)).toBe("");
  });
  describe("egress groups (PRD-224)", () => {
    it("round-trips a grouped spec", () => {
      const grouped = {
        ...LARGE_RUNTIME,
        count: 0,
        egress_group: "restricted",
      };
      const form = toFormState(grouped);

      expect(form.egressGroup).toBe("restricted");
      expect(buildSandboxSpecPayload(form).egress_group).toBe("restricted");
    });

    it("sends no egress group for an ungrouped spec", () => {
      expect(toFormState(LARGE_RUNTIME).egressGroup).toBe("");
      expect(buildSandboxSpecPayload(valid).egress_group).toBeUndefined();
    });

    it("accepts a grouped spec with no warm instances", () => {
      expect(
        validateSandboxSpecForm(
          { ...valid, egressGroup: "restricted", count: "0" },
          { isNew: true },
        ),
      ).toEqual({});
      expect(
        validateSandboxSpecForm(
          { ...valid, egressGroup: "restricted" },
          { isNew: true },
        ),
      ).toEqual({});
    });

    it("refuses warm instances for a grouped spec", () => {
      expect(
        validateSandboxSpecForm(
          { ...valid, egressGroup: "restricted", count: "2" },
          { isNew: true },
        ),
      ).toEqual({ egressGroup: "warm" });
    });

    it("refuses a fuse mount for a grouped spec", () => {
      expect(
        validateSandboxSpecForm(
          { ...valid, egressGroup: "restricted", fuseS3Mount: true },
          { isNew: true },
        ),
      ).toEqual({ egressGroup: "fuse" });
    });

    it("leaves ungrouped specs with warm instances alone", () => {
      expect(
        validateSandboxSpecForm({ ...valid, count: "2" }, { isNew: true }),
      ).toEqual({});
    });
  });
});
