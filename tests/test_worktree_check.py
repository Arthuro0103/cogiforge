"""Paired tests for tools/worktree_check.py on throwaway repositories: each loss is found, the noise is not, a path
that was not measured is never SAFE, and nothing is written."""
import json
import os
import shutil
import subprocess
import sys
import tarfile
import unicodedata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import worktree_check as w  # noqa: E402

TOOL = str(ROOT / "tools" / "worktree_check.py")
POSIX = pytest.mark.skipif(sys.platform == "win32", reason="runs the save command in a POSIX shell")


@pytest.fixture(autouse=True)
def own_git(tmp_path, monkeypatch):
    """The machine's git config must not change what is measured."""
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = t\n\temail = t@example.com\n[init]\n\tdefaultBranch = main\n"
                      "[protocol \"file\"]\n\tallow = always\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    numbered = [n for n in os.environ if n.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]
    for name in (*w.REPO_ENV, *numbered, "GIT_OPTIONAL_LOCKS", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)


def g(cwd, *args, ok=(0,)):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    assert r.returncode in ok, f"git {args}: {r.stderr}"
    return r.stdout.strip()


def put(root, rel, text="x"):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text if isinstance(text, bytes) else text.encode())
    return p


def commit(cwd, rel, text="x", message="c"):
    put(cwd, rel, text)
    g(cwd, "add", "-f", "--", rel)
    g(cwd, "commit", "-q", "-m", message)
    return g(cwd, "rev-parse", "HEAD")


def ignore(repo, *patterns):
    with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as f:
        f.write("".join(f"{p}\n" for p in patterns))


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    g(r, "init", "-q")
    put(r, "a.txt", "a\n")
    put(r, ".gitignore", "secret/\n.godot/\nnode_modules/\n__pycache__/\n")
    g(r, "add", "-A")
    g(r, "commit", "-q", "-m", "base")
    return r


@pytest.fixture
def wt(repo, tmp_path):
    path = tmp_path / "wt"
    g(repo, "worktree", "add", "-q", "-b", "work", str(path))
    return path


def kinds(path, **kw):
    r = w.examine(path, **kw)
    assert r["state"] in (w.SAFE, w.LOSES), r
    assert r["state"] == (w.LOSES if r["losses"] else w.SAFE)
    return [item["kind"] for item in r["losses"]]


def losses(path, **kw):
    return {item["kind"]: item for item in w.examine(path, **kw)["losses"]}


def cli(*args, **kw):
    return subprocess.run([sys.executable, TOOL, *map(str, args)], capture_output=True, text=True, **kw)


def sh(command):
    r = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
    assert r.returncode == 0, f"{command}\n{r.stderr}"


def test_a_clean_worktree_is_safe(wt):
    assert kinds(wt) == []
    r = cli(wt)
    assert r.returncode == 0 and r.stdout.startswith(f"SAFE            {wt}\n")


# ---- files

@pytest.mark.parametrize("change", ["untracked", "modified", "staged", "deleted"])
def test_uncommitted_and_untracked_changes_are_lost(wt, change):
    if change == "untracked":
        put(wt, "new.txt")
    elif change == "modified":
        put(wt, "a.txt", "changed\n")
    elif change == "staged":
        put(wt, "new.txt")
        g(wt, "add", "new.txt")
    else:
        (wt / "a.txt").unlink()
    assert kinds(wt) == ["uncommitted"]
    assert cli(wt).returncode == 1


def test_untracked_is_found_even_if_the_config_hides_it(repo, wt):
    g(repo, "config", "status.showUntrackedFiles", "no")
    put(wt, "new.txt")
    assert kinds(wt) == ["uncommitted"]


def test_ignored_files_are_lost(wt):
    put(wt, "secret/only copy.bin")
    item = losses(wt)["ignored"]
    assert item["detail"].endswith("e.g. secret/only copy.bin")
    assert kinds(wt) == ["ignored"]


def test_a_file_ignored_by_the_global_list_is_lost_too(tmp_path, wt):
    excludes = put(tmp_path, "global-ignore", "*.local\n")
    g(wt, "config", "core.excludesFile", str(excludes))
    put(wt, "notes.local")
    assert kinds(wt) == ["ignored"]


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_a_change_that_status_skips_is_lost(wt, flag):
    g(wt, "update-index", flag, "a.txt")
    assert kinds(wt) == []  # flagged but unchanged: nothing to lose
    put(wt, "a.txt", "hidden change\n")
    assert g(wt, "status", "--porcelain") == ""  # the reason this check exists
    assert kinds(wt) == ["hidden"]


def test_a_file_absent_in_a_sparse_checkout_is_not_a_loss(wt):
    g(wt, "update-index", "--skip-worktree", "a.txt")
    (wt / "a.txt").unlink()
    assert kinds(wt) == []


@POSIX
def test_a_hidden_symlink_change_is_lost(wt):
    (wt / "link").symlink_to("a.txt")
    g(wt, "add", "link")
    g(wt, "commit", "-q", "-m", "link")
    g(wt, "update-index", "--assume-unchanged", "link")
    assert "hidden" not in kinds(wt)
    (wt / "link").unlink()
    (wt / "link").symlink_to("elsewhere")
    assert "hidden" in kinds(wt)


def test_an_untracked_repository_inside_is_its_own_loss(wt):
    inner = wt / "inner repo"
    inner.mkdir()
    g(inner, "init", "-q")
    commit(inner, "work.txt")
    assert kinds(wt) == ["nested-repo"]


def test_submodules_are_never_safe(tmp_path, repo, wt):
    other = tmp_path / "library"
    other.mkdir()
    g(other, "init", "-q")
    commit(other, "lib.txt")
    g(wt, "submodule", "add", "-q", str(other), "lib")
    g(wt, "commit", "-q", "-m", "submodule")
    g(repo, "merge", "-q", "work")
    r = w.examine(wt)
    assert r["state"] == w.UNREADABLE and "submodules (lib)" in r["reason"]
    g(wt, "submodule", "deinit", "-q", "-f", "lib")  # the clone stays in the worktree's git data
    r = w.examine(wt)
    assert r["state"] == w.UNREADABLE and "submodules" in r["reason"]
    assert cli(wt).returncode == 3


