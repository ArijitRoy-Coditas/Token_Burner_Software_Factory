# Software Factory

Ticket in, tested and committed code out, with no person touching the code in between. Built for the Coditas AI FwD Buildathon (Saturday 12 December 2026).

## The idea in one picture

```
ticket → map the code → spec + acceptance criteria → hidden tests (Tester, in parallel)
                                     ↓
                          plan small tasks (with a contract first)
                                     ↓
             for each task: Builder → code checks → Reviewer → merge   (failures loop back)
                                     ↓
                    final gate: all tests + hidden tests + UI screenshots + secret scan
                                     ↓
                     commit, PR, CI, summary — status report every 3 minutes
```

## Documents (read in this order)

| File | What it is |
| --- | --- |
| `REQUIREMENTS.md` | What the factory must do, with acceptance criteria and how each judging criterion is covered |
| `SPEC.md` | How it is built: stations, file contracts, config, tools and permissions, gates, safety, GitHub |
| `ROLE_PROMPTS.md` | What each agent (Mapper, Analyst, Tester, Planner, Builder, Reviewer, Fixer) is told |
| `BUILD_PLAN.md` | Milestone order, schedule, and the prompt to give Claude Code for each milestone |
| `CLAUDE.md` | Rules for the coding agent that builds this repo |
| `RUNBOOK.md` | What to do on Saturday |

Coditas standards (Potato login, Sunset UI) live as standards packs in `standards/`, written by Claude Code from the official docs (BUILD_PLAN M12).

## Getting started

1. Create an empty private GitHub repo, add these files, push.
2. Open the repo in Claude Code (desktop app or CLI).
3. Follow `BUILD_PLAN.md` from the "Setup (before M0)" section, one milestone per session.
