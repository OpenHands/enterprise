// @ts-check

/** @satisfies {import("@stryker-mutator/api/core").PartialStrykerOptions} */
const config = {
  testRunner: "vitest",
  vitest: { configFile: "vite.config.ts", related: true },
  coverageAnalysis: "perTest",
  mutate: [
    "src/**/*.{ts,tsx}",
    "!src/**/*.{test,spec,d,gen,generated,mock,fixture,stories}.{ts,tsx}",
    "!src/**/{test,tests,__tests__,fixtures,__fixtures__,mocks,__mocks__,snapshots,__snapshots__}/**",
    "!src/**/{generated,__generated__,build,dist,vendor,migrations}/**",
    "!src/i18n/declaration.ts",
  ],
  ignorePatterns: ["/build", "/coverage", "/public/canvas"],
};

export default config;
