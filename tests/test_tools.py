"""fs/search tools, the request_dependency stub, and the §8.4 permission matrix."""

import os
import subprocess
from pathlib import Path

import pytest

from factory.engines.base import AgentJob
from factory.llm.client import ToolCall
from factory.models import BuilderOutput
from factory.tools.context import ToolContext
from factory.tools.fs import list_files, read_file, write_file
from factory.tools.registry import Registry, finish_schema, tool_schemas, tools_for_role
from factory.tools.search import search


def make_job(role: str, tmp_path: Path, *, write: bool = True) -> AgentJob:
    return AgentJob(
        role=role, run_id="r", task_id="T1", model="m", system_prompt="s", user_prompt="u",
        workdir=tmp_path, write_base=tmp_path if write else None,
        tools=tools_for_role(role), max_steps=5, output_model=BuilderOutput, output_path=None,
    )


def ctx_for(role: str, tmp_path: Path, **kw: object) -> ToolContext:
    return ToolContext(job=make_job(role, tmp_path, **kw), env={"PATH": "/usr/bin:/bin"})


# --- fs tools --------------------------------------------------------------


def test_list_files_ignores_noise(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "junk.js").write_text("x")
    out = list_files(ctx_for("builder", tmp_path), {"path": ".", "depth": 3})
    assert "src/" in out and "app.py" in out and "node_modules" not in out


