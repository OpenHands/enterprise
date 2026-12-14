# Agent Canvas Apps: allowed sources

From this release, Agent Canvas Apps load only from repositories listed in
`CANVAS_APPS_ALLOWED_SOURCES`. Without the variable, the only allowed
repository is `github.com/OpenHands/extensions`.

## What changes on upgrade

- A Super Admin can install an App only from a listed repository, at a branch
  or tag. A full commit SHA is refused.
- The install also checks the repository it actually fetched. A GitHub
  Enterprise Server connection fetches `github:owner/repo` from that server, so
  such an install is refused unless the server's repository is listed too.
- **Apps already approved from an unlisted repository stop loading.** Their
  bundle answers 403. Their stored data is kept, and they load again, without
  reinstalling, once their repository is listed.

## Setting the list

The value is a comma-separated list of repositories. Each entry takes any
spelling an install takes, compared without case, and allows every path,
branch and tag in that repository:

```text
CANVAS_APPS_ALLOWED_SOURCES=github.com/OpenHands/extensions,github:acme/canvas-apps,https://ghes.acme.example/tools/apps.git
```

An empty value allows no repository. Set the variable in the server's
environment; with the Helm chart, under `env:`.

For a self-hosted Bitbucket repository, list its clone URL
(`https://bitbucket.acme.example/scm/key/repo.git`) and install from that same
URL: an install from the browser URL is fetched from the clone URL, which
counts as another repository.