@pytest.mark.parametrize("gitmodules", [True, False])
@pytest.mark.parametrize("flagged", [False, True])
def test_content_in_the_folder_of_a_submodule_not_initialized_is_lost(repo, wt, gitmodules, flagged):
    g(wt, "update-index", "--add", "--cacheinfo", f"160000,{g(wt, 'rev-parse', 'HEAD')},vendor/lib")
    if gitmodules:
        put(wt, ".gitmodules", '[submodule "vendor/lib"]\n\tpath = vendor/lib\n\turl = ../lib\n')
        g(wt, "add", ".gitmodules")
    (wt / "vendor" / "lib").mkdir(parents=True)
    g(wt, "commit", "-q", "-m", "gitlink")
    g(repo, "merge", "-q", "work")
    assert kinds(wt) == []  # the empty folder of a submodule holds nothing
    if flagged:  # with this flag, git status does not even show a file that took the place of the folder
        g(wt, "update-index", "--skip-worktree", "vendor/lib")
        (wt / "vendor" / "lib").rmdir()
        put(wt, "vendor/lib", "only copy")
    else:
        put(wt, "vendor/lib/only copy")
    assert g(wt, "status", "--porcelain") == ""  # the reason this check exists
    assert kinds(wt) == ["submodule-files"]
    assert losses(wt)["submodule-files"]["detail"].endswith("e.g. vendor/lib")
    assert cli(wt).returncode == 1


def inner_repository(folder):
    folder.mkdir(parents=True)
    g(folder, "init", "-q")
    commit(folder, "work.txt")


@pytest.mark.parametrize("shape", ["repository", "commits only", "git file", "broken .git folder", "nothing but .git"])
@pytest.mark.parametrize("where", ["build/engine-fork", "node_modules/a/engine-fork", "plain/engine.import"])
def test_a_folder_with_its_own_git_is_never_noise(repo, wt, shape, where):
    ignore(repo, "build/")
    inner = wt / where
    if shape == "repository":
        inner_repository(inner)
    elif shape == "commits only":
        inner.mkdir(parents=True)
        g(inner, "init", "-q")
        g(inner, "commit", "-q", "--allow-empty", "-m", "only here")
    elif shape == "git file":
        put(inner, ".git", "gitdir: /does/not/exist\n")
        put(inner, "only copy")
    elif shape == "broken .git folder":
        put(inner, ".git/only copy")
        put(inner, "work.txt")
    else:
        put(inner, ".git/only copy")
    r = w.examine(wt)
    assert [item["kind"] for item in r["losses"]] == ["nested-repo"] and r["state"] == w.LOSES, r
    assert r["losses"][0]["detail"] == f"1 repositor(ies) inside the worktree, e.g. {where}/"
    assert r["notes"] == []  # nothing of it was counted as noise
    assert cli(wt).returncode == 1


def test_a_repository_inside_a_folder_of_tracked_files_is_lost(repo, wt):
    commit(wt, "lib/f.txt")
    g(repo, "merge", "-q", "work")
    g(wt / "lib", "init", "-q")
    g(wt / "lib", "add", "f.txt")
    g(wt / "lib", "commit", "-q", "-m", "history only here")
    assert g(wt, "status", "--porcelain", "--ignored") == ""
    assert kinds(wt) == ["nested-repo"]
    put(wt, "lib/f.txt", "changed")
    assert kinds(wt) == ["uncommitted", "nested-repo"]


def test_a_walk_that_cannot_read_is_not_silent(tmp_path):
    with pytest.raises(OSError):
        w.nested_repositories(tmp_path / "gone")


# ---- noise

@pytest.mark.parametrize("rel", [
    ".godot/editor/a setting.cfg", "node_modules/x/index.js", "pkg/__pycache__/m.pyc", "sub/build/out.o",
    ".venv/bin/python", ".pytest_cache/v", ".DS_Store", "deep/er/.DS_Store", ".tempos.tsv", "tests/.tempos.tsv",
    "build_info.txt",
])
def test_ignored_caches_and_generated_files_are_noise(repo, wt, rel):
    ignore(repo, "build/", ".venv/", ".pytest_cache/", ".DS_Store", ".tempos.tsv", "build_info.txt")
    put(wt, rel)
    r = w.examine(wt)
    assert r["state"] == w.SAFE and r["notes"] == [f"1 path(s) skipped as noise, e.g. {rel}"]


@pytest.mark.parametrize("rel", ["a.png.import", "a.gd.uid", "table.en.translation"])
@pytest.mark.parametrize("ignored", [False, True])
def test_generated_endings_are_noise_untracked_or_ignored(repo, wt, rel, ignored):
    if ignored:
        ignore(repo, rel)
    put(wt, rel)
    assert kinds(wt) == []


@pytest.mark.parametrize("rel", ["a.png.import", "a.gd.uid", "build/tracked.o", "build_info.txt"])
def test_a_tracked_file_with_changes_is_never_noise(repo, wt, rel):
    commit(wt, rel, "one")
    g(repo, "merge", "-q", "work")
    put(wt, rel, "two")
    assert kinds(wt) == ["uncommitted"]


@pytest.mark.parametrize("rel", ["my_build_info.txt", "build_info.txt.bak", "old.tempos.tsv", "a.imports",
                                 "rebuild/out.o", "build", "node_modules.zip", "Build/out.o"])
def test_a_look_alike_of_a_noise_name_is_lost(repo, wt, rel):
    ignore(repo, rel)
    put(wt, rel)
    assert kinds(wt) == ["ignored"]


@pytest.mark.parametrize("rel", ["build_info.txt", ".tempos.tsv", "build/notes.md", "node_modules.d/x"])
def test_a_noise_name_that_git_does_not_ignore_is_lost(wt, rel):
    put(wt, rel)
    assert kinds(wt) == ["uncommitted"]


