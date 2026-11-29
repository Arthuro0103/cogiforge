#!/usr/bin/env python3
"""worktree_check.py: if I `git worktree remove --force` this worktree, do I lose anything? Stdlib only.

    python3 tools/worktree_check.py <worktree> [--base REF] [--json]
    python3 tools/worktree_check.py --scan [--repo PATH]     every linked worktree of that repository
    noise: [--noise-dir NAME] [--noise-file NAME] [--noise-suffix END] [--no-default-noise]

The failure behind it: `git status` does not show ignored files, and removing a worktree deletes them without a word.
A folder that looks clean can hold the only copy of something. "Is this branch ahead?" is a different question.

States (NOT-A-WORKTREE and UNREADABLE are never SAFE):
  SAFE            none of the losses below was found
  LOSES           something would be lost; each loss comes with one command that saves it
  UNREADABLE      it could not be measured, or only in part (the losses that were found are still listed)
  NOT-A-WORKTREE  the path is not the root of a work tree (a plain folder, a subfolder): nothing was measured

Losses:
  uncommitted  changed, staged or untracked files
  hidden       changed files that `git status` skips (assume-unchanged, skip-worktree)
  nested-repo  an untracked repository inside the worktree (`git add` would not save its contents)
  ignored      ignored files: the removal deletes them
  commits      commits of HEAD that are neither on the main branch nor on any remote. A commit whose exact patch
               (whitespace and file mode included) is already on the main branch does not count
  detached     detached HEAD with commits that no branch, tag or remote reaches
  stash        a stash made on this worktree's branch, or on top of a commit that exists only here, that no branch,
               tag or remote keeps. Git does not record which worktree made a stash, so these two links are all there is.
               The removal keeps the stash; it takes away the place it was made for. Other stashes are only a note
  operation    a merge, rebase, am, cherry-pick or revert left in the middle

Noise (never a loss). The defaults, all matched by exact, case-sensitive name:
  folders   .godot build node_modules __pycache__ .venv .pytest_cache        only when git ignores the file
  files     .DS_Store .tempos.tsv build_info.txt                             only when git ignores the file
  endings   .import .uid .translation                                        only when git does not track the file
A tracked file with uncommitted changes is always a loss. Check that the defaults hold for your project: add names
with the --noise-* flags (repeatable), or start from an empty list with --no-default-noise.

The main branch is --base, or the first of: local `main`, local `master`, `origin/HEAD`.
It never writes to the repository (GIT_OPTIONAL_LOCKS=0) and never runs `git fetch`: a remote branch counts as the
repository last saw it. Needs git 2.39 or newer; in a partial clone, an older git may still download missing objects.

Not seen: commits reachable only through this worktree's reflog or its private refs (refs/worktree/, refs/bisect/).
`--scan` skips the main checkout, which `git worktree remove` refuses.

rc: 0 nothing lost · 1 something would be lost · 2 usage · 3 at least one path was not verified (UNREADABLE,
NOT-A-WORKTREE, or no linked worktree to scan). Not verified wins over lost.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import NamedTuple

SAFE, LOSES, UNREADABLE, NOT_A_WORKTREE = "SAFE", "LOSES", "UNREADABLE", "NOT-A-WORKTREE"
# Inherited from a hook, these win over `-C` and make git answer about another repository.
REPO_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")
OPERATIONS = (("MERGE_HEAD", "merge"), ("rebase-merge", "rebase"), ("rebase-apply/applying", "am"),
              ("rebase-apply", "rebase"), ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert"))
# one patch per commit, in a form that no user setting can change
PATCH_LOG = ("log", "--no-merges", "-p", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv",
             "--no-color", "--no-show-signature", "--no-notes", "--src-prefix=a/", "--dst-prefix=b/",
             "--submodule=short", "--format=commit %H")


class Noise(NamedTuple):
    dirs: frozenset
    files: frozenset
    suffixes: tuple


DEFAULT_NOISE = Noise(
    dirs=frozenset({".godot", "build", "node_modules", "__pycache__", ".venv", ".pytest_cache"}),
    files=frozenset({".DS_Store", ".tempos.tsv", "build_info.txt"}),
    suffixes=(".import", ".uid", ".translation"))


class Unreadable(Exception):
    pass


class NotAWorktree(Unreadable):
    """The path exists but is not the root of a work tree: measuring it would measure something else."""


def run_git(cwd, *args, ok=(0,), data=None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in REPO_ENV}
    # LC_ALL=C: some messages of git are read below. No lazy fetch: a partial clone must not download and write.
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(cwd), *args],
                           input=data, capture_output=True, env=env)
    except OSError as e:
        raise Unreadable(f"could not run git: {e}") from e
    if r.returncode not in ok:
        err = r.stderr.decode("utf-8", "replace").strip()
        raise Unreadable(f"git {args[0]} failed (rc {r.returncode}): {err[:300]}")
    return r


def git(cwd, *args, **kw) -> str:
    """stdout of git; bytes that are not UTF-8 survive as surrogates, so file names stay usable."""
    return os.fsdecode(run_git(cwd, *args, **kw).stdout)


def line(cwd, *args, **kw) -> str:
    return git(cwd, *args, **kw).removesuffix("\n")  # never strip(): a folder name may end in a space


def loss(kind: str, detail: str, save: str) -> dict:
    return {"kind": kind, "detail": detail, "save": save}


def q(value) -> str:
    return shlex.quote(str(value))


def beside(wt: Path, ending: str) -> str:
    """A path next to the worktree (so it survives the removal), quoted for the shell."""
    return q(f"{os.path.abspath(wt)}.{ending}")


def counted(items: list, noun: str) -> str:
    return f"{len(items)} {noun}, e.g. {items[0]}"


def require_root(wt: Path) -> None:
    try:
        inside = line(wt, "rev-parse", "--is-inside-work-tree")
    except Unreadable as e:
        # a broken worktree says "not a git repository: <gitdir>" and stays UNREADABLE
        if "not a git repository (or any" in str(e):
            raise NotAWorktree("not inside any git repository") from e
        raise
    if inside != "true":
        raise NotAWorktree("inside a git directory or a bare repository, not a work tree")
    top = line(wt, "rev-parse", "--show-toplevel")
    # samefile compares the real files: symlinks and differently composed accented names still match
    if not os.path.samefile(top, wt):
        raise NotAWorktree(f"a folder inside the work tree {top}")


def base_commit(wt: Path, base: str | None) -> tuple[str, str]:
    """(name, commit id) of the main branch."""
    candidates = [base] if base else ["refs/heads/main", "refs/heads/master", "refs/remotes/origin/HEAD"]
    for name in candidates:
        found = line(wt, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}", ok=(0, 1, 128))
        if found:
            return name.removeprefix("refs/heads/").removeprefix("refs/remotes/"), found
    if base:
        raise Unreadable(f"the base '{base}' is not a commit of this repository")
    raise Unreadable("no main branch found (no main, master or origin/HEAD): name it with --base")


def is_noise(mark: str, path: str, noise: Noise) -> bool:
    if mark not in ("??", "!!"):
        return False  # a tracked file with uncommitted changes is work, whatever its name
    if path.endswith(noise.suffixes):
        return True
    if mark != "!!":
        return False  # a cache the repository does not ignore may be work
    parts = path.rstrip("/").split("/")
    folders = parts if path.endswith("/") else parts[:-1]
    known_file = not path.endswith("/") and parts[-1] in noise.files
    return known_file or any(p in noise.dirs for p in folders)


def tree_losses(wt: Path, noise: Noise) -> tuple[list, list]:
    """(losses, notes) of the files in the folder."""
    r = run_git(wt, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignored",
                "--ignore-submodules=none")
    warnings = r.stderr.decode("utf-8", "replace")
    if "could not open" in warnings:  # git exits 0 and leaves the folder out of the answer
        raise Unreadable(f"git could not read part of the folder: {warnings.strip()[:300]}")
    changed, nested, ignored, skipped = [], [], [], []
    for entry in os.fsdecode(r.stdout).split("\0"):
        if not entry:
            continue
        mark, path = entry[:2], entry[3:]
        if is_noise(mark, path, noise):
            skipped.append(path)
        elif mark == "!!":
            ignored.append(path)
        elif mark == "??" and path.endswith("/"):  # with every untracked file listed, only a repository stays a folder
            nested.append(path)
        else:
            changed.append(path)
    at, losses = f"git -C {q(wt)}", []
    if changed:
        losses.append(loss("uncommitted", counted(changed, "file(s) changed or untracked"),
                           f"{at} add -A && {at} commit -m 'wip: saved before removing the worktree'"))
    if nested:
        losses.append(loss("nested-repo", counted(nested, "untracked repositor(ies) inside the worktree"),
                           f"tar -C {q(wt)} -czf {beside(wt, 'nested.tar.gz')} -- {' '.join(map(q, nested))}"))
    if ignored:
        losses.append(loss("ignored", counted(ignored, "ignored path(s) that the removal deletes"),
                           f"cd {q(wt)} && git ls-files -z --others --ignored --exclude-standard | "
                           f"tar -czf {beside(wt, 'ignored.tar.gz')} --null -T -"))
    notes = [counted(skipped, "path(s) skipped as noise")] if skipped else []
    return losses, notes


def differs(wt: Path, path: str, blob: str) -> bool:
    file = wt / path
    if file.is_symlink():
        return os.fsencode(os.readlink(file)) != run_git(wt, "cat-file", "blob", blob).stdout
    if not file.exists():
        return False  # nothing on disk to lose (the normal case of a sparse checkout)
    if not file.is_file():
        return True
    return line(wt, "hash-object", f"--path={path}", "--", path) != blob


def index_losses(wt: Path, gitdir: Path, linked: bool) -> tuple[list, list]:
    """(losses, reasons not verified) of what `git status` does not tell: hidden changes and submodules."""
    hidden, submodules = [], []
    for entry in git(wt, "ls-files", "--stage", "-v", "-z").split("\0"):
        if not entry:
            continue
        info, path = entry.split("\t", 1)
        tag, mode, blob, _stage = info.split(" ")
        if mode == "160000":
            if os.path.lexists(wt / path / ".git"):
                submodules.append(path)
        elif (tag.islower() or tag == "S") and differs(wt, path, blob):
            hidden.append(path)
    losses = []
    if hidden:
        losses.append(loss("hidden", counted(hidden, "changed file(s) that git status skips"),
                           f"tar -C {q(wt)} -czf {beside(wt, 'hidden.tar.gz')} -- {' '.join(map(q, hidden))}"))
    unverified = []
    if submodules or (linked and (gitdir / "modules").is_dir()):
        what = f" ({submodules[0]})" if submodules else ""
        unverified.append(f"it has submodules{what}, which are not examined: the removal can delete their commits")
    return losses, unverified


def patch_ids(wt: Path, revisions: str) -> dict:
    """{commit: exact patch id} of a range; a commit with an empty patch has no entry."""
    patches = run_git(wt, *PATCH_LOG, revisions, "--").stdout
    out = git(wt, "patch-id", "--verbatim", data=patches)
    return {commit: patch for patch, commit in (row.split() for row in out.splitlines())}


def commit_losses(wt: Path, base: str | None) -> tuple[list, set, str]:
    """(losses, commits that exist only here, branch name or '' when detached)."""
    name, main = base_commit(wt, base)
    branch = line(wt, "symbolic-ref", "-q", "HEAD", ok=(0, 1)).removeprefix("refs/heads/")
    head = line(wt, "rev-parse", "--verify", "HEAD")
    at, short, losses = f"git -C {q(wt)}", head[:12], []
    only_here = set(git(wt, "rev-list", head, "--not", main, "--remotes").split())
    if only_here:
        landed = set(patch_ids(wt, f"{head}..{main}").values())
        mine = patch_ids(wt, f"{main}..{head}")
        # a merge or an empty commit has no patch id, so it is never taken as already landed
        unlanded = sorted(c for c in only_here if mine.get(c) not in landed)
        if unlanded:
            remotes = git(wt, "remote").splitlines()
            if remotes:
                remote = "origin" if "origin" in remotes else remotes[0]
                target = "HEAD" if branch else f"HEAD:refs/heads/rescue/{short}"
                save = f"{at} push -u {q(remote)} {target}"
            else:
                save = f"{at} bundle create {beside(wt, 'bundle')} HEAD"
            losses.append(loss("commits", f"{len(unlanded)} commit(s) neither on {name} nor on any remote, "
                                          f"e.g. {unlanded[0][:12]}", save))
    if not branch:
        unreferenced = git(wt, "rev-list", head, "--not", "--branches", "--tags", "--remotes").split()
        if unreferenced:
            losses.append(loss("detached", f"detached HEAD with {len(unreferenced)} commit(s) that no ref reaches",
                               f"{at} branch rescue/{short} HEAD"))
    return losses, only_here, branch


def stash_losses(wt: Path, only_here: set, branch: str) -> tuple[list, list]:
    losses, others = [], 0
    listed = git(wt, "stash", "list", "-z", "--no-show-signature", "--format=%H%x09%P%x09%gs")
    for row in filter(None, listed.split("\0")):
        stash, parents, subject = row.split("\t", 2)
        if git(wt, "for-each-ref", "--contains", stash, "refs/heads", "refs/tags", "refs/remotes"):
            continue  # a ref keeps it: saved already
        on_branch = bool(branch) and subject.startswith((f"WIP on {branch}: ", f"On {branch}: "))
        if on_branch or parents.split()[0] in only_here:
            short = stash[:12]
            losses.append(loss("stash", f"stash {short} was made for this worktree: {subject}",
                               f"git -C {q(wt)} branch rescue/stash-{short} {stash}"))
        else:
            others += 1
    notes = [f"{others} other stash(es) in the repository: the removal keeps them"] if others else []
    return losses, notes


def result(path, state: str, reason: str = "", losses=(), notes=()) -> dict:
    return {"path": str(path), "state": state, "reason": reason, "losses": list(losses), "notes": list(notes)}


def common_dir(wt) -> Path:
    return Path(wt) / line(wt, "rev-parse", "--git-common-dir")


def examine(path, base: str | None = None, noise: Noise = DEFAULT_NOISE) -> dict:
    wt = Path(path)
    losses, notes = [], []
    try:
        if not wt.is_dir():
            raise Unreadable("not a folder" if wt.exists() else "the folder does not exist")
        require_root(wt)
        gitdir = Path(line(wt, "rev-parse", "--absolute-git-dir"))
        linked = not os.path.samefile(gitdir, common_dir(wt))
        if not linked:
            notes.append("this is the main checkout, not a linked worktree: `git worktree remove` refuses it, and "
                         "deleting the folder by hand would delete the repository")
        for mark, name in OPERATIONS:
            if (gitdir / mark).exists():
                losses.append(loss("operation", f"unfinished {name}",
                                   f"git -C {q(wt)} {name} --continue   # or --abort, if it is a leftover"))
                break
        found, more = tree_losses(wt, noise)
        losses += found
        notes += more
        found, unverified = index_losses(wt, gitdir, linked)
        losses += found
        found, only_here, branch = commit_losses(wt, base)
        losses += found
        found, more = stash_losses(wt, only_here, branch)
        losses += found
        notes += more
    except NotAWorktree as e:
        return result(path, NOT_A_WORKTREE, str(e))
    except (Unreadable, OSError, ValueError) as e:  # ValueError: an answer of git in a form not expected
        return result(path, UNREADABLE, str(e), losses, notes)
    if unverified:
        return result(path, UNREADABLE, "; ".join(unverified), losses, notes)
    return result(path, LOSES if losses else SAFE, "", losses, notes)


def listed_worktrees(repo) -> list[str]:
    """Paths of every worktree of the repository; git lists the main one (or the bare repository) first."""
    fields = git(repo, "worktree", "list", "--porcelain", "-z").split("\0")
    return [f.removeprefix("worktree ") for f in fields if f.startswith("worktree ")]


def scan(repo, base: str | None = None, noise: Noise = DEFAULT_NOISE) -> list[dict]:
    """One result per linked worktree. Raises Unreadable when the repository itself cannot be listed."""
    paths = listed_worktrees(repo)
    ours = common_dir(repo)
    out = []
    for path in paths[1:]:
        r = examine(path, base, noise)
        if r["state"] in (SAFE, LOSES):
            try:
                same = os.path.samefile(common_dir(path), ours)
            except (Unreadable, OSError):
                same = False
            if not same:
                r = result(path, UNREADABLE, "this path now belongs to another repository")
        if r["state"] == NOT_A_WORKTREE:
            r["notes"].append("git still lists this path as a worktree (was its .git file removed?): nothing was "
                              "measured, and the files in it may be work")
        out.append(r)
    return out


def exit_code(results: list[dict]) -> int:
    states = {r["state"] for r in results}
    if not states or states & {UNREADABLE, NOT_A_WORKTREE}:
        return 3
    return 1 if LOSES in states else 0


def printable(text: str) -> str:
    """A file name with a newline or a terminal escape must not forge a line of the report."""
    # controls, format marks, surrogates and line separators; an unusual space stays, so a save command still works
    return "".join(repr(c)[1:-1] if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") else c for c in text)


def render(results: list[dict]) -> str:
    out = []
    for r in results:
        out.append(f"{r['state']:<16}{r['path']}")
        if r["reason"]:
            out.append(f"  {r['reason']}")
        for item in r["losses"]:
            out.append(f"  - {item['kind']}: {item['detail']}")
            out.append(f"    save: {item['save']}")
        out.extend(f"  note: {n}" for n in r["notes"])
    count = {s: sum(r["state"] == s for r in results) for s in (SAFE, LOSES, UNREADABLE, NOT_A_WORKTREE)}
    summary = ", ".join(f"{n} {state}" for state, n in count.items())
    return "\n".join([*map(printable, out), "", f"{len(results)} path(s): {summary}"])


def noise_from(a, ap) -> Noise:
    extra = {"--noise-dir": a.noise_dir, "--noise-file": a.noise_file, "--noise-suffix": a.noise_suffix}
    for flag, values in extra.items():
        for value in values:
            # an empty ending matches every file; a name with a slash matches none
            if not value or "/" in value:
                ap.error(f"{flag} wants a non-empty name without '/', got {value!r}")
    base = Noise(frozenset(), frozenset(), ()) if a.no_default_noise else DEFAULT_NOISE
    return Noise(base.dirs | set(a.noise_dir), base.files | set(a.noise_file),
                 base.suffixes + tuple(a.noise_suffix))


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # a Windows pipe may not encode every file name
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Would `git worktree remove --force` lose anything? Read-only.")
    ap.add_argument("path", nargs="?", help="the worktree to examine")
    ap.add_argument("--scan", action="store_true", help="every linked worktree of --repo")
    ap.add_argument("--repo", help="with --scan: any folder of the repository (default: .)")
    ap.add_argument("--base", help="the main branch (default: main, master or origin/HEAD)")
    ap.add_argument("--noise-dir", action="append", default=[], help="ignored folder name that is no loss")
    ap.add_argument("--noise-file", action="append", default=[], help="ignored file name that is no loss")
    ap.add_argument("--noise-suffix", action="append", default=[], help="untracked or ignored file ending, no loss")
    ap.add_argument("--no-default-noise", action="store_true", help="start from an empty noise list")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.scan == (a.path is not None):
        ap.error("give a worktree path, or --scan")
    if a.repo is not None and not a.scan:
        ap.error("--repo only goes with --scan")
    noise = noise_from(a, ap)
    if a.scan:
        repo = a.repo if a.repo is not None else "."
        try:
            results = scan(repo, a.base, noise)
        except (Unreadable, OSError) as e:
            print(f"NOT_VERIFIED: could not list the worktrees of {printable(repo)}: {printable(str(e))}",
                  file=sys.stderr)
            return 3
    else:
        results = [examine(a.path, a.base, noise)]
    if a.json:
        print(json.dumps(results, indent=2))
    elif results:
        print(render(results))
    if not results:
        print("NOT_VERIFIED: no linked worktree, so nothing was examined.", file=sys.stderr)
    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
