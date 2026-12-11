# Buildathon evidence, 11 December 2026

Dedicated branch `buildathon/readiness-dec11` started at `ab62ec6`. Deadline 15:30 UTC. Competition PDF pages 18–20 define priorities, runtime constraints and the reporting format. The 100-point scale in the owner brief is internal.

| Evidence | Observed result |
| --- | --- |
| First checkout regression, .venv/bin/pytest -ra | 875 passed, 8 failed, 1 skipped, 41.76 s. Included CLI, retry, commit, search and dashboard checks. |
| Focused rerun through uv run --frozen pytest | Untracked failing-test gate passed. Search fixture still failed because its explicit subprocess PATH is /usr/bin:/bin. |
| Real CLI slugify preflight | Run 20261211-183901-add-a-python-3b87. Local qwen3.5:4b returned HTTP 500 loading its multimodal projection. Stopped in 0.640 s; no generated commit, no tests executed. |
| Authentic run trail | status.md, status.log, events.jsonl, state.json, report.json and summary.md created. Preflight made a request; report counted zero role calls and zero tokens. |
| Previous Ubuntu slugify and Todo | No original run directories in this checkout or the usual Mac factory home. Historical failure causes remain unverified. |
| Runtime configuration | No active factory.yaml at checkout. Backup names Groq and NVIDIA endpoints. Endpoint billing and organizer authorization cannot be inferred from configured prices. |
| Claude engineering | Authenticated Desktop Code session attached to the dedicated branch. Bundled standalone CLI reports logged out. |

## Priority issues

- Critical: end-to-end functionality and hidden-test pass rates on real generated software require independent evidence.
- High: empty acceptance results, false completion, absent independent gates and repair need explicit tests at the public entry point.
- High: competition-day provider and Coditas standards require organizer materials. Potato and Sunset are named in the PDF; detailed standards have not been supplied.
- Medium: frontend needs a supported Node runtime; installed default is 20.10.0 while Vite requires 20.19+ or 22.12+.
- Low: legacy instructions reference an absent v1-saturday tag and unimplemented setup-repo and eval commands.

## Scoring

An unexecuted acceptance or hidden suite has an undefined pass rate. CLI preflight and deterministic fixture tests do not establish a live generated application pass. Keep the 90-point threshold unverified until independent end-to-end results support it.

## Verified improvements and runner environment

- Local commit 90aff48 rejects missing test, build and lint commands when the plan names them; a parsed suite with no executed test now fails a mandatory test check. An independent run of tests/test_gate_task_check.py passed all eight cases in 16.14 seconds. The deterministic full-run control verifies an unchecked task cannot merge. A separate real-model benchmark is required for functional credit.
- Built the dashboard using Node 22.24.0 and locked optional dependencies. Headless Chrome loaded the failed run at desktop 1280×800 and mobile 390×844, and showed its real preflight error, zero tests and zero commits. These are factory-dashboard checks only.
- Linux is the primary operating target. No native Linux execution was verified on this Mac. Linux-specific setup and preflight are in RUNBOOK.md.

### First dashboard-launched generation attempt

At 13:17 UTC Chrome submitted the slugify requirement and a tiny Python repo with an existing calculator regression through the dashboard New run form. HTTP 200 returned launch 92a3127c0870 and navigated to run 20261211-184720-add-a-python-b387. The local qwen2.5-coder:3b model passed provider and repository preflight. Mapping stopped after 15 calls and 42.86 seconds (28,213 input and 472 output tokens, zero provider charges). The model repeatedly wrote fenced JSON read_file requests as assistant text. The native engine required structured tool calls, nudged it, and honored the step bound. No generated files or commits reached the run branch; acceptance, hidden tests, build and deployment were never reached. This run gives a concrete cause for this attempt; it does not establish the cause of the earlier Ubuntu failures.