def test_noise_can_be_added_and_the_defaults_dropped(repo, wt):
    ignore(repo, "out/", "stamp", "*.tmp")
    for rel in ("out/x", "stamp", "q.tmp"):
        put(wt, rel)
    assert cli(wt).returncode == 1
    added = ["--noise-dir", "out", "--noise-file", "stamp", "--noise-suffix", ".tmp"]
    assert cli(wt, *added).returncode == 0
    for flag in range(0, len(added), 2):  # each flag matters on its own
        assert cli(wt, *added[:flag], *added[flag + 2:]).returncode == 1
    put(wt, "a.uid")
    assert cli(wt, *added).returncode == 0
    assert cli(wt, *added, "--no-default-noise").returncode == 1


@pytest.mark.parametrize("flag", ["--noise-dir", "--noise-file", "--noise-suffix"])
@pytest.mark.parametrize("value", ["", "a/b"])
def test_a_noise_value_that_matches_all_or_nothing_is_a_usage_error(wt, flag, value):
    r = cli(wt, flag, value)
    assert r.returncode == 2 and flag in r.stderr and "SAFE" not in r.stdout


# ---- commits

def test_commits_only_on_the_worktree_branch_are_lost(wt):
    sha = commit(wt, "b.txt")
    item = losses(wt)["commits"]
    assert item["detail"] == f"1 commit(s) neither on main nor on any remote, e.g. {sha[:12]}"
    assert kinds(wt) == ["commits"]


def test_commits_merged_into_main_are_not_lost(repo, wt):
    commit(wt, "b.txt")
    g(repo, "merge", "-q", "work")
    assert kinds(wt) == []


def test_commits_on_a_remote_are_not_lost(tmp_path, repo, wt):
    remote = tmp_path / "remote.git"
    g(tmp_path, "init", "-q", "--bare", str(remote))
    g(repo, "remote", "add", "origin", str(remote))
    commit(wt, "b.txt")
    assert kinds(wt) == ["commits"]
    g(wt, "push", "-q", "origin", "work")
    assert kinds(wt) == []


@pytest.mark.parametrize("content", ["new\n", b"\x00\x01\x02", ""])
def test_a_copy_of_the_commit_on_main_does_not_make_it_saved(repo, wt, content):
    commit(repo, "other.txt")  # main moved, so the cherry-pick gets another id
    sha = commit(wt, "b.bin", content, "mine")
    g(repo, "cherry-pick", "work")
    assert kinds(wt) == ["commits"]
    assert losses(wt)["commits"]["detail"] == f"1 commit(s) neither on main nor on any remote, e.g. {sha[:12]}"


