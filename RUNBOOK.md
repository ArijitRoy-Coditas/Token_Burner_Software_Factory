# Saturday competition runbook

## Before the reveal

Use the existing checkout and the reviewed local branch. Install Python 3.11+, uv, git and ripgrep. For the dashboard use Node 22.12+ and npm. In the repository run:

```sh
git status --short --branch
uv sync --frozen --extra dev
npm --prefix frontend ci
npm --prefix frontend run build
uv run --frozen pytest -ra
```

Prepare a local `factory.yaml` from `factory.yaml.example`. Set the team and factory home, remove unused providers, select an organizer-permitted free/open model, and verify every role and fallback. Keep the native engine, GitHub disabled, caching disabled, one builder, and status.every_seconds at 180. Supply only the provider's named environment variable in the launch shell or the supported private secrets file. Keep any paid or Claude runtime out of this config. For browser tests install the matching Chromium with `uv run playwright install chromium`.

Use a local target repository with a committed baseline. Obtain relevant Potato or Sunset policies from the supplied codebase or organizers. Track each applicable rule, its source and the check that enforces it. Verify the provider, repo commands, installed dependencies and dashboard before the reveal:

```sh
uv run factory doctor --config factory.yaml --repo "$TARGET_REPO"
uv run factory dashboard --config factory.yaml --port 8765
```

## At the reveal

Save the organizer's exact requirement in ticket.md. Set TARGET_REPO to the absolute path of the supplied local target. Start from the dashboard's New run form or run the equivalent command in a second terminal:

```sh
uv run factory run --config factory.yaml --repo "$TARGET_REPO" --ticket ticket.md --no-dashboard
```

Open the existing loopback dashboard and choose the new run. After reveal, watch, restart or answer questions. Leave code changes to the factory.

## Monitor, demonstrate and recover

Use the actual printed run ID. Keep the same config and factory home across restarts.

```sh
uv run factory status "$RUN_ID" --config factory.yaml
uv run factory answer "$RUN_ID" Q1 "$ANSWER" --config factory.yaml
uv run factory stop "$RUN_ID" --config factory.yaml
uv run factory run --resume "$RUN_ID" --config factory.yaml --no-dashboard
uv run factory report "$RUN_ID" --config factory.yaml
```

Wait for a graceful stop to finish before resuming. If a provider fails preflight, inspect the model error, correct the permitted endpoint or local runtime and rerun doctor. For a busy dashboard port, use a different loopback port. For a missing web bundle, rebuild with a supported Node version. If a quality gate fails, retain the failed run and its feedback.

Show the original ticket, status timeline, task commits, independent acceptance and regression results, and an actual user journey. Inspect runs/<id>/ under the configured home for events.jsonl, status.log, summary.md and report.json. Record any missing tests, cost or UI evidence explicitly. Use a local or sandbox demonstration. This revision's setup-repo and eval CLI commands are stubs.
