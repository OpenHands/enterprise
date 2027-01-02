---
name: cyber-fix-finding
description: How to fix one security finding in a repository and hand it over as a draft pull request - find the cause, make the smallest fix, branch, commit, draft pull request, what to write in it.
triggers:
  - fix
  - pull request
---

# Fix one finding

## Find the cause

- Search the repository for what the finding names: the path, the header, the cookie, the file. Look at web server and framework configuration as well as code.
- If the problem comes from a hosting or DNS setting that is not in the repository, stop and explain where it has to be changed.

## Make the change

- Fix the cause, not the symptom. Blocking one path while the file stays in the public folder is not a fix.
- Keep the change small: only what this finding needs. No refactoring, no formatting of untouched code.
- If the repository has tests or a linter, run them. Add a test when the repository tests this kind of thing.

## Hand it over

```bash
git checkout -b cyber/fix-<short-name>
git add <the files you changed>
git commit -m "<what was fixed, in one line>"
git push -u origin cyber/fix-<short-name>
```

Open the pull request as a **draft**. In its description write:

1. **What was wrong**, in two sentences, without any secret value.
2. **What this changes**, file by file.
3. **How to check it**, as steps a reviewer can follow after deploying to a test environment.
4. **What still has to be done by a person**, if anything: replacing a secret that was exposed, a setting outside the repository.

Never push to the default branch, never merge, and never mark the pull request as ready.