BLOCK = "".join(f"{word}\n" for word in ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta"))


def edited_elsewhere(repo, wt, base, mine, theirs):
    """The worktree and main change the same file, each in its own way."""
    commit(repo, "data.txt", base)
    g(wt, "merge", "-q", "main")
    commit(wt, "data.txt", mine, "mine")
    commit(repo, "data.txt", theirs, "theirs")


@pytest.mark.parametrize("detached", [False, True])
def test_the_same_lines_changed_in_another_place_are_another_change(repo, wt, detached):
    if detached:
        g(wt, "checkout", "-q", "--detach")
        commit(repo, "data.txt", "")
        g(wt, "merge", "-q", "main")
    base = BLOCK + "middle\n" + BLOCK
    changed = BLOCK.replace("delta", "DELTA")
    edited_elsewhere(repo, wt, base, changed + "middle\n" + BLOCK, BLOCK + "middle\n" + changed)
    assert "commits" in kinds(wt) and cli(wt).returncode == 1


CONTEXT_SETTINGS = {
    "diff options": {"GIT_DIFF_OPTS": "-u0"},
    "inline config": {"GIT_CONFIG_PARAMETERS": "'diff.context'='0'"},
    "counted config": {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "diff.context", "GIT_CONFIG_VALUE_0": "0"},
    "repository config": {},
}


@pytest.mark.parametrize("setting", CONTEXT_SETTINGS)
def test_no_diff_context_setting_makes_a_commit_saved(repo, wt, monkeypatch, setting):
    lines = [f"line {n}\n" for n in range(30)]
    mine, theirs = list(lines), list(lines)
    mine.insert(5, "added\n")
    theirs.insert(20, "added\n")
    edited_elsewhere(repo, wt, "".join(lines), "".join(mine), "".join(theirs))
    if setting == "repository config":
        g(repo, "config", "diff.context", "0")
    for name, value in CONTEXT_SETTINGS[setting].items():
        monkeypatch.setenv(name, value)
    assert "commits" in kinds(wt) and cli(wt).returncode == 1


def test_an_empty_commit_is_lost(repo, wt):
    g(repo, "commit", "-q", "--allow-empty", "-m", "empty on main")
    g(wt, "commit", "-q", "--allow-empty", "-m", "a message worth keeping")
    assert kinds(wt) == ["commits"]


def test_a_merge_resolved_by_hand_is_lost(repo, wt):
    commit(wt, "a.txt", "theirs\n")
    commit(repo, "a.txt", "ours\n")
    g(wt, "merge", "main", ok=(1,))
    put(wt, "a.txt", "resolved by hand\n")
    g(wt, "commit", "-q", "-am", "merge")
    g(repo, "cherry-pick", "-X", "theirs", "work~1")  # the other parent's change is on main in another shape
    assert kinds(wt) == ["commits"]


def test_another_main_branch(tmp_path, repo, wt):
    commit(wt, "b.txt")
    g(repo, "branch", "trunk", "work")
    assert kinds(wt) == ["commits"]
    assert kinds(wt, base="trunk") == []
    assert cli(wt, "--base", "trunk").returncode == 0


def test_master_and_origin_head_are_found(tmp_path, repo, wt):
    g(repo, "branch", "-m", "main", "master")
    assert kinds(wt) == []
    g(repo, "branch", "-m", "master", "trunk")
    r = w.examine(wt)
    assert r["state"] == w.UNREADABLE and "--base" in r["reason"]
    g(repo, "update-ref", "refs/remotes/origin/trunk", "trunk")
    g(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    assert kinds(wt) == []


def test_a_base_that_does_not_exist_is_not_verified(wt):
    put(wt, "new.txt")
    r = w.examine(wt, base="nope")
    assert r["state"] == w.UNREADABLE and "'nope'" in r["reason"]
    assert [item["kind"] for item in r["losses"]] == ["uncommitted"]  # what was found is still said
    assert cli(wt, "--base", "nope").returncode == 3


def test_detached_head_with_commits_no_ref_reaches_is_lost(wt):
    g(wt, "checkout", "-q", "--detach")
    assert kinds(wt) == []
    sha = commit(wt, "c.txt")
    assert kinds(wt) == ["commits", "detached"]
    assert losses(wt)["detached"]["save"].endswith(f"branch rescue/{sha[:12]} HEAD")


@pytest.mark.parametrize("keeper", ["branch", "tag"])
def test_detached_head_kept_by_a_ref_is_not_called_detached(wt, keeper):
    g(wt, "checkout", "-q", "--detach")
    commit(wt, "c.txt")
    g(wt, keeper, "keeps-it")
    assert kinds(wt) == ["commits"]


def test_another_detached_worktree_is_not_a_ref(tmp_path, repo, wt):
    g(wt, "checkout", "-q", "--detach")
    sha = commit(wt, "c.txt")
    g(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "twin"), sha)
    for r in w.scan(repo):
        assert "detached" in [item["kind"] for item in r["losses"]], r


# ---- stashes

def stash(cwd, *extra):
    put(cwd, "a.txt", "to stash\n")
    g(cwd, "stash", "push", "-q", *extra)
    return g(cwd, "rev-parse", "refs/stash")


@pytest.mark.parametrize("extra", [(), ("-m", "my label")])
def test_a_stash_made_on_the_worktree_branch_is_lost(wt, extra):
    sha = stash(wt, *extra)
    item = losses(wt)["stash"]
    assert sha[:12] in item["detail"] and item["save"].endswith(f"branch rescue/stash-{sha[:12]} {sha}")
    assert kinds(wt) == ["stash"]


@pytest.mark.parametrize("encoding", ["ISO-8859-1", "UTF-16"])
def test_the_log_encoding_does_not_hide_a_stash(repo, tmp_path, encoding):
    path = tmp_path / "accented"
    g(repo, "worktree", "add", "-q", "-b", "caf\u00e9", str(path))
    stash(path)
    g(repo, "config", "i18n.logOutputEncoding", encoding)
    assert kinds(path) == ["stash"]


def test_a_stash_of_another_branch_is_only_a_note(repo, wt):
    g(repo, "checkout", "-q", "-b", "work-2")  # starts like "work", is another branch
    stash(repo)
    r = w.examine(wt)
    assert r["state"] == w.SAFE and r["notes"] == ["1 other stash(es) in the repository: the removal keeps them"]


def test_a_stash_on_a_commit_that_exists_only_here_is_lost(wt):
    g(wt, "checkout", "-q", "--detach")
    commit(wt, "c.txt")
    stash(wt)
    assert "stash" in kinds(wt)


def test_a_stash_a_branch_keeps_is_not_lost(wt):
    sha = stash(wt)
    g(wt, "branch", "keeps", sha)
    assert kinds(wt) == []


# ---- operations in progress

@pytest.mark.parametrize("operation", ["merge", "rebase", "rebase --apply", "cherry-pick", "revert", "am"])
def test_an_unfinished_operation_is_lost(tmp_path, repo, wt, operation):
    first = commit(wt, "a.txt", "mine\n")
    commit(wt, "a.txt", "mine again\n")
    commit(repo, "a.txt", "main\n")
    if operation == "revert":
        g(wt, "revert", "--no-edit", first, ok=(1,))
    elif operation == "cherry-pick":
        g(wt, "cherry-pick", "main", ok=(1,))
    elif operation == "am":
        patch = put(tmp_path, "p.patch", g(repo, "format-patch", "-1", "main", "--stdout") + "\n")
        g(wt, "am", str(patch), ok=(1, 128))
    else:
        g(wt, *operation.split(), "main", ok=(1,))
    operation = operation.split()[0]
    item = losses(wt)["operation"]
    assert item["detail"] == f"unfinished {operation}"
    assert f" {operation} --continue" in item["save"]


# ---- the save commands work

@POSIX
def test_the_save_commands_clear_or_save_each_loss(tmp_path, repo):
    remote = tmp_path / "remote.git"
    g(tmp_path, "init", "-q", "--bare", str(remote))
    g(repo, "remote", "add", "origin", str(remote))
    path = tmp_path / "a work tree"
    g(repo, "worktree", "add", "-q", "-b", "work", str(path))
    stash(path)
    sh(losses(path)["stash"]["save"])
    assert kinds(path) == []
    put(path, "new file.txt")
    sh(losses(path)["uncommitted"]["save"])
    sh(losses(path)["commits"]["save"])
    assert kinds(path) == []
    g(path, "checkout", "-q", "--detach")
    commit(path, "c.txt")
    sh(losses(path)["detached"]["save"])
    sh(losses(path)["commits"]["save"])
    assert kinds(path) == []


@POSIX
def test_the_archive_commands_hold_the_files(tmp_path, repo, wt):
    put(wt, "secret/only copy.bin")
    inner = wt / "inner repo"
    inner.mkdir()
    g(inner, "init", "-q")
    put(inner, "work.txt")
    g(wt, "update-index", "--assume-unchanged", "a.txt")
    put(wt, "a.txt", "hidden change\n")
    g(wt, "update-index", "--add", "--cacheinfo", f"160000,{g(wt, 'rev-parse', 'HEAD')},vendor/lib")
    put(wt, "vendor/lib/only copy")
    found = losses(wt)
    for kind, member in (("ignored", "secret/only copy.bin"), ("nested-repo", "inner repo/work.txt"),
                         ("hidden", "a.txt"), ("submodule-files", "vendor/lib/only copy")):
        sh(found[kind]["save"])
        archive = tmp_path / f"wt.{kind.split('-')[0]}.tar.gz"
        with tarfile.open(archive) as tar:
            assert member in tar.getnames(), (kind, tar.getnames())


@POSIX
def test_without_a_remote_the_save_command_writes_a_bundle(tmp_path, repo, wt):
    sha = commit(wt, "b.txt")
    sh(losses(wt)["commits"]["save"])
    assert sha in g(repo, "bundle", "list-heads", str(tmp_path / "wt.bundle"))


# ---- not a worktree, unreadable

def not_measured(path, phrase):
    r = w.examine(path)
    assert r["state"] == w.NOT_A_WORKTREE and phrase in r["reason"] and r["losses"] == [] and r["notes"] == []
    out = cli(path)
    assert out.returncode == 2, out.stdout + out.stderr
    assert out.stdout.startswith(f"NOT-A-WORKTREE  {path}\n")
    assert "save:" not in out.stdout and "0 SAFE" in out.stdout


@pytest.mark.parametrize("where", ["plain", "secret/plain"])
@pytest.mark.parametrize("dirty", [False, True])
def test_a_folder_inside_a_repository_is_not_a_worktree(repo, where, dirty):
    if dirty:
        put(repo, "a.txt", "someone else's work")
    put(repo / where, "only copy.txt")
    not_measured(repo / where, "a folder inside the work tree")


def test_a_subfolder_of_a_worktree_is_not_a_worktree(wt):
    put(wt, "sub/x")
    not_measured(wt / "sub", "a folder inside the work tree")


def test_a_folder_outside_any_repository_is_not_a_worktree(tmp_path):
    put(tmp_path, "loose/x")
    not_measured(tmp_path / "loose", "not inside any git repository")


def test_a_git_directory_and_a_bare_repository_are_not_worktrees(tmp_path, repo):
    not_measured(repo / ".git", "not a work tree")
    g(tmp_path, "init", "-q", "--bare", str(tmp_path / "bare.git"))
    not_measured(tmp_path / "bare.git", "not a work tree")


def test_an_inherited_git_dir_does_not_change_the_answer(repo, wt, monkeypatch):
    put(repo, "secret/plain/x")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    assert w.examine(repo / "secret" / "plain")["state"] == w.NOT_A_WORKTREE
    put(wt, "new.txt")
    assert kinds(wt) == ["uncommitted"]


@pytest.mark.parametrize("make, phrase", [("missing", "does not exist"), ("file", "not a folder")])
def test_a_path_that_is_not_a_folder_is_unreadable(tmp_path, make, phrase):
    path = tmp_path / "thing"
    if make == "file":
        path.write_text("x")
    r = w.examine(path)
    assert r["state"] == w.UNREADABLE and phrase in r["reason"]
    assert cli(path).returncode == 3


def test_a_worktree_whose_git_data_is_gone_is_unreadable(wt):
    (wt / ".git").unlink()  # Windows marks it hidden, and a hidden file cannot be opened for writing
    (wt / ".git").write_text("gitdir: /does/not/exist\n")
    assert w.examine(wt)["state"] == w.UNREADABLE


def test_a_broken_index_is_unreadable(repo, wt):
    (repo / ".git" / "worktrees" / "wt" / "index").write_bytes(b"broken")
    assert w.examine(wt)["state"] == w.UNREADABLE and cli(wt).returncode == 3


@pytest.mark.skipif(sys.platform == "win32" or getattr(os, "geteuid", lambda: 0)() == 0,
                    reason="needs a folder the user cannot open")
def test_a_folder_git_cannot_open_is_unreadable_not_safe(wt):
    put(wt, "locked/only copy")
    (wt / "locked").chmod(0)
    try:
        r = w.examine(wt)
        assert r["state"] == w.UNREADABLE and "could not read part" in r["reason"]
    finally:
        (wt / "locked").chmod(0o755)


def test_an_answer_of_git_in_an_unknown_form_is_unreadable(wt, monkeypatch):
    real = w.git
    monkeypatch.setattr(w, "git", lambda cwd, *a, **kw: "one field" if a[0] == "stash" else real(cwd, *a, **kw))
    put(wt, "new.txt")
    r = w.examine(wt)
    assert r["state"] == w.UNREADABLE and [item["kind"] for item in r["losses"]] == ["uncommitted"]


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("dirty", [False, True])
def test_the_main_checkout_is_not_a_worktree(repo, tmp_path, linked, dirty):
    if linked:
        g(repo, "worktree", "add", "-q", "-b", "other", str(tmp_path / "other"))
    if dirty:
        put(repo, "new.txt")
    not_measured(repo, "the main checkout of a repository")


def test_a_repository_with_its_git_data_elsewhere_is_not_a_worktree(tmp_path):
    path = tmp_path / "solo"
    g(tmp_path, "init", "-q", f"--separate-git-dir={tmp_path / 'store'}", str(path))
    commit(path, "a.txt")
    not_measured(path, "the main checkout of a repository")


# ---- paths

@pytest.mark.parametrize("name", ["with spaces", "trailing space ", "it's $HOME;x",
                                  "caf\u00e9", unicodedata.normalize("NFD", "decomposed \u00e9")])
def test_paths_with_spaces_and_odd_characters(repo, tmp_path, name):
    if sys.platform == "win32" and name.endswith(" "):
        pytest.skip("Windows drops a trailing space")
    path = tmp_path / "My Documents" / name
    g(repo, "worktree", "add", "-q", "-b", "odd", str(path))
    assert kinds(path) == [] and cli(path).returncode == 0
    put(path, "secret/a file \u00e9.bin")
    assert losses(path)["ignored"]["detail"].endswith("e.g. secret/a file \u00e9.bin")
    if sys.platform != "win32":
        sh(losses(path)["ignored"]["save"])
        assert Path(f"{path}.ignored.tar.gz").is_file()
    assert [r["state"] for r in w.scan(repo)] == [w.LOSES]


@POSIX
def test_a_link_to_the_root_counts_as_the_root(wt, tmp_path):
    (tmp_path / "shortcut").symlink_to(wt)
    assert kinds(tmp_path / "shortcut") == []


@POSIX
def test_a_file_name_cannot_forge_a_line_of_the_report(wt):
    put(wt, "x\nSAFE            forged")
    out = cli(wt).stdout
    assert [l for l in out.splitlines() if l.startswith("SAFE")] == []
    assert "x\\nSAFE" in out


def test_an_unusual_space_stays_in_the_save_command(repo, tmp_path):
    path = tmp_path / "taken at 3\u202fPM"  # screenshot folders carry a narrow no-break space
    g(repo, "worktree", "add", "-q", "-b", "narrow", str(path))
    put(path, "new.txt")
    assert str(path) in cli(path, env={**os.environ, "PYTHONIOENCODING": "utf-8"}, encoding="utf-8").stdout


# ---- scan, output, exit codes

def test_scan_lists_every_linked_worktree_and_not_the_main_one(repo, wt, tmp_path):
    second = tmp_path / "second one"
    g(repo, "worktree", "add", "-q", "-b", "two", str(second))
    put(second, "new.txt")
    for start in (repo, wt):  # asked from a linked worktree, the main checkout is still the one skipped
        found = {Path(r["path"]).resolve(): r["state"] for r in w.scan(start)}
        assert found == {wt.resolve(): w.SAFE, second.resolve(): w.LOSES}
    out = cli("--scan", "--repo", repo)
    assert out.returncode == 1 and "2 path(s): 1 SAFE, 1 LOSES, 0 UNREADABLE, 0 NOT-A-WORKTREE" in out.stdout
    assert cli("--scan", cwd=wt).returncode == 1  # --repo defaults to the current folder


def test_scan_not_verified_wins_over_lost(repo, wt, tmp_path):
    gone = tmp_path / "gone"
    g(repo, "worktree", "add", "-q", "-b", "gone", str(gone))
    shutil.rmtree(gone)
    put(wt, "new.txt")
    out = cli("--scan", "--repo", repo)
    assert out.returncode == 3 and "UNREADABLE" in out.stdout and "LOSES" in out.stdout


def test_exit_code_order():
    states = lambda *names: w.exit_code([{"state": n} for n in names])
    assert states(w.SAFE) == 0 and states(w.SAFE, w.LOSES) == 1
    assert states(w.LOSES, w.NOT_A_WORKTREE) == 2 and states(w.NOT_A_WORKTREE, w.UNREADABLE, w.LOSES) == 3
    assert states() == 3


def test_scan_of_a_worktree_that_lost_its_git_file_does_not_measure_the_parent(repo):
    path = repo / "secret" / "agent"
    g(repo, "worktree", "add", "-q", "-b", "orphan", str(path))
    (path / ".git").unlink()
    (r,) = w.scan(repo)
    assert r["state"] == w.NOT_A_WORKTREE and r["losses"] == []
    assert "git still lists this path" in r["notes"][0]
    assert cli("--scan", "--repo", repo).returncode == 2


@pytest.mark.parametrize("taken_by", ["its own repository", "a worktree of another repository"])
def test_scan_of_a_path_taken_over_by_another_repository_is_unreadable(repo, wt, tmp_path, taken_by):
    shutil.rmtree(wt)
    if taken_by == "its own repository":
        wt.mkdir()
        g(wt, "init", "-q")
        commit(wt, "a.txt")
    else:
        other = tmp_path / "other"
        other.mkdir()
        g(other, "init", "-q")
        commit(other, "a.txt")
        g(other, "worktree", "add", "-q", "-b", "theirs", str(wt))
    (r,) = w.scan(repo)
    assert r["state"] == w.UNREADABLE and "another repository" in r["reason"]


def test_scan_with_nothing_to_examine_is_not_ok(repo):
    out = cli("--scan", "--repo", repo)
    assert out.returncode == 3 and "NOT_VERIFIED" in out.stderr
    out = cli("--scan", "--repo", repo, "--json")
    assert out.returncode == 3 and json.loads(out.stdout) == []


def test_scan_of_something_that_is_not_a_repository_is_not_verified(tmp_path):
    out = cli("--scan", "--repo", tmp_path)
    assert out.returncode == 3 and "NOT_VERIFIED" in out.stderr


def test_scan_takes_the_noise_flags_and_the_base(repo, wt):
    put(wt, "q.tmp")
    assert cli("--scan", "--repo", repo).returncode == 1
    assert cli("--scan", "--repo", repo, "--noise-suffix", ".tmp").returncode == 0
    assert cli("--scan", "--repo", repo, "--noise-suffix", ".tmp", "--base", "nope").returncode == 3


def test_scan_ignores_an_inherited_git_dir(repo, wt, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    g(other, "init", "-q")
    commit(other, "x")
    out = cli("--scan", "--repo", repo, "--json", env={**os.environ, "GIT_DIR": str(other / ".git")})
    assert [Path(r["path"]).resolve() for r in json.loads(out.stdout)] == [wt.resolve()], out.stderr


def test_json_output(wt):
    put(wt, "new.txt")
    out = cli(wt, "--json")
    (r,) = json.loads(out.stdout)
    assert out.returncode == 1 and r["state"] == "LOSES" and r["path"] == str(wt)
    assert set(r["losses"][0]) == {"kind", "detail", "save"}


@pytest.mark.parametrize("args", [(), ("x", "--scan"), ("x", "--repo", "y")])
def test_usage_errors(args):
    assert cli(*args).returncode == 2


# ---- read only

def snapshot(root):
    return {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted(Path(root).rglob("*")) if p.is_file() and not p.is_symlink()}


def test_nothing_is_written(repo, wt, tmp_path):
    commit(wt, "b.txt")
    commit(repo, "c.txt")
    stash(wt)
    put(wt, "new.txt")
    g(wt, "update-index", "--assume-unchanged", ".gitignore")
    put(wt, ".gitignore", "secret/\nchanged\n")
    os.utime(wt / "a.txt", (1_000_000_000, 1_000_000_000))  # old stat in the index: plain status would rewrite it
    before = snapshot(tmp_path)
    w.examine(wt)
    w.examine(repo)
    w.scan(repo)
    assert snapshot(tmp_path) == before


def test_optional_locks_are_off_for_every_git_call(wt, monkeypatch):
    seen, real = [], subprocess.run

    def spy(args, **kw):
        seen.append(kw["env"])
        return real(args, **kw)

    monkeypatch.setattr(w.subprocess, "run", spy)
    assert w.examine(wt)["state"] == w.SAFE and seen
    assert {(e["GIT_OPTIONAL_LOCKS"], e["GIT_NO_LAZY_FETCH"]) for e in seen} == {("0", "1")}


def environments(monkeypatch, wt):
    """The environment of every git call made to examine `wt`."""
    seen, real = [], subprocess.run

    def spy(args, **kw):
        seen.append(kw["env"])
        return real(args, **kw)

    monkeypatch.setattr(w.subprocess, "run", spy)
    assert w.examine(wt)["state"] == w.SAFE and seen
    return seen


@pytest.mark.parametrize("name, value", [
    ("GIT_DIFF_OPTS", "-u0"), ("GIT_CONFIG_PARAMETERS", "'diff.context'='0'"), ("GIT_CONFIG_COUNT", "1"),
    ("GIT_CONFIG_KEY_0", "diff.context"), ("GIT_CONFIG_VALUE_0", "0"),
])
def test_settings_of_the_shell_do_not_reach_git(wt, monkeypatch, name, value):
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "diff.context")  # a count without its pair is an error for git
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "0")
    monkeypatch.setenv(name, value)
    assert [e for e in environments(monkeypatch, wt) if name in e] == []


