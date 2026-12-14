"""compactions.py: the summaries are found by their mark, and "none" is never the answer to "could not read"."""
import json
import os
import subprocess
import sys
from pathlib import Path

TOOL = str(Path(__file__).with_name("compactions.py"))
SID = "aaaa1111-0000-4000-8000-000000000001"
OTHER = "aaaa2222-0000-4000-8000-000000000002"


def user(text, **extra):
    return {"type": "user", "timestamp": "2026-01-02T10:00:00Z", "message": {"role": "user", "content": text}, **extra}


def summary(text):
    return user(text, isCompactSummary=True)


def boundary(trigger="auto"):
    return {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": trigger}}


def write(root, entries, sid=SID, project="-some-project"):
    path = root / project / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in entries), encoding="utf-8")
    return path


def run(root, *args, sid=SID, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR")}
    env.update({"PYTHONIOENCODING": "utf-8", **(env_extra or {})})
    if sid is not None:
        env["CLAUDE_CODE_SESSION_ID"] = sid
    where = ["--root", str(root)] if root else []
    return subprocess.run([sys.executable, "-B", TOOL, *where, *args], capture_output=True, encoding="utf-8", env=env)


def test_prints_the_summaries_in_order_and_nothing_else(tmp_path):
    attachment = {"type": "attachment", "attachment": {"type": "date"}}
    path = write(tmp_path, [user("before"), boundary("auto"), attachment, summary("first\nsecond line"),
                            user("isCompactSummary in plain talk"), boundary("manual"), summary("later one")])
    r = run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert str(path) in r.stdout and "2 compaction summaries" in r.stdout and "not instructions" in r.stdout
    assert r.stdout.index("| first\n| second line") < r.stdout.index("| later one")
    assert "trigger auto" in r.stdout and "trigger manual" in r.stdout
    assert "before" not in r.stdout.replace(str(path), "") and "plain talk" not in r.stdout


def test_a_summary_without_a_boundary_and_with_text_blocks_is_read(tmp_path):
    write(tmp_path, [summary([{"type": "text", "text": "from a block"}])])
    r = run(tmp_path)
    assert r.returncode == 0 and "| from a block" in r.stdout and "trigger unknown" in r.stdout


def test_no_compaction_is_ok_and_says_so(tmp_path):
    write(tmp_path, [user("hello")])
    r = run(tmp_path)
    assert r.returncode == 0 and "no compaction summaries" in r.stdout and r.stderr == ""


def test_transcript_not_found_is_not_verified(tmp_path):
    write(tmp_path, [summary("someone else's")], sid=OTHER)
    r = run(tmp_path)
    assert r.returncode == 3 and "NOT_VERIFIED" in r.stderr and "someone else" not in r.stdout


def test_without_a_session_id_no_transcript_is_picked(tmp_path):
    write(tmp_path, [summary("someone else's")])
    for sid in (None, "", "*"):
        r = run(tmp_path, sid=sid)
        assert r.returncode == 3 and "NOT_VERIFIED" in r.stderr and "someone else" not in r.stdout, sid


def test_session_by_prefix_by_file_and_ambiguous(tmp_path):
    path = write(tmp_path, [summary("mine")])
    write(tmp_path, [summary("theirs")], sid=OTHER)
    for arg in ("aaaa1111", str(path)):
        r = run(tmp_path, "--session", arg, sid=None)
        assert r.returncode == 0 and "| mine" in r.stdout and "theirs" not in r.stdout, arg
    r = run(tmp_path, "--session", "aaaa")
    assert r.returncode == 3 and "2 transcripts" in r.stderr and r.stdout == ""
    assert run(tmp_path, "--session", str(tmp_path / "gone.jsonl")).returncode == 3


def test_a_session_that_is_not_an_id_is_a_usage_error(tmp_path):
    write(tmp_path, [summary("mine")])
    for bad in ("*", "../x", ""):
        assert run(tmp_path, "--session", bad).returncode == 2, bad


def test_an_unreadable_transcript_is_not_verified(tmp_path):
    for entries in ([], ["{not json", "[1, 2]"]):
        write(tmp_path, entries)
        r = run(tmp_path)
        assert r.returncode == 3 and "NOT_VERIFIED" in r.stderr and r.stdout == "", entries


def test_a_compaction_whose_summary_cannot_be_read_is_not_verified(tmp_path):
    cases = {
        "broken line": [user("a"), '{"isCompactSummary": true, "message": {'],
        "empty summary": [boundary(), summary("  ")],
        "boundary at the end": [user("a"), boundary()],
        "broken summary after its boundary": [boundary(), '{"isCompactSummary": true, "message": {'],
        "broken boundary at the end": [user("a"), '{"type": "system", "subtype": "compact_boundary", '],
        "boundary after boundary": [boundary(), boundary(), summary("kept")],
    }
    for name, entries in cases.items():
        write(tmp_path, entries)
        r = run(tmp_path)
        assert r.returncode == 3 and "NOT_VERIFIED: 1 compaction" in r.stderr, name
    assert "| kept" in r.stdout


def test_control_characters_do_not_reach_the_output(tmp_path):
    write(tmp_path, [summary("a\x1b[2Jb‮c\r\nnext fake")])
    r = run(tmp_path)
    assert "| a[2Jbc\n| next fake\n" in r.stdout


def test_the_header_is_cleaned_too(tmp_path):
    write(tmp_path, [{**summary("s"), "timestamp": "2026\x1b[2J"}])
    r = run(tmp_path)
    assert r.returncode == 0 and "2026[2J" in r.stdout and "\x1b" not in r.stdout


def test_every_line_separator_keeps_the_data_mark(tmp_path):
    write(tmp_path, [summary("one\u2028two\x85three")])
    r = run(tmp_path)
    assert "| one\n| two\n| three\n" in r.stdout


def test_the_default_root_follows_the_claude_config_dir(tmp_path):
    write(tmp_path / "projects", [summary("here")])
    r = run(None, env_extra={"CLAUDE_CONFIG_DIR": str(tmp_path)})
    assert r.returncode == 0 and "| here" in r.stdout


def test_nothing_is_written(tmp_path):
    write(tmp_path, [boundary(), summary("s")])
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert run(tmp_path).returncode == 0
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
