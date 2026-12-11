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

## Linux preflight

From an existing Linux checkout with Python 3.11+, uv, git, ripgrep and Node 22.12+ available, use the same commands above. For a fresh shell:

```sh
command -v uv git rg node npm
node --version
uv sync --frozen --extra dev
npm --prefix frontend ci --include=optional
npm --prefix frontend run build
uv run --frozen pytest -ra
uv run playwright install --with-deps chromium
uv run factory doctor --config factory.yaml --repo "$TARGET_REPO"
```

Playwright system dependencies may require the machine administrator. Keep the organizer's target path and provider settings specific to the Linux host. This preparation run exercised macOS; there was no local Docker, Podman or Colima executable for an independent Linux run. A terminal failure needs a fresh run after the cause is fixed; use resume for a stopped or interrupted run.

## NVIDIA profile used in rehearsals

The checked-in `factory.nvidia.example.yaml` contains only the NVIDIA free catalog endpoint, the native tool protocol, and the name of the key variable. It has no paid fallback. It uses the same NVIDIA model for every role, with Mapper on its working legacy finish schema and the other roles on the stricter schema. The independent Tester requests one logic/API criterion per small response. The CLI-only benchmark did not certify browser checks. Set `FACTORY_NVIDIA_KEY` in `~/.config/factory/secrets.env` on the machine that runs the factory; keep the file private and do not paste the key into a ticket, Claude Code, Git, or screenshots. The NVIDIA endpoint was exercised with synthetic benchmark material, not with organizer or client code.

Run the preflight from Linux before relying on it:

```sh
uv sync --frozen --extra dev
uv run --frozen factory doctor --config factory.nvidia.example.yaml --repo "$TARGET_REPO"
uv run --frozen factory run --config factory.nvidia.example.yaml --repo "$TARGET_REPO" --ticket ticket.md --no-dashboard
```

For the dashboard use the same config in another terminal. Only run an organizer-provided repository through the hosted endpoint if the organizer permits sending the relevant code and ticket content there. The local mode uses worktrees and scrubbed environments, not an OS or container isolation boundary.

### Reproduce the small local rehearsal

The local evidence folder `.factory/buildathon-evidence/rehearsal/` contains untouched synthetic Git bundles, tickets, and a secret-free CLI rehearsal profile. Copy that local folder separately if moving machines; do not copy the credentials with it. From the factory checkout:

```sh
REHEARSAL="$PWD/.factory/buildathon-evidence/rehearsal"
SCRATCH="$(mktemp -d)"
git clone --branch master "$REHEARSAL/calculator-baseline.bundle" "$SCRATCH/calculator"
uv run --frozen factory doctor --config "$REHEARSAL/factory.rehearsal.yaml" --repo "$SCRATCH/calculator"
uv run --frozen factory run --config "$REHEARSAL/factory.rehearsal.yaml" \
  --repo "$SCRATCH/calculator" --ticket "$REHEARSAL/clamp-ticket.md" --no-dashboard
```

Use `slugify-ticket.md` for the other calculator case and the separate `todo-baseline.bundle` with `todo-ticket.md` for the Todo case. Do not put organizer code in this rehearsal. The profile deliberately omits the generated-application browser gate for this CLI rehearsal, so use a separate verified browser run for UI evidence. Linux launch instructions above are not proof that Linux was exercised.