def test_git_always_answers_in_the_c_locale(wt, monkeypatch):
    """Some messages of git are read to tell the answers apart; a translated git would change them."""
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("LANGUAGE", "de")
    assert {e["LC_ALL"] for e in environments(monkeypatch, wt)} == {"C"}


# ---- what lives only in the git data of the worktree, and what git must not be allowed to run or fetch

def object_id(cwd, rev):
    return g(cwd, "rev-parse", rev)


@pytest.mark.parametrize("ref", ["refs/worktree/kept", "refs/bisect/bad", "refs/rewritten/x",
                                 "refs/worktree/with nbsp"])
def test_a_commit_only_a_ref_of_the_worktree_keeps_is_lost(wt, ref):
    """These refs live in the git data of the worktree: removing the worktree deletes them, and the commit with them."""
    commit(wt, "n.txt")
    g(wt, "update-ref", ref, "HEAD")
    g(wt, "reset", "-q", "--hard", "HEAD~1")
    assert (Path(g(wt, "rev-parse", "--absolute-git-dir")) / ref).is_file()  # the premise
    assert kinds(wt) == ["worktree-ref"]
    save = w.examine(wt)["losses"][0]["save"]
    sh(save)  # the save command works, and the removal is then safe
    assert kinds(wt) == []
    assert g(wt, "rev-parse", "tags/rescue/" + ref.removeprefix("refs/") + "-" + g(wt, "rev-parse", ref)[:8]) == g(wt, "rev-parse", ref)
    assert subprocess.run(["sh", "-c", save], capture_output=True).returncode != 0  # a second run does not overwrite


