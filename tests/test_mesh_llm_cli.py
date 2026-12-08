"""Unit tests for mesh_llm_cli SSE parsing and loopback port selection."""

from __future__ import annotations

from scripts.mesh_llm_cli import find_free_loopback_port, parse_sse_chat_line


def test_parse_sse_chat_line_handles_delta_timings_and_done() -> None:
    """SSE line parser extracts streaming token content, timings metadata, and [DONE] sentinel."""
    chunk = 'data: {"choices":[{"delta":{"content":"Hello","reasoning_content":"Plan"}}],"timings":{"predicted_per_second":49.8}}\n'
    parsed = parse_sse_chat_line(chunk)
    assert parsed is not None
    assert parsed["done"] is False
    assert parsed["content"] == "Hello"
    assert parsed["reasoning"] == "Plan"
    assert parsed["timings"]["predicted_per_second"] == 49.8

    done_evt = parse_sse_chat_line("data: [DONE]")
    assert done_evt == {"done": True}
    assert parse_sse_chat_line(": keepalive") is None


def test_find_free_loopback_port_returns_valid_ephemeral_port() -> None:
    """Loopback allocator always returns a bindable TCP port > 0."""
    port = find_free_loopback_port(0)
    assert port > 0
