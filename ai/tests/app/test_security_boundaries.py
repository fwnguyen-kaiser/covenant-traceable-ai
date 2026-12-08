"""Offline checks for private execution, input evidence, and local key setup."""
import asyncio
import os
from pathlib import Path
import socket
import subprocess
import sys

import pytest
from langsmith import tracing_context
from langsmith.utils import tracing_is_enabled

from covenant_ai.app.cases import validate_clarification, validate_web_intake_payload
from covenant_ai.app.errors import ValidationAppError
from covenant_ai.graph.workflow import create_valuation_graph
from covenant_ai.providers.fake import FakeProvider


def test_first_setup_preserves_keys_and_refuses_tracked_files(tmp_path):
    manage = Path(__file__).resolve().parents[3] / "web" / "manage.py"
    target = tmp_path / ".env"
    original = b"# first setup\r\nCOVENANT_PACKET_SIGNING_KEY=private-sentinel"
    target.write_bytes(original)
    env = os.environ.copy()
    env.pop("DJANGO_SECRET_KEY", None)
    env.pop("COVENANT_PACKET_SIGNING_KEY", None)
    env["DJANGO_SETTINGS_MODULE"] = "must_not_load_settings"

    def setup(*args):
        return subprocess.run(
            [sys.executable, str(manage), "generate_local_secrets", "--env-path", str(target), *args],
            capture_output=True, cwd=tmp_path, env=env, check=False,
        )

    assert setup().returncode == 0 and target.read_bytes() == original
    created = setup("--write-env")
    assert created.returncode == 0
    data = target.read_bytes()
    assert data.startswith(original + b"\r\nDJANGO_SECRET_KEY=")
    key = data.split(b"DJANGO_SECRET_KEY=")[1].strip()
    assert len(key) >= 64
    for result in (created, setup("--write-env"), setup("--write-env", "--packet-key")):
        assert result.returncode == 0
        assert key not in result.stdout + result.stderr
        assert b"private-sentinel" not in result.stdout + result.stderr
        assert target.read_bytes() == data
    # Only a synthetic placeholder goes into the isolated test index.
    target.write_bytes(b"# tracked placeholder")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-f", ".env"], cwd=tmp_path, check=True)
    assert setup("--write-env").returncode != 0
    assert target.read_bytes() == b"# tracked placeholder"


def test_structured_edits_cannot_inherit_mismatched_evidence():
    from covenant_ai.domain.intake import create_company_profile_from_intake

    with pytest.raises(ValueError, match="Server-owned schedules"):
        create_company_profile_from_intake({
            "company_name": "Example", "industry": "industrial_machinery", "geography": "US",
            "business_description": "Manufactures industrial pumps.",
            "revenue": "100", "ebitda": "10", "ebitda_period": "FY",
            "adjustment_schedule": {"reported_ebitda": "10"},
        })
    base = {"cash": "10", "ebitda": "1", "inference_provenance": {
        "cash": {"value": "10", "quote_verified": True},
        "ebitda": {"value": "1", "quote_verified": True},
    }}
    updated = validate_web_intake_payload({"cash": None, "reported_ebitda": "2"}, base_answers=base)
    assert updated["cash"] is None and updated["ebitda"] == "2"
    assert not updated.get("inference_provenance")
    with pytest.raises(ValidationAppError):
        validate_clarification({"structured": True}, {"adjustment_items": [
            {"category": "owner_compensation", "amount": "100", "quote_verified": True},
        ]})


def test_async_private_stream_close_and_checkpoint_do_not_export(monkeypatch):
    from langsmith.client import Client

    attempted = []

    def deny(*args, **kwargs):
        attempted.append(True)
        raise AssertionError("Unexpected private transport call")

    async def run():
        # Install the network guard after the event loop creates its local wakeup sockets.
        with monkeypatch.context() as guard:
            guard.setattr(socket.socket, "connect", deny)
            guard.setattr(socket.socket, "connect_ex", deny)
            guard.setattr(socket, "getaddrinfo", deny)
            guard.setattr(Client, "create_run", deny)
            guard.setattr(Client, "update_run", deny)
            guard.setenv("LANGSMITH_TRACING", "true")
            guard.setenv("LANGCHAIN_TRACING_V2", "true")
            graph = create_valuation_graph(FakeProvider({}))

            async def exercise(thread):
                cfg = {"configurable": {"thread_id": thread}}
                with tracing_context(enabled=True):
                    stream = graph.astream({"intake_answers": {}}, config=cfg)
                    await anext(stream)
                    assert tracing_is_enabled()
                    await stream.aclose()
                    await graph.aget_state(cfg)
                    assert tracing_is_enabled()

            await asyncio.gather(exercise("first"), exercise("second"))

            async def cancel(*args, **kwargs):
                assert not tracing_is_enabled()
                raise asyncio.CancelledError

            guard.setattr(graph._graph, "aget_state", cancel)
            with tracing_context(enabled=True):
                with pytest.raises(asyncio.CancelledError):
                    await graph.ainvoke({"intake_answers": {}}, {"configurable": {"thread_id": "cancel"}})
                assert tracing_is_enabled()
            assert attempted == []

    asyncio.run(run())