@pytest.mark.parametrize("what", ["blob", "tag"])
def test_an_object_only_a_ref_of_the_worktree_keeps_is_lost(wt, what):
    """The ref may point at a file or an annotated tag: that object goes away with it."""
    if what == "blob":
        oid = subprocess.run(["git", "-C", str(wt), "hash-object", "-w", "--stdin"], input=b"only here\n",
                             check=True, capture_output=True).stdout.decode().strip()
    else:
        g(wt, "tag", "-a", "-m", "text only this tag has", "tmp", "HEAD")
        oid = object_id(wt, "tmp")
        g(wt, "tag", "-d", "tmp")
    g(wt, "update-ref", "refs/worktree/kept", oid)
    assert kinds(wt) == ["worktree-ref"]


@pytest.mark.parametrize("outside", ["branch", "tag", "remote"])
def test_a_ref_of_the_worktree_whose_commit_is_kept_elsewhere_is_not_a_loss(wt, outside):
    commit(wt, "n.txt")
    elsewhere = {"branch": "refs/heads/keeps", "tag": "refs/tags/keeps", "remote": "refs/remotes/origin/keeps"}[outside]
    g(wt, "update-ref", elsewhere, "HEAD")
    g(wt, "update-ref", "refs/worktree/kept", "HEAD")
    g(wt, "reset", "-q", "--hard", "HEAD~1")
    assert kinds(wt) == []


