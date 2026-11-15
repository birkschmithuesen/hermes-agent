"""Tests for the specifier module + `hermes kanban specify` CLI surface.

The auxiliary LLM client is mocked — these tests don't hit any network or
real provider. They exercise the prompt plumbing, response parsing, DB
writes, and CLI flag surface.
"""

from __future__ import annotations

import argparse
import json as jsonlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban as kanban_cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_specify as spec


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_aux_response(content: str):
    """Build a minimal object shaped like an OpenAI chat.completions result.

    The specifier only reads ``resp.choices[0].message.content``, so we
    avoid importing the openai SDK and build the tree with MagicMock.
    """
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _mock_client_returning(content: str):
    client = MagicMock()
    client.chat.completions.create = MagicMock(return_value=_fake_aux_response(content))
    return client


def _patch_aux_client(content: str, *, model: str = "test-model"):
    """Patch call_llm at its source module — specify_task now routes through
    it (#35566) instead of building a raw client. Returns (patcher, mock) so
    callers can still assert on the call.
    """
    mock_fn = MagicMock(return_value=_fake_aux_response(content))
    return patch("agent.auxiliary_client.call_llm", mock_fn), mock_fn


# ---------------------------------------------------------------------------
# JSON extraction helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# specify_task (module-level entry point)
# ---------------------------------------------------------------------------

