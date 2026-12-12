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

Show the original ticket, status timeline, task commits, independent acceptance and regression results, and an actual user journey. Inspect runs/<id>/ under the configured home for events.jsonl, status.log, summary.md and report.json. Record any missing tests, cost or UI evidence explicitly. Use a local or sandbox demonstration. The eval CLI command is a stub.

## GitHub repo, Node.js + React + Postgres, and answering questions

**Config for today.** Use `factory.nodepg.example.yaml` (`--config factory.nodepg.example.yaml`, also for the dashboard): the verified NVIDIA + QA setup with questions on, 120 minutes, 3 builder runs per task, 5 minutes per command and `DATABASE_URL` passed to the project. If the repo migrates its database with a script, the Mapper puts it in `commands.json` `setup` and the factory runs it before every test run and before QA starts the app.

**GitHub login (once per laptop).** Install the GitHub CLI and log in; the factory uses that login, so no token file is needed:

```sh
sudo apt install gh        # or see https://github.com/cli/cli#installation
gh auth login              # GitHub.com, HTTPS, login with a web browser
```

Without `gh`, put a token in `~/.config/factory/secrets.env` as `GH_TOKEN=...` (or the name in `github.run_token_env`). `factory doctor` prints which one it found and the account it signs in as, never the value.

**Fork, clone, branch, commit, push, PR.** Give the GitHub repo instead of a local path, and the issue instead of a ticket file if the problem is an issue:

```sh
uv run factory setup-repo owner/repo --config factory.yaml       # fork (unless it is yours) + clone into <home>/sources/owner__repo
uv run factory run --config factory.yaml --repo https://github.com/owner/repo --ticket ticket.md
uv run factory run --config factory.yaml --issue https://github.com/owner/repo/issues/12
```

Each run commits one commit per task on `factory/<run_id>`, pushes it to your fork after every merged task and at the end, and opens a pull request in the fork (`github.pr_target: upstream` opens it on the original repo; `none` only pushes). In the dashboard's New run, paste `https://github.com/owner/repo` as the repo (or the path `setup-repo` printed). A push or PR problem never stops a run: it is an event on the dashboard and the code stays in the local clone.

**Postgres for the tests and the app.** Start Postgres, make a test database, and give its URL to the factory (the value stays in the secrets file; only the name goes in factory.yaml):

```sh
sudo systemctl start postgresql
sudo -u postgres createuser --pwprompt factory && sudo -u postgres createdb -O factory shop_test
echo 'DATABASE_URL=postgres://factory:<password>@localhost:5432/shop_test' >> ~/.config/factory/secrets.env
```

```yaml
sandbox:
  mode: local
  docker_image: null
  pass_env: [DATABASE_URL]          # add every variable the repo's .env.example names (JWT_SECRET, …)
  env: {NODE_ENV: test}
```

`factory doctor --repo <path>` then lists any `.env.example` variable that is not passed and checks Postgres answers. A repo with `server/` and `client/` folders gets each folder installed (`npm ci --prefix server`, …) and linked into every task worktree.

**Questions.** The Analyst asks instead of guessing when the ticket leaves open something that changes behaviour. The terminal beeps and prints the questions; the dashboard shows them as cards. Answer with an option or your own words:

```sh
uv run factory answer "$RUN_ID" Q1 "integers only" --config factory.yaml
```

Unanswered questions use the Analyst's recommended default after `limits.question_timeout_minutes` (default 10). A different answer makes the Analyst rewrite the spec, and every agent sees the answers in the spec's Clarifications section. To be asked more (escalations count too), raise `limits.max_questions` (default 3).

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

## Teammate setup: same model, same dashboard

Use this to run the factory on another laptop with the setup behind the verified Todo run (Nemotron 3.5 Super 120B on NVIDIA's free endpoint, QA agent, bug lifecycle). Needs Python 3.11+, [uv](https://docs.astral.sh/uv/), git, ripgrep (`rg`), and Node 22.12+ with npm (the dashboard page is built locally; Node 20.10 is too old for its bundler).

1. Get the branch:

   ```sh
   git fetch origin
   git checkout buildathon/readiness-dec11
   git pull
   ```

2. Install, build the dashboard page, and check the install:

   ```sh
   uv sync --frozen --extra dev
   npm --prefix frontend ci
   npm --prefix frontend run build
   uv run --frozen pytest -q
   ```

3. Save your NVIDIA key where the factory reads it (never in the repo, a ticket or a screenshot):

   ```sh
   mkdir -p ~/.config/factory && chmod 700 ~/.config/factory
   printf 'FACTORY_NVIDIA_KEY=%s\n' 'paste-your-key-here' > ~/.config/factory/secrets.env
   chmod 600 ~/.config/factory/secrets.env
   ```

   Or skip this and enter the key later on the dashboard's Models page (it writes the same file).

4. Use the shared config (no key inside):

   ```sh
   cp factory.nvidia-qa.example.yaml factory.yaml
   ```

5. Check the key, the model and a target repo. The target must be a git repo with at least one commit:

   ```sh
   uv run --frozen factory doctor --config factory.yaml --repo /path/to/target-repo
   ```

   `OK model super120` means your key can call the model. If it fails, check the key and that the model is listed for your account on build.nvidia.com.

6. Start the dashboard and open http://127.0.0.1:8765:

   ```sh
   uv run --frozen factory dashboard --config factory.yaml
   ```

   Use **New run**: paste the ticket, give the target repo's absolute path, then Start. **Live view** follows the run (problem statement, tasks, QA verdicts, bugs). **Result** shows the delivered branch, the changed files, a zip download and a **Run app** button. Or run from a terminal: `uv run --frozen factory run --config factory.yaml --repo /path/to/target-repo --ticket ticket.md --no-dashboard`.

Notes:
- Run data goes to `./.factory/nvidia-qa` in the factory folder (gitignored). Delivered code goes to a branch `factory/<run id>` in the target repo; nothing is pushed anywhere.
- Each key has its own free-tier rate limit, so two people with their own keys do not slow each other down. A run takes about 4-15 minutes and 0.25-1.5 M tokens on the Todo tickets; changing existing code costs more, because the files are re-read on every step.
- The dashboard binds to 127.0.0.1 only. To use another port: `--port 8766`, or `FACTORY_DASHBOARD_PORT` in `.env`.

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
