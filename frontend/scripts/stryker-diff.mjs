import { execFileSync, spawnSync } from "node:child_process";
import { posix } from "node:path";
import config from "../stryker.config.mjs";

const base = process.argv[2] ?? "main";
const diff = execFileSync(
  "git",
  [
    "diff",
    "--relative",
    "--name-only",
    "-z",
    "--diff-filter=ACMRTUXB",
    "--end-of-options",
    `${base}...HEAD`,
    "--",
    "src/",
  ],
  { encoding: "utf8" },
);

// Share the full run's single include glob and its exclusions.
const [include, ...exclusions] = config.mutate;
const targets = diff
  .split("\0")
  .filter(
    (file) =>
      posix.matchesGlob(file, include) &&
      !exclusions.some((glob) => posix.matchesGlob(file, glob.slice(1))),
  );

if (!targets.length) {
  console.log(`No changed production files to mutate against ${base}.`);
} else {
  // --mutate parses a comma-separated list of globs, not literal Git paths.
  const unsafe = targets.find((file) => /[,:*?{}[\]()\\]/u.test(file));
  if (unsafe) throw new Error(`Unsafe mutation target: ${unsafe}`);

  const result = spawnSync(
    process.execPath,
    [
      "node_modules/@stryker-mutator/core/bin/stryker.js",
      "run",
      "--incremental",
      "--force",
      "--mutate",
      targets.join(","),
    ],
    { stdio: "inherit" },
  );
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
}
