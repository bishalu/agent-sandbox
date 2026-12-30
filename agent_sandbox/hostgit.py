"""Every git command the tool runs on the host goes through here.

An agent can write to its worktree and to most of the shared git directory,
and git runs commands that its settings name. So git is never left to find
its settings by itself: each call names the git directory, the common
directory and the work tree, derived from the source repository recorded
when the sandbox was made and never from the sandbox. The caller's own
GIT_* variables are dropped, since they could redirect the call as well.

Some files in the shared directory change what git does merely by being there.
There is no complete list of those, so the rule is the other way round. SHARED
names what git writes there when it works in a worktree. Whatever else is there
before a run is mounted read-only (gitdir.py), and whatever else is there after
it stops every command here until the user has looked. It is not deleted, since
it is evidence and may be the user's own, and not mounted over beforehand,
since that would create it on the host.

Copied workspaces have no git directory of ours, so git never runs in them.
"""

import functools
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess

from . import config
from .errors import RepoError

# No file monitor and no hooks: the user's settings can name a relative path for
# either, which would resolve inside the worktree.
NOTHING_EXTRA = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")

# At the top of the shared directory: what git in a linked worktree writes, and
# what the user's own git leaves behind in the main checkout.
SHARED = ("objects", "refs", "logs", "packed-refs", "reftable", "shallow", "gc.pid", "gc.log",
          "rr-cache", "lfs")
MAIN_CHECKOUT = ("COMMIT_EDITMSG", "FETCH_HEAD", "ORIG_HEAD")

# In a sandbox's run directory while it may be running: the names that were at
# the top of the shared directory before.
ENTRIES = "git-entries.json"


def git(*args, **env):
    """Run git with no GIT_* variable but the ones given, and only from the
    absolute entries of PATH: another would resolve inside the worktree."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    clean["PATH"] = os.pathsep.join(filter(os.path.isabs, os.get_exec_path())) or os.defpath
    _require_version(shutil.which("git", path=clean["PATH"]))
    return subprocess.run(["git", *NOTHING_EXTRA, *map(str, args)], capture_output=True, text=True,
                          errors="surrogateescape",      # file names are any bytes
                          env={**clean, **{k: str(v) for k, v in env.items()}})


@functools.lru_cache
def _require_version(program):
    """Older git ignores the variables that `filters_off` sets."""
    p = subprocess.run([program or "git", "version"], capture_output=True, text=True)
    found = re.search(r"(\d+)\.(\d+)", p.stdout)
    if not found or tuple(map(int, found.groups())) < (2, 31):
        raise RepoError(f"git 2.31 or later is needed, and {program} says: {p.stdout.strip()}",
                        "Install a newer git.")


def in_sandbox_workspace(path):
    return config.WORKTREES.resolve() in pathlib.Path(path).resolve().parents


def refuse_sandbox_workspace(path):
    """A sandbox's workspace is never a source repository: its git files are
    the agent's to write."""
    if not in_sandbox_workspace(path):
        return
    top = config.WORKTREES.resolve()
    path = pathlib.Path(path).resolve()
    raise RepoError(
        f"{path} is inside a sandbox's workspace, where an agent controls git",
        f"Resume that sandbox: agent-sandbox enter {path.relative_to(top).parts[0]}\n"
        "  Or pass the source repository's own path.",
    )


def locate(root):
    """(git dir, common dir) of the source repository at `root`.

    They differ when `root` is itself a linked worktree. Raises when an agent
    may have left something in the common directory.
    """
    refuse_sandbox_workspace(root)
    root = pathlib.Path(root).resolve()
    git_dir = common = (root / ".git").resolve()
    if git_dir.is_file():                       # a submodule or a linked worktree
        git_dir = common = _follow(root, git_dir, "gitdir:")
        if (git_dir / "commondir").is_file():
            common = _follow(git_dir, git_dir / "commondir")
    _refuse_unexpected(root, common)
    return git_dir, common


def shared(name):
    """Whether git in a worktree writes `name` at the top of the shared
    directory. A stopped git can also leave its lock or its new copy."""
    return name.removesuffix(".lock").removesuffix(".new") in SHARED


def entries(common):
    """{name: whether it is a link} at the top of the shared directory."""
    try:
        with os.scandir(common) as found:
            return {entry.name: entry.is_symlink() for entry in found}
    except (FileNotFoundError, NotADirectoryError):
        return {}


def note_entries(sandbox_id, common, names):
    """Before a start, keep the names that are there. A note that an unfinished
    run left is older, so it stays."""
    note = config.RUNS / sandbox_id / ENTRIES
    if note.exists():
        return
    note.parent.mkdir(parents=True, exist_ok=True)
    tmp = note.with_suffix(".tmp")
    tmp.write_text(json.dumps({"common": str(common), "names": sorted(names)}) + "\n")
    os.replace(tmp, note)


def forget_entries(sandbox_id):
    (config.RUNS / sandbox_id / ENTRIES).unlink(missing_ok=True)