def test_read_file_numbers_and_caps(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("\n".join(f"line{i}" for i in range(1, 11)) + "\n")
    ctx = ctx_for("builder", tmp_path)
    ctx.read_file_max_lines = 3
    out = read_file(ctx, {"path": "f.txt"})
    assert "1\tline1" in out and "3\tline3" in out and "line4" not in out


def test_read_file_range(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("a\nb\nc\nd\n")
    out = read_file(ctx_for("builder", tmp_path), {"path": "f.txt", "start_line": 2, "end_line": 3})
    assert "2\tb" in out and "3\tc" in out and "a" not in out.split("\n", 1)[1]


def test_write_file_create_only(tmp_path: Path) -> None:
    ctx = ctx_for("builder", tmp_path)
    assert "wrote new.py" in write_file(ctx, {"path": "new.py", "content": "hi\n"})
    assert (tmp_path / "new.py").read_text() == "hi\n"
    assert "already exists" in write_file(ctx, {"path": "new.py", "content": "x"})


def test_read_only_role_cannot_write(tmp_path: Path) -> None:
    from factory.sandbox.paths import Denied

    ctx = ctx_for("analyst", tmp_path, write=False)
    with pytest.raises(Denied, match="cannot write"):
        write_file(ctx, {"path": "x.py", "content": "y"})


# --- search ----------------------------------------------------------------


def search_ctx(tmp_path: Path) -> ToolContext:
    """A builder context with this machine's PATH: ``rg`` lives wherever it was
    installed (e.g. /opt/homebrew/bin), not necessarily in /usr/bin or /bin."""
    return ToolContext(job=make_job("builder", tmp_path), env={"PATH": os.environ.get("PATH", os.defpath)})


def test_search_finds_matches(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def hello():\n    return 1\n")
    (tmp_path / "b.py").write_text("x = 2\n")
    out = search(search_ctx(tmp_path), {"pattern": "hello"})
    assert "a.py" in out and "hello" in out and "b.py" not in out


def test_search_no_matches(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    assert search(search_ctx(tmp_path), {"pattern": "zzz_absent"}) == "no matches"


def test_search_never_returns_secret_file_contents(tmp_path: Path) -> None:
    # read_file refuses these (§10.1); search must not be a back door around it.
    secret = "supersecret12345"
    (tmp_path / "app.py").write_text(f"x = 1  # {secret}\n")
    (tmp_path / ".env").write_text(f"TOKEN={secret}\n")  # hidden: rg skips anyway
    (tmp_path / "secrets.env").write_text(f"db_password = {secret}\n")
    (tmp_path / "server.pem").write_text(f"API_KEY = {secret}\n")
    (tmp_path / "id_rsa").write_text(f"password = {secret}\n")
    (tmp_path / ".npmrc").write_text(f"//registry/:_authToken={secret}\n")
    out = search(search_ctx(tmp_path), {"pattern": secret})
    assert "app.py" in out  # ordinary source still searched
    for leaked in (".env", "secrets.env", "server.pem", "id_rsa", ".npmrc"):
        assert leaked not in out, f"search leaked secret file {leaked}"


def test_search_secret_exclusion_survives_a_caller_glob(tmp_path: Path) -> None:
    # A caller glob that would re-admit a secret file must not override the exclusion.
    secret = "supersecret12345"
    (tmp_path / "server.pem").write_text(f"API_KEY = {secret}\n")
    out = search(search_ctx(tmp_path), {"pattern": secret, "glob": "*.pem"})
    assert "server.pem" not in out


# --- diff ------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_diff_shows_committed_change(tmp_path: Path) -> None:
    from factory.tools.diff import diff

    repo = tmp_path
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    (repo / "f.py").write_text("a = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    (repo / "f.py").write_text("a = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    ctx = ctx_for("builder", tmp_path)
    ctx.diff_base = base
    out = diff(ctx, {})
    assert "-a = 1" in out and "+a = 2" in out


# --- permission matrix -----------------------------------------------------


def test_matrix_blocks_tools_not_allowed_for_role(tmp_path: Path) -> None:
    # analyst may not write, run or diff
    ctx = ctx_for("analyst", tmp_path, write=False)
    for name, arguments in [("write_file", '{"path":"x","content":"y"}'),
                            ("run", '{"name":"build"}'), ("diff", "{}")]:
        outcome = Registry().execute(ToolCall("c", name, arguments), ctx)
        assert outcome.denied and "not available to role 'analyst'" in outcome.content


def test_matrix_allows_builder_read(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    outcome = Registry().execute(ToolCall("c", "read_file", '{"path":"a.py"}'), ctx_for("builder", tmp_path))
    assert not outcome.denied and "x = 1" in outcome.content


def test_bad_json_arguments_are_a_plain_error(tmp_path: Path) -> None:
    outcome = Registry().execute(ToolCall("c", "read_file", "{not json"), ctx_for("builder", tmp_path))
    assert outcome.parse_error and not outcome.denied and "not valid JSON" in outcome.content


# --- request_dependency stub ----------------------------------------------


def test_request_dependency_calls_handler(tmp_path: Path) -> None:
    seen: list[tuple[str, str | None, str]] = []

    def handler(name: str, version: str | None, reason: str) -> str:
        seen.append((name, version, reason))
        return f"installed {name}"

    ctx = ctx_for("builder", tmp_path)
    ctx.dependency_handler = handler
    outcome = Registry().execute(
        ToolCall("c", "request_dependency", '{"name":"zod","version":"3.0","reason":"schema"}'), ctx
    )
    assert outcome.content == "installed zod" and seen == [("zod", "3.0", "schema")]


def test_request_dependency_denied_without_handler(tmp_path: Path) -> None:
    outcome = Registry().execute(
        ToolCall("c", "request_dependency", '{"name":"zod","reason":"x"}'), ctx_for("builder", tmp_path)
    )
    assert outcome.denied and "not available" in outcome.content


# --- schemas ---------------------------------------------------------------


def test_finish_schema_is_the_output_model(tmp_path: Path) -> None:
    schema = finish_schema(BuilderOutput)
    assert schema["function"]["name"] == "finish"
    assert "status" in schema["function"]["parameters"]["properties"]


def test_tool_schemas_cover_every_tool() -> None:
    names = tools_for_role("builder")
    schemas = tool_schemas(names, BuilderOutput)
    got = {s["function"]["name"] for s in schemas}
    assert got == set(names)