def test_specify_task_happy_path(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", triage=True)

    content = jsonlib.dumps({
        "title": "Refined rough",
        "body": "**Goal**\nA concrete goal.",
    })
    p, _ = _patch_aux_client(content)
    with p:
        outcome = spec.specify_task(tid, author="ace")

    assert outcome.ok is True
    assert outcome.task_id == tid
    assert outcome.new_title == "Refined rough"

    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    # Parent-free → recompute_ready promotes to ready.
    assert task.status == "ready"
    assert task.title == "Refined rough"
    assert "**Goal**" in (task.body or "")


# ---------------------------------------------------------------------------
# Block-loop hold (t_a1deee87)
# ---------------------------------------------------------------------------

def _block_loop_card(conn, title="Roll out X", body="Planned body."):
    """Drive a fresh card through two identical needs_input blocks into triage."""
    tid = kb.create_task(conn, title=title, body=body, assignee="worker")
    for _ in range(2):
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        assert kb.block_task(conn, tid, reason="B1 or B2?", kind="needs_input")
        if kb.get_task(conn, tid).status == "blocked":
            assert kb.unblock_task(conn, tid)
    assert kb.get_task(conn, tid).status == "triage"
    return tid


def test_specify_task_refuses_held_block_loop_card(kanban_home):
    with kbc.connect() as conn:
        tid = _block_loop_card(conn)
        before = kb.get_task(conn, tid)
    p, mock_fn = _patch_aux_client(jsonlib.dumps({"title": "LLM", "body": "rewrite"}))
    with p:
        outcome = spec.specify_task(tid, author="ace")
    assert outcome.ok is False
    assert outcome.reason.startswith("held:")
    assert mock_fn.call_count == 0
    with kbc.connect() as conn:
        after = kb.get_task(conn, tid)
    assert (after.status, after.title, after.body) == ("triage", before.title, before.body)


def test_specify_task_force_rewrites_held_card(kanban_home):
    with kbc.connect() as conn:
        tid = _block_loop_card(conn)
    p, mock_fn = _patch_aux_client(jsonlib.dumps({"title": "LLM", "body": "rewrite"}))
    with p:
        outcome = spec.specify_task(tid, author="ace", force=True)
    assert outcome.ok is True
    assert mock_fn.call_count == 1


def test_specify_list_triage_ids_skips_held_card_even_after_reply(kanban_home):
    with kbc.connect() as conn:
        raw = kb.create_task(conn, title="raw idea", triage=True)
        held = _block_loop_card(conn)
    assert spec.list_triage_ids() == [raw]
    with kbc.connect() as conn:
        kb.add_comment(conn, held, "birk", "B1.")
    # Still loop-parked (`is_loop_parked` is blind to the reply): a replied card
    # leaves triage through the dispatcher's `_release_loop_parked`, not a sweep.
    assert spec.list_triage_ids() == [raw]


# ---------------------------------------------------------------------------
# CLI wiring — argparse + _cmd_specify
# ---------------------------------------------------------------------------

def _run_cli(*argv: str) -> int:
    """Invoke the `hermes kanban …` argparse surface directly."""
    root = argparse.ArgumentParser()
    subp = root.add_subparsers(dest="cmd")
    kanban_cli.build_parser(subp)
    ns = root.parse_args(["kanban", *argv])
    return kanban_cli.kanban_command(ns)




def test_specify_as_is_moves_triage_to_todo_without_llm(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="[Plan] Barge-in", body="finished plan", assignee="architekt",
                              triage=True)
    with patch("agent.auxiliary_client.call_llm") as llm:
        out = spec.promote_as_is(tid, author="robo")
    llm.assert_not_called()
    assert out.ok
    with kbc.connect() as conn:
        t = kb.get_task(conn, tid)
    assert t.status in ("todo", "ready")
    assert t.title == "[Plan] Barge-in" and t.body == "finished plan"


def test_specify_as_is_rejects_non_triage(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="coder")
    out = spec.promote_as_is(tid)
    assert not out.ok and "not in triage" in out.reason


def test_specify_as_is_refuses_held_block_loop_card(kanban_home):
    with kbc.connect() as conn:
        tid = _block_loop_card(conn)
        before = kb.get_task(conn, tid)
    outcome = spec.promote_as_is(tid, author="ace")
    assert outcome.ok is False
    assert outcome.reason.startswith("held:")
    with kbc.connect() as conn:
        after = kb.get_task(conn, tid)
    assert (after.status, after.title, after.body) == ("triage", before.title, before.body)


def test_specify_as_is_force_promotes_held_card(kanban_home):
    with kbc.connect() as conn:
        tid = _block_loop_card(conn)
    outcome = spec.promote_as_is(tid, author="ace", force=True)
    assert outcome.ok is True
    with kbc.connect() as conn:
        after = kb.get_task(conn, tid)
    assert after.status in ("todo", "ready")


def test_cli_specify_as_is_flag(kanban_home, capsys):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", body="b", assignee="architekt", triage=True)
    rc = _run_cli("specify", tid, "--as-is")
    assert rc == 0
    assert "as-is" in capsys.readouterr().out


def test_cli_specify_tenant_filter(kanban_home, capsys):
    with kbc.connect() as conn:
        outside = kb.create_task(conn, title="outside", triage=True)
        inside = kb.create_task(
            conn, title="inside", triage=True, tenant="proj-a",
        )

    content = jsonlib.dumps({"title": "spec", "body": "body"})
    p, _ = _patch_aux_client(content)
    with p:
        rc = _run_cli("specify", "--all", "--tenant", "proj-a", "--json")
    assert rc == 0
    lines = [
        jsonlib.loads(l)
        for l in capsys.readouterr().out.strip().splitlines()
        if l
    ]
    ids = {row["task_id"] for row in lines}
    assert ids == {inside}

    # The outside task stays in triage.
    with kbc.connect() as conn:
        assert kb.get_task(conn, outside).status == "triage"
        # The inside task was promoted.
        assert kb.get_task(conn, inside).status in {"todo", "ready"}


def test_specifier_reads_the_end_of_a_long_task(kanban_home):
    """#126698: acceptance criteria sit last. Past the limit both ends survive, with a marker between."""
    with kbc.connect() as conn:
        long = kb.create_task(conn, title="long", triage=True, body="GOAL" + "x" * 30_000 + "ACCEPTANCE")
        huge = kb.create_task(conn, title="huge", triage=True, body="GOAL" + "x" * 300_000 + "ACCEPTANCE")
    p, call = _patch_aux_client(jsonlib.dumps({"title": "t", "body": "b"}))
    with p:
        assert spec.specify_task(long, author="ace").ok and spec.specify_task(huge, author="ace").ok
    whole, cut = (c.kwargs["messages"][-1]["content"] for c in call.call_args_list)
    assert "GOAL" + "x" * 30_000 + "ACCEPTANCE" in whole
    assert "GOAL" in cut and "ACCEPTANCE" in cut and len(cut) < 110_000


def test_worker_context_is_whole_until_the_total_is_too_large(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", body="GOAL" + "x" * 30_000 + "ACCEPTANCE")
        kb.add_comment(conn, tid, "ace", "c" * 20_000 + "LAST")
        whole = kb.build_worker_context(conn, tid)
        for _ in range(5):
            kb.add_comment(conn, tid, "ace", "c" * 20_000 + "LAST")
        capped = kb.build_worker_context(conn, tid)
    assert "ACCEPTANCE" in whole and "cLAST" in whole and "truncated" not in whole
    from tools.kanban_tools import _handle_show
    shown = jsonlib.loads(_handle_show({"task_id": tid}))
    assert shown["task"]["body"].endswith("ACCEPTANCE") and "truncated" in shown["worker_context"]
    assert len(capped) < 100_000 and f'kanban_show(task_id="{tid}") has the full text' in capped


def test_cli_specify_single_id_rewrites_held_card(kanban_home, capsys):
    with kbc.connect() as conn:
        tid = _block_loop_card(conn)
    p, mock_fn = _patch_aux_client(jsonlib.dumps({"title": "Human-asked", "body": "rewrite"}))
    with p:
        rc = _run_cli("specify", tid)
    assert rc == 0
    assert mock_fn.call_count == 1
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).title == "Human-asked"


def test_cli_specify_all_leaves_held_card(kanban_home, capsys):
    with kbc.connect() as conn:
        tid = _block_loop_card(conn)
    p, mock_fn = _patch_aux_client(jsonlib.dumps({"title": "x", "body": "y"}))
    with p:
        rc = _run_cli("specify", "--all")
    assert rc == 0
    assert mock_fn.call_count == 0
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).status == "triage"
