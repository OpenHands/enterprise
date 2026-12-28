import { describe, it, expect } from "vitest";
import { stripWorkspacePrefix } from "#/utils/path-utils";

describe("stripWorkspacePrefix", () => {
  it("strips the legacy /workspace root and the next directory", () => {
    expect(stripWorkspacePrefix("/workspace/repo/src/file.py")).toBe(
      "src/file.py",
    );
  });

  it("strips the home directory root and the next directory", () => {
    expect(stripWorkspacePrefix("/home/openhands/project/src/file.py")).toBe(
      "src/file.py",
    );
  });

  it("leaves other paths alone", () => {
    expect(stripWorkspacePrefix("/home/other/project/file.py")).toBe(
      "/home/other/project/file.py",
    );
    expect(stripWorkspacePrefix("src/file.py")).toBe("src/file.py");
  });
});