def test_a_ref_of_the_worktree_of_the_main_checkout_is_not_counted_here(repo, wt):
    """The per-worktree refs of the main checkout live in its own git data: removing this worktree leaves them."""
    commit(repo, "p.txt")
    g(repo, "update-ref", "refs/worktree/of-main", "HEAD")
    g(repo, "reset", "-q", "--hard", "HEAD~1")
    assert kinds(wt) == []


def test_a_bare_repository_in_an_ignored_folder_is_its_own_loss(repo, wt):
    """git does not see a bare repository as a repository: it lists its files one by one, and noise hides them."""
    ignore(repo, "build/")
    bare = wt / "build" / "copy.git"
    bare.parent.mkdir()
    g(repo, "clone", "-q", "--bare", str(repo), str(bare))
    r = w.examine(wt)
    assert [i["kind"] for i in r["losses"]] == ["nested-repo"] and r["state"] == w.LOSES, r
    assert r["losses"][0]["detail"].endswith("e.g. build/copy.git/")
    assert r["notes"] == []


def test_a_plain_folder_in_an_ignored_folder_stays_noise(repo, wt):
    ignore(repo, "build/")
    put(wt, "build/objects/x.o")
    put(wt, "build/HEAD")  # two of the three names of a bare repository: refs/ is missing
    put(wt, "build/other/refs/y")
    put(wt, "build/other/HEAD")
    assert kinds(wt) == []


