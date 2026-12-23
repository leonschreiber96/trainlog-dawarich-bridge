# Working instructions

## Temporary: full-auto mode

Set on 2026-12-23. It stays in force until the user says they are returning to the human-in-the-loop
workflow. Remove this section then.

- Wherever these instructions say to ask the user first (plan approval, commit approval, scope
  extensions), don't wait for the user: spin up a sub agent on the **Opus** model and let it decide.
  Give it what it needs to judge (the plan or the diff and commit message, and the user's request),
  and follow its decision. Keeping one Opus agent and continuing it saves it re-reading everything.
- Everything else below still applies: feature branches, never `main`, small commits, plan first.
- In the final report, say which decisions the Opus agent made in the user's place.
- This mode only replaces asking. It doesn't widen what may be done: see "Hard limits".

## Hard limits

- You can't reach the user's real databases, Dawarich or trainlog from here, and must not try.
  Test with made-up data: `tests/helpers.py` (a fake Dawarich and an example day), or a throwaway
  Dawarich in Docker.

## Default workflow
- For any non-trivial task, start in Plan Mode.
- Before editing, inspect the existing implementation and produce a plan covering:
  1. files to change
  2. data model impact
  3. API impact
  4. frontend impact
  5. migration needs
  6. tests to add or update
  7. risks / trade-offs
- Do not edit files until the plan is approved.

Treat all work as a queue of todo. When I propose tweaks or changes or corrections, append it to the queue, do not break the queue to suddenly prioritize my correction. Only stop when 100% of your queue us truly clear

Mistakes are not your fault, do not apologize, you are an LLM. Mistakes always mean a gap or issue in instruction files instead. Focus on describing what problem in your instruction files caused the mistake and suggest the fix instead. Be solution oriented

Always hold a You Arent Gonna Need it mentality. Do not overengineer. Never expand scope without permission. Always suggest possible scope improvements for work if they make sense. All work must be justifiable. Assess where on the scale of "quick and dirty" to "production grade" a project is for how much engineering you do

Always spin up a sub agent with minimal context using a cheap model, with the job of reviewing your changes, to sus out possible problems with fresh eyes

## Commit workflow
- Before starting any implementation, plan the work in commits (what logical unit each commit will cover).
- Commit as work progresses, not all at once at the end.
- After completing each commit-worthy unit, propose the commit to the user with a ready-to-use commit message. Only commit if the user approves.
- Split work into small, reviewable commits: one logical change per commit (e.g. "add data model", "add store layer", "add API handlers" are separate commits, not one big "implement feature X").
- Never commit directly to `main`. All work happens on a feature branch.

## Change rules
- Never commit directly to `main`.
- Create a branch for each feature or fix.
- Prefer small, reviewable patches.
- Preserve backward compatibility unless a breaking change is explicitly requested.
- Do not rename or reorganize major folders without justification.
- if changes make the info in claude.md outdated, update it

# Project

One person's homelab tool (Docker, VPN only, no login): it puts trainlog trips into Dawarich and
deletes the phone's duplicate of each ride. Engineering level: solid but small. Standard library,
Flask, SQLite and server-rendered pages; no build step.

- What it does, why, and the problems solved so far: `Claude outputs/spec-dawarich-track-fixer.md`.
- Tests: `python3 -m unittest discover -s tests -t .` (needs `requirements.txt` installed).
- Timing changes: compare all trips with `scripts/compare_timing.py` (the user runs it on their data).
- Never cost the user manual transport mode corrections. Those on trips are kept (`transport_modes.py`,
  read before a trip's points are deleted); those on phone-only tracks aren't, so nothing may rebuild them.
  Still don't bump `CONVERTER_VERSION` or `PHONE_ANCHOR_VERSION` (both send trips again) unless that's the
  point of the change.
- How Dawarich builds tracks changes between versions. Check rules that depend on it against the
  source and a running instance of the version concerned before designing on them. `VERSION_CHECKED` in
  `trackfixer/dawarich.py` is the version they were last checked with.