def _refuse_unexpected(root, common):
    """Stop at a new entry that git in a worktree does not make, and at any link.

    With no run to compare with, only `commondir` is known to be wrong: it
    sends git to another directory's settings, and no main git directory has it.
    """
    now = entries(common)
    unexpected, notes = {"commondir"} & now.keys(), []
    for note in config.RUNS.glob(f"*/{ENTRIES}"):
        try:
            before = json.loads(note.read_text())
        except FileNotFoundError:               # that run has just ended
            continue
        if before["common"] != str(common):
            continue
        new = {name for name, link in now.items()
               if link or not (name in before["names"] or name in MAIN_CHECKOUT or shared(name))}
        if new:
            unexpected |= new
            notes.append(note)
    if not unexpected:
        return
    paths = [common / name for name in sorted(unexpected)]
    accept = ("\n  If you made it and want to keep it, delete the list it is compared with:\n"
              f"  rm {shlex.join(map(str, notes))}") if notes and "commondir" not in now else ""
    # repr, because an agent can choose the name and this reaches a terminal.
    raise RepoError(
        f"unexpected in the shared git directory: {', '.join(repr(str(p)) for p in paths)}. "
        "A sandboxed agent can put it there, and git on this machine could run commands or "
        "take settings from it",
        f"Look at it before using git in {root}. If it is not yours, delete it.\n"
        "  If it is a merge, rebase or similar that you started, finish that first." + accept,
    )


def _follow(base, pointer, prefix=""):
    text = os.fsdecode(pointer.read_bytes())
    return (base / text.removeprefix(prefix).strip()).resolve()


def toplevel(path):
    """The root of the repository `path` is in, or None.

    The one call whose locations cannot be named, because it finds them. It
    runs only after no git directory on the way up holds a planted file, and
    only outside sandbox workspaces. A nearest `.git` that git cannot use is an
    error: taken for "no repository", it would have the whole checkout copied.
    """
    path = pathlib.Path(path).resolve()
    refuse_sandbox_workspace(path)
    found = [folder for folder in (path, *path.parents) if os.path.lexists(folder / ".git")]
    for folder in found:
        locate(folder)
    p = git("-C", path, "rev-parse", "--show-toplevel")
    top = pathlib.Path(p.stdout.removesuffix("\n")) if p.returncode == 0 else None
    if found and not (top and top.samefile(found[0])):
        raise RepoError(
            f"git cannot use {found[0] / '.git'}: "
            + (p.stderr.strip() or f"it takes {top} for the repository instead"),
            f"Repair it (git -C {shlex.quote(str(found[0]))} status shows the problem), or delete "
            "it if this is not meant to be a repository.",
        )
    return top


def run(root, *args, **env):
    """git on the source repository at `root`."""
    git_dir, common = locate(root)
    return git("-C", root, *args, **env,
               GIT_DIR=git_dir, GIT_COMMON_DIR=common, GIT_WORK_TREE=root)


def refuse_links(root):
    """Call before making or deleting a sandbox branch. Git follows links when
    it writes a branch, its log or the packed list, so one that an agent left
    would make, delete or rewrite a file outside the repository."""
    _, common = locate(root)
    for rel in ("packed-refs", "reftable", *(top + sub for top in ("refs", "logs", "logs/refs")
                                             for sub in ("", "/heads", "/heads/agent-sandbox"))):
        if (common / rel).is_symlink():
            raise RepoError(
                f"{common / rel} is a link, and git would write through it. "
                "A sandboxed agent can create one",
                "See where it points. If you did not make it, delete the link and restore "
                "what it replaced before using git in this repository.",
            )


def filters(root):
    """Names of the filters the user has configured. None of them may run: one
    can name a script in the worktree, and an installed one such as git-lfs
    follows links and settings that an agent can leave for it."""
    p = run(root, "config", "-z", "--name-only", "--get-regexp",
            r"^filter\..*\.(clean|smudge|process)$")
    return sorted({key.removeprefix("filter.").rpartition(".")[0]
                   for key in p.stdout.split("\0") if key})


def filters_off(names):
    """Variables that turn the named filters off. Not `-c`, which would split
    a name holding an equals sign. Git uses `process` instead of `clean` and
    `smudge` when it is set, and an empty one does nothing."""
    pairs = [(f"filter.{name}.{key}", value) for name in names
             for key, value in (("process", ""), ("required", "false"))]
    env = {"GIT_CONFIG_COUNT": len(pairs)}
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


def run_in_worktree(path, root, *args):
    """git on the sandbox worktree at `path`, made from the repository at `root`."""
    _, common = locate(root)
    return git("-C", path, *args, **filters_off(filters(root)),
               GIT_DIR=common / "worktrees" / pathlib.Path(path).resolve().name,
               GIT_COMMON_DIR=common, GIT_WORK_TREE=path, GIT_OPTIONAL_LOCKS="0")
