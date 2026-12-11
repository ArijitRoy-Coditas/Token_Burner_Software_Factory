from datetime import datetime, timezone

from factory.stations.intake import _metadata_block, ticket_problem


def test_model_ticket_omits_only_trailing_intake_provenance():
    body = "Keep the heading and preserve exact quotes.\n\n---\nAnother section."
    metadata = _metadata_block("file", "/private/synthetic/ticket.md", datetime(2026, 12, 11, tzinfo=timezone.utc))
    assert ticket_problem(body + "\n" + metadata) == body
    assert "source_ref:" in metadata


def test_malformed_or_unrelated_ticket_sections_are_left_alone():
    body = "Examples\n\n---\nsource: file\nsource_ref: provided\nreceived_at: soon\n---\n"
    assert ticket_problem(body) == body
    assert ticket_problem("plain ticket") == "plain ticket"