# A history that git is told to read differently must not hide a commit that exists only here.

def hidden_history(repo, tmp_path):
    """A worktree commit, and a main that moved on."""
    path = tmp_path / "wt2"
    g(repo, "worktree", "add", "-q", "-b", "other", str(path))
    commit(path, "w.txt", "only here\n")
    commit(repo, "m.txt", "main moves\n")
    return path


def test_git_replace_does_not_hide_a_commit(repo, tmp_path):
    path = hidden_history(repo, tmp_path)
    g(repo, "replace", "--graft", object_id(repo, "main"), object_id(repo, "main~1"), object_id(path, "HEAD"))
    assert g(path, "rev-list", "HEAD", "--not", "main") == ""  # the premise: with replace on, nothing is left
    assert kinds(path) == ["commits"]


def test_the_grafts_file_does_not_hide_a_commit(repo, tmp_path):
    path = hidden_history(repo, tmp_path)
    (repo / ".git" / "info" / "grafts").write_text(
        " ".join([object_id(repo, "main"), object_id(repo, "main~1"), object_id(path, "HEAD")]) + "\n")
    assert kinds(path) == ["commits"]


def test_an_inherited_graft_file_does_not_hide_a_commit(repo, tmp_path, monkeypatch):
    path = hidden_history(repo, tmp_path)
    grafts = tmp_path / "grafts"
    grafts.write_text(" ".join([object_id(repo, "main"), object_id(repo, "main~1"), object_id(path, "HEAD")]) + "\n")
    monkeypatch.setenv("GIT_GRAFT_FILE", str(grafts))
    assert g(path, "rev-list", "HEAD", "--not", "main") == ""  # the premise
    assert kinds(path) == ["commits"]


def test_a_shallow_clone_still_loses_a_commit_that_exists_only_here(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    g(origin, "init", "-q")
    for n in (1, 2, 3):
        commit(origin, "a.txt", f"{n}\n", f"c{n}")
    clone = tmp_path / "shallow"
    g(tmp_path, "clone", "-q", "--depth=1", f"file://{origin}", str(clone))
    assert g(clone, "rev-parse", "--is-shallow-repository") == "true"  # the premise
    path = tmp_path / "wt2"
    g(clone, "worktree", "add", "-q", "-b", "other", str(path))
    commit(path, "b.txt", "b\n")
    assert kinds(path) == ["commits"]


def test_an_orphan_branch_that_repeats_part_of_main_is_lost(repo, tmp_path):
    path = tmp_path / "wt2"
    g(repo, "worktree", "add", "-q", "-b", "other", str(path))
    g(path, "checkout", "-q", "--orphan", "loose")
    g(path, "rm", "-q", "-f", ".gitignore")
    g(path, "commit", "-q", "-m", "only a.txt, the same as main")
    assert g(path, "merge-base", "main", "HEAD", ok=(1,)) == ""  # the premise: no common ancestor
    assert kinds(path) == ["commits"]


# git must not run what the repository says to run, nor fetch, nor hide its own error.

def test_status_does_not_run_the_fsmonitor_hook_of_the_repository(repo, tmp_path):
    mark = tmp_path / "mark"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch '{mark}'\n")
    hook.chmod(0o755)
    path = tmp_path / "wt2"
    g(repo, "worktree", "add", "-q", "-b", "other", str(path))
    g(repo, "config", "core.fsmonitor", str(hook))  # after `worktree add`: its checkout runs the hook too
    assert w.examine(path)["state"] == w.SAFE
    assert not mark.exists()
    g(path, "status")
    assert mark.exists()  # the premise: the hook runs on a plain status


def test_the_stash_list_does_not_run_gpg_and_its_lines_are_not_stashes(repo, tmp_path):
    mark = tmp_path / "mark"
    gpg = tmp_path / "gpg.sh"
    gpg.write_text(f"#!/bin/sh\ntouch '{mark}'\necho 'gpg: one line' >&2\necho 'gpg: another' >&2\nexit 1\n")
    gpg.chmod(0o755)
    path = tmp_path / "wt2"
    g(repo, "worktree", "add", "-q", "-b", "other", str(path))
    put(repo, "a.txt", "changed\n")
    g(repo, "stash", "push", "-q")
    header, message = subprocess.run(["git", "-C", str(repo), "cat-file", "commit", "refs/stash"],
                                     capture_output=True, text=True, check=True).stdout.split("\n\n", 1)
    block = "-----BEGIN PGP " + "SIGNATURE-----\n x\n -----END PGP " + "SIGNATURE-----"  # in pieces on purpose
    signed = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
                            input=f"{header}\ngpgsig {block}\n\n{message}".encode(),
                            capture_output=True, check=True).stdout.decode().strip()
    g(repo, "stash", "drop", "-q")
    g(repo, "stash", "store", "-m", "signed", signed)
    g(repo, "config", "log.showSignature", "true")
    g(repo, "config", "gpg.program", str(gpg))
    r = w.examine(path)
    assert r["state"] == w.SAFE and r["notes"] == ["1 other stash(es) in the repository: the removal keeps them"], r
    assert not mark.exists()
    assert len(g(path, "stash", "list").splitlines()) > 1  # the premise: gpg's lines enter a plain list
    assert mark.exists()


def test_the_error_of_git_is_in_the_message(repo, tmp_path):
    """With a graft file git opens its stderr with a block of hints: cutting the message short hid the cause."""
    path = tmp_path / "wt2"
    g(repo, "worktree", "add", "-q", "-b", "other", str(path))
    head = commit(path, "b.txt")
    (repo / ".git" / "objects" / head[:2] / head[2:]).unlink()
    r = w.examine(path)
    assert r["state"] == w.UNREADABLE and "bad object" in r["reason"], r
