"""Every git command the tool runs on the host goes through here.

An agent can write to its worktree and to most of the shared git directory,
and git runs commands that its settings name. So git is never left to find
its settings by itself: each call names the git directory, the common
directory and the work tree, derived from the source repository recorded
when the sandbox was made and never from the sandbox. The caller's own
GIT_* variables are dropped, since they could redirect the call as well.

One redirect lives in the shared directory itself: a file named `commondir`
there makes git read its settings and hooks from another place. The main git
directory never has one, so finding one stops the command. It is not deleted,
because it is evidence, and it is not mounted over, because that would create
the file on the host and break the user's own git.

Copied workspaces have no git directory of ours, so git never runs in them.
"""

import os
import pathlib
import shlex
import subprocess

from . import config
from .errors import RepoError

# For calls that read files an agent can edit: no file monitor, no hooks (a
# relative hooks path would resolve inside the worktree) and no submodules,
# whose own settings the agent writes.
AGENT_FILES = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
               "-c", "submodule.recurse=false")


# Filters that run an installed program and nothing from the worktree. Any other
# may name a script there, which the agent can edit.
KEPT_FILTERS = ("git-lfs", "git-crypt")


def git(*args, **env):
    """Run git with no GIT_* variable but the ones given."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", *map(str, args)], capture_output=True, text=True,
                          errors="surrogateescape",      # file names are any bytes
                          env={**clean, **{k: str(v) for k, v in env.items()}})


def refuse_sandbox_workspace(path):
    """A sandbox's workspace is never a source repository: its git files are
    the agent's to write."""
    top = config.WORKTREES.resolve()
    path = pathlib.Path(path).resolve()
    if top not in path.parents:
        return
    raise RepoError(
        f"{path} is inside a sandbox's workspace, where an agent controls git",
        f"Resume that sandbox: agent-sandbox enter {path.relative_to(top).parts[0]}\n"
        "  Or pass the source repository's own path.",
    )


def locate(root):
    """(git dir, common dir) of the source repository at `root`.

    They differ when `root` is itself a linked worktree. Raises when an agent
    planted a `commondir` in the common directory.
    """
    refuse_sandbox_workspace(root)
    root = pathlib.Path(root).resolve()
    git_dir = common = (root / ".git").resolve()
    if git_dir.is_file():                       # a submodule or a linked worktree
        git_dir = common = _follow(root, git_dir, "gitdir:")
        if (git_dir / "commondir").is_file():
            common = _follow(git_dir, git_dir / "commondir")
    planted = common / "commondir"
    if os.path.lexists(planted):
        raise RepoError(
            f"unexpected file {planted}: it makes git on this machine take its settings "
            "and hooks from another place, and a sandboxed agent can create it",
            f"Look at it, then delete it before using git in {root}:\n"
            f"  rm {shlex.quote(str(planted))}",
        )
    return git_dir, common


def _follow(base, pointer, prefix=""):
    text = os.fsdecode(pointer.read_bytes())
    return (base / text.removeprefix(prefix).strip()).resolve()


def toplevel(path):
    """The root of the repository `path` is in, or None.

    The one call whose locations cannot be named, because it finds them. It
    runs only after no git directory on the way up holds a planted file, and
    only outside sandbox workspaces.
    """
    path = pathlib.Path(path).resolve()
    refuse_sandbox_workspace(path)
    for folder in (path, *path.parents):
        if os.path.lexists(folder / ".git"):
            locate(folder)
    p = git("-C", path, "rev-parse", "--show-toplevel")
    return pathlib.Path(p.stdout.strip()) if p.returncode == 0 else None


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


def unsafe_filters(root):
    """Names of the user's configured filters that could run a file an agent edited."""
    p = run(root, "config", "-z", "--get-regexp", r"^filter\..*\.(clean|smudge|process)$")
    names = set()
    for entry in filter(None, p.stdout.split("\0")):
        key, _, command = entry.partition("\n")
        if not _runs_only_a_kept_filter(command):
            names.add(key.removeprefix("filter.").rpartition(".")[0])
    return sorted(names)


def _runs_only_a_kept_filter(command):
    if set(command) & set(";&|<>()$`\n"):       # the shell runs it, so it could be anything
        return False
    try:
        program = pathlib.Path(shlex.split(command)[0])
    except (ValueError, IndexError):
        return False
    return program.name in KEPT_FILTERS and (program.is_absolute() or len(program.parts) == 1)


def filters_off(names):
    """Variables that turn the named filters off. Not `-c`, which would split
    a name holding an equals sign."""
    pairs = [(f"filter.{name}.{key}", value) for name in names
             for key, value in (("clean", ""), ("smudge", ""), ("process", ""),
                                ("required", "false"))]
    env = {"GIT_CONFIG_COUNT": len(pairs)}
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


def run_in_worktree(path, root, *args):
    """git on the sandbox worktree at `path`, made from the repository at `root`."""
    _, common = locate(root)
    return git("-C", path, *AGENT_FILES, *args, **filters_off(unsafe_filters(root)),
               GIT_DIR=common / "worktrees" / pathlib.Path(path).resolve().name,
               GIT_COMMON_DIR=common, GIT_WORK_TREE=path, GIT_OPTIONAL_LOCKS="0")
