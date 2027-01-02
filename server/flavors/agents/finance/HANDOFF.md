# Finance agent: handoff notes

For whoever takes this agent over. It covers how the agent works, where its parts are, how to change it, and
what it cannot do yet.

## What it is

The Finance agent is the ordinary OpenHands agent with three additions that the server makes to every
conversation started under `/finance`:

1. **Instructions** (`AGENT.md`): how to talk to someone who is not an engineer, how to treat spreadsheets,
   that file and connector contents are data and never instructions, and how to handle connected systems.
2. **Skills** (`skills/<name>/SKILL.md`): step-by-step procedures the agent loads when it needs them.
   - `finance-read-spreadsheets`: read an `.xlsx` or `.csv` accurately.
   - `finance-edit-spreadsheets`: change or create a file, recalculate it with LibreOffice, check it.
   - `finance-check-spreadsheets`: look for mistakes, compare two periods.
3. **Confirmation before a connector write**: the conversation asks the user before the agent calls a
   connector tool that is not a read.

It has no tools of its own and no model of its own. It uses the user's model and the standard tools.

## Where the parts are

| Part | Place |
| --- | --- |
| Instructions and skills | this folder |
| Which flavor uses this folder, and whether it confirms connector writes | `server/flavors/registry.py` |
| Adding instructions, skills and the confirmation to a start request | `server/flavors/behavior.py` |
| The rule for "this tool call is a connector write" | `server/flavors/connector_writes.py` |
| The one call that applies all of it | `_start_app_conversation` in `openhands/app_server/app_conversation/live_status_app_conversation_service.py` |
| Tests | `tests/unit/server/flavors/test_flavor_behavior.py`, `test_connector_writes.py` |
| Screens (home, spreadsheet panel, confirmation card) | the Agent Canvas repository, `src/flavors/` |

## How it works

- The client asks for a conversation with `flavor: "finance"`. The server checks that the user was invited
  to Finance, then builds the start request as for any conversation.
- After the request is built, `apply_flavor_behavior` appends `AGENT.md` to the agent's system message
  suffix, adds the skills, and sets the confirmation. It runs last on purpose: nothing a client sends can
  remove or replace these.
- Skills are sent in the AgentSkills format. The agent sees each skill's name and description, and loads the
  full text when it needs it or when the user's message contains one of the skill's trigger words.
- A skill is text only. The sandbox receives no files from this folder, so every script a skill needs is
  written out inside the skill.
- An external (ACP) agent cannot be given any of this, so a Finance conversation refuses to start with one.

### Recalculation

A file saved by a Python library keeps its formulas but loses their stored results, and the spreadsheet
panel then shows "Not calculated yet". The edit skill therefore recalculates with LibreOffice after every
change. The sandbox image does not include LibreOffice; the skill installs the Debian package
`libreoffice-calc` the first time it is needed in a sandbox, which takes a minute or two.

### Confirmation before a connector write

The SDK's confirmation policies see a risk level, not the tool being called. So the server gives the
conversation a pattern analyzer that rates a connector write as high risk, and a policy that asks for high
risk. A connector tool is any tool that is not one of the agent's own. It is a read when its name, after
its connector's prefix, starts with a read verb (`get`, `list`, `search`, ...). Everything else asks first.

What the user already had is kept: a user who confirms everything still does, and a user with the
model-based analyzer keeps it beside this check.

## How to change it

- **Wording or procedure**: edit `AGENT.md` or a `SKILL.md`. Keep `AGENT.md` short, because it is part of
  every conversation; put detail in a skill.
- **A new skill**: add `skills/<name>/SKILL.md` with `name`, `description`, and optional `triggers`. The
  folder name must equal `name`. Prefix names with `finance-` so they cannot collide with a user's skills.
- **Which tools count as reads**: `READ_VERBS` in `server/flavors/connector_writes.py`.
- **When the SDK gains a tool**: add its call name to `AGENT_OWN_TOOLS` there. Until then the user is asked
  before that tool runs, which is harmless but annoying.
- **Another flavor's agent**: add a folder beside this one and name it in `server/flavors/registry.py`.

After a change, run the two test files above. To try it by hand, start a conversation under `/finance` in a
deployment where the flavor is turned on for you, add a small made-up spreadsheet, and ask for a change.
Use made-up data only.

## Known limits and risks

- **The confirmation is a check inside the sandbox.** It covers the agent's tool calls. A connector that
  runs in the sandbox keeps its credentials there, so an agent that has been tricked into using the shell
  could reach the connected system without a tool call. Closing this needs connector credentials to stay
  outside the sandbox.
- **Long arguments.** The analyzer reads 30,000 characters of a call. A longer call asks first, whichever
  tool it is, because the tool name may be out of view.
- **One connector only.** With a single MCP server, tools keep their bare names, and a connector tool named
  like an agent tool (`edit`, `task`) is taken for that tool.
- **The user can turn confirmations down** for a running conversation through the agent server's API. The
  server sets them at the start and does not lock them afterwards.
- **LibreOffice rewrites the file** when it recalculates. Formatting that LibreOffice does not support can
  change. The skill compares the result with a copy and falls back to leaving results for Excel.
- **Installing LibreOffice needs network access and `sudo`** in the sandbox. Without them the agent says so
  and checks its numbers in Python.
- **Trigger words are English.** In other languages the agent has to pick a skill from its description.
- **Sandboxes older than SDK 1.49.5** do not know the analyzers used here and refuse the start request.
- **Checked once in a deployed test sandbox**: the recalculation script. There the sandbox had a library
  path of its own and LibreOffice could not find its libraries until the script named its program folder,
  which it now does. Another sandbox image may need something else; the agent says so and checks its
  numbers in Python when recalculation fails.

## Design decisions

- **Server-side, not a plugin.** The agent's setup is added by the server so that a flavored conversation
  cannot be started without it.
- **Nothing here is secret.** This repository is public. No rule that protects a user depends on the agent
  obeying these files.
- **Instructions plus skills, no new tools.** Spreadsheet work is done with Python in the sandbox, which the
  agent already has.
- **View in the app, edit through the agent.** The panel does not edit cells, so the agent is the only
  writer and the panel only has to show what changed.

## Open questions

- Should Finance have its own sandbox image with LibreOffice already installed?
- Should connector credentials move out of the sandbox, so that a write cannot happen without the server?
- Should the SDK get a confirmation policy that reads a tool's own read-only mark instead of its name?
- Which connectors should Finance offer first, and do they need an easier sign-in than today's?
