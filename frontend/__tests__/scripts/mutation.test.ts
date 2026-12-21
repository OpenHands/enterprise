import { execFileSync, spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { devNull, tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { expect, it, onTestFinished } from "vitest";

function repository() {
  const root = mkdtempSync(join(tmpdir(), "mutation-diff-"));
  onTestFinished(() => rmSync(root, { recursive: true, force: true }));
  const cwd = join(root, "frontend");
  // Do not inherit the outer repository's Git index, global hooks or excludes.
  const env = {
    ...Object.fromEntries(
      Object.entries(process.env).filter(([key]) => !key.startsWith("GIT_")),
    ),
    GIT_CONFIG_GLOBAL: devNull,
    GIT_CONFIG_NOSYSTEM: "1",
  };
  const write = (path: string, contents = path) => {
    const file = join(cwd, path);
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, contents);
  };
  // Record the actual CLI arguments without starting a nested mutation run.
  write(
    "node_modules/@stryker-mutator/core/bin/stryker.js",
    "console.log(JSON.stringify(process.argv.slice(2))); process.exitCode = 7;",
  );
  const git = (...args: string[]) =>
    execFileSync("git", args, { cwd: root, env });
  git("init", "-q", "-b", "main");
  git("config", "user.email", "test@example.com");
  git("config", "user.name", "Test");
  const commit = () => {
    git("add", "-A", "--", ".", ":!frontend/node_modules");
    git("commit", "--no-gpg-sign", "-qm", "fixture");
  };
  write("src/old.ts");
  commit();
  git("switch", "-qc", "feature");
  const run = (...args: string[]) =>
    spawnSync(
      process.execPath,
      [resolve("scripts/stryker-diff.mjs"), ...args],
      {
        cwd,
        env,
        encoding: "utf8",
      },
    );
  return { write, git, commit, run };
}

it("mutates only committed production changes relative to frontend and returns Stryker's status", () => {
  const { write, git, commit, run } = repository();
  git("rm", "-q", "frontend/src/old.ts");
  write("src/logic.ts");
  write("src/routes/with space.tsx");
  write("../openhands-ui/src/other.ts");
  write("../src/other.ts");
  commit();
  write("src/untracked.ts");

  const result = run();
  expect(result.status).toBe(7);
  expect(JSON.parse(result.stdout)).toEqual([
    "run",
    "--incremental",
    "--force",
    "--mutate",
    "src/logic.ts,src/routes/with space.tsx",
  ]);
});

it("skips Stryker when the selected base differs only by excluded files", () => {
  const { write, commit, run } = repository();
  write("src/feature.ts");
  commit();
  [
    "src/feature.test.ts",
    "src/feature.spec.tsx",
    "src/sub/__tests__/helper.ts",
    "src/types.d.ts",
    "src/i18n/declaration.ts",
    "src/api.gen.ts",
    "src/api.generated.tsx",
    "src/generated/output.ts",
    "src/mocks/node.ts",
    "src/nested/__mocks__/api.ts",
    "src/nested/fixtures/demo.tsx",
    "src/__snapshots__/view.ts",
    "src/build/output.ts",
    "src/migrations/update.ts",
    "src/other.js",
    "build/output.ts",
  ].forEach((path) => write(path));
  commit();
  const result = run("HEAD~1");
  expect(result.status).toBe(0);
  expect(result.stdout).toContain("No changed production files");
});

it("reports an unknown base instead of treating it as an empty diff", () => {
  const result = repository().run("missing-base");
  expect(result.status).toBe(1);
  expect(result.stderr).toContain("missing-base");
});

it.each(["src/a,b.ts", "src/file[12].tsx"])(
  "refuses to interpret the filename %s as multiple targets or a glob",
  (path) => {
    const { write, commit, run } = repository();
    write(path);
    commit();
    const result = run();
    expect(result.status).toBe(1);
    expect(result.stderr).toContain(path);
  },
);
