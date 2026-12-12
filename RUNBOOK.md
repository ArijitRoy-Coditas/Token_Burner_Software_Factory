# Saturday Runbook

Hands-off rule: after the problem is revealed, nobody edits code. We may only start, watch, stop, restart (`--resume`), answer the factory's questions and pass on the organisers' change request. Every one of these is a human input; the factory reports each one (status posts, `summary.md`).

## Morning (before the reveal)

1. `git pull` the factory repo at tag `v1-saturday`. `uv sync`.
2. Put the organisers' model keys in `~/.config/factory/secrets.env` (outside the repo and the factory home; `chmod 600`) and load them into your shell: `set -a; source ~/.config/factory/secrets.env; set +a`.
3. Edit `factory.yaml`:
   - `providers`: base URLs, `requests_per_minute` and `max_concurrent` from the organisers' limits.
   - `models`: the model ids offered. If only one, define one model and delete the `roles` overrides.
   - `limits.max_parallel_agents`: 1 unless the rate limit is generous and the eval showed parallel helps.
   - `github`: enable only if the codebase is on GitHub; put the tokens in `~/.config/factory/secrets.env`.
   - `status.report_url`: the organisers' central progress URL. If their protocol differs from our JSON (SPEC §14), adapt `status_payload` in `factory/reporting/status.py` before the reveal.
4. Get the codebase: `factory setup-repo <url>` (GitHub; then open the fork's Actions tab and enable workflows) or clone it yourself. The factory always works on its own copy, so this source stays untouched.
5. `factory doctor --repo <path>`. Everything must be green. (The baseline is recorded at the start of the run.)
6. Practice run on the real codebase with a tiny made-up ticket (for example "add a GET /health endpoint that returns {status: ok}"). Check: commits appear, status report every 3 minutes, dashboard works. No reset needed: the run used its own clone. Confirm `cache.enabled: false`.

## Reveal

1. Paste the problem statement into `ticket.md` **exactly as given**. Do not improve it.
2. `factory run --ticket ticket.md --repo <path>`.
3. Open the dashboard link printed in the console. Hands off the keyboard.

## During the run

| You see | Do |
| --- | --- |
| A question card | Answer it on the dashboard (or `factory answer <run_id> Q1 "..."`). Short and specific. |
| `stuck on: rate limit` for > 5 min | Nothing; it backs off and falls back. If it lasts > 15 min, ask the organisers. |
| The process crashed | `factory run --resume <run_id>`. |
| The organisers send a change request | Paste it **exactly as given** into `cr.md`, then `factory change <run_id> cr.md`. A running run absorbs it before its next task; if the run already finished, also `factory run --resume <run_id>`. |
| It looks stuck in a loop | Check events; budgets will end it. Only `factory stop <run_id>` if it is clearly broken, then `--resume`. |

## End

1. Confirm `summary.md` exists and the PR (if GitHub) is open with CI results.
2. Zip `runs/<run_id>/` (events, status log, transcripts, screenshots) and put it wherever the judges asked for the trail.
3. Note the final status report for the demo.
