"""Prompt rendering (SPEC §8.3): Jinja2 with StrictUndefined and common blocks."""

import pytest

from factory.engines.prompts import PromptError, append_common_blocks, render


def test_render_fills_variables() -> None:
    out = render("Ticket: {{ title }}\n{% if urgent %}URGENT{% endif %}", {"title": "Fix bug", "urgent": True})
    assert "Ticket: Fix bug" in out and "URGENT" in out


def test_missing_variable_is_an_error() -> None:
    with pytest.raises(PromptError):
        render("Hello {{ missing }}", {})


def test_common_blocks_appended() -> None:
    out = append_common_blocks("You are the builder.", ["read_file", "finish"], read_file_max_lines=400)
    assert out.startswith("You are the builder.")
    assert "<data>" in out and "Never ask for approval" in out
    assert "read_file, finish" in out and "400 lines" in out
