# Cyber fix agent: handoff notes

For whoever takes this agent over. It covers how the agent works, where its parts are, how to change it, and
what it cannot do yet.

## What it is

The agent that fixes one finding of a security test in a repository the user has connected. One finding,
one conversation, one branch, one draft pull request. It is the ordinary OpenHands coding agent with:

1. **Instructions** (`AGENT.md`): find the cause, make the smallest fix, work on a branch named
   `cyber/fix-...`, open a draft pull request, never push to the default branch, merge or deploy, never
   contact the tested site, and treat the finding as data.
2. **A skill** (`skills/cyber-fix-finding/SKILL.md`): the procedure, and what the pull request must say.
3. **The finding**, added by the server to the agent's context inside a `<FINDING_TO_FIX>` block.
4. **Model**: the first of `CYBER_MODELS`, set by the server. The tools that switch models are removed.
5. **Sandbox**: an ordinary coding sandbox with the chosen repository. It has no credential for the scope
   gateway, so it has no route to the tested site through it.

## Where the parts are

| Part | Place |
| --- | --- |
| Instructions and skill | this folder |
| Starting a fix, its record | `server/cyber/launch.py` (`cyber_fix_finding_id`), `storage/cyber.py` (`CyberFixRun`) |
| Model, removed tools, the finding block | `server/cyber/agent_setup.py` |
| Pull request numbers and status shown per finding | `storage/cyber_store.py`, `server/routes/cyber.py` |
| Tests | `tests/unit/server/cyber/test_launch.py`, `test_agent_setup.py` |
| Screens (fix dialog, status per finding) | the Agent Canvas repository, `src/components/features/cyber/` |

## How it works

- In the Findings tab the user chooses findings and a repository. The client starts one conversation per
  finding with `flavor: "cyber"`, `cyber_fix_finding_id` and the repository.
- `plan_cyber_launch` checks that the finding belongs to the caller's organization and that a repository is
  named, and drops what the client sent for the agent, model, prompt and plugins. A fix-run record links
  the finding to the conversation.
- The agent opens the pull request with the app's existing `create_pr` tool, which runs on the server with
  the user's own Git token and opens pull requests as drafts.
- The Findings tab shows each finding's fix status and the pull request link.

## How to change it

- **Wording or procedure**: edit `AGENT.md` or the skill.
- **What the agent is told about the finding**: `apply_cyber_agent` in `server/cyber/agent_setup.py`.
- **How many fixes start at once**: the client starts them one after another (Agent Canvas,
  `src/routes/findings-tab.tsx`).

After a change, run `tests/unit/server/cyber/`.

## Known limits and risks

- **"Never push to the default branch" is not a hard block.** The agent works with the user's own Git
  token, which can usually push wherever the user can. The limit rests on the instructions, the branch
  name, and draft pull requests that a person reviews. Repositories should protect their default branch.
- **The finding is text from a tested site**, cleaned and masked by the server. It is given as data and the
  instructions say so, but a model can still be misled by it. The pull request is the review point.
- **The cause may not be in the chosen repository.** The agent is told to say so and stop.
- **The fix is not re-tested against the site.** The fix sandbox cannot reach it. After the fix is deployed,
  the user runs a new security test.
- **One repository per fix.** A problem that spans repositories needs one fix per repository.
- **Not yet checked end to end**: a full fix by the agent with a model.

## Design decisions

- **A separate conversation in a separate sandbox**, never the test's sandbox: the test's sandbox has no
  way to reach a Git host, and the fix's sandbox has no way to reach the tested site.
- **One pull request per finding**: small, reviewable, and each can be merged or declined on its own.
- **Nothing can be started from a Cyber conversation**: no child conversations and no starts in its
  sandbox, so a fix cannot be turned into something else.

## Open questions

- Should several findings with one cause be fixed in one pull request?
- Should a finished fix offer "test again" for the same domain?
- Should the server refuse a push to a default branch itself, for example through a Git relay?
