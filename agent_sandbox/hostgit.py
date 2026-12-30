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

What git writes there can still send git elsewhere: through a link, or through
one of the few files that name another place. So every call first looks through
all of it (`locate`), rather than at the paths that one call is known to use.
Its own folder for each worktree is looked through when a call reads it
(`check_worktrees`).

Copied workspaces have no git directory of ours, so git never runs in them.
"""

import functools
import json
import os
import pathlib
import re
import shlex
import shutil
import stat
import subprocess

from . import config, safefs
from .errors import RepoError

# No file monitor and no hooks: the user's settings can name a relative path for
# either, which would resolve inside the worktree. No index over several packs:
# it names the packs to read, and git takes any path there. Each pack has an
# index of its own as well, so nothing is missed. No commit graph: git believes
# the parents it gives, and an agent can write it.
NOTHING_EXTRA = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                 "-c", "core.multiPackIndex=false", "-c", "core.commitGraph=false")

# Long enough for a large repository on a slow disk. An agent can leave a file
# that git would wait on for ever.
TIMEOUT = 300

# At the top of the shared directory: what git in a linked worktree writes.
SHARED = ("objects", "refs", "logs", "packed-refs", "packed-refs.new", "reftable", "shallow",
          "gc.pid", "gc.log", "rr-cache", "lost-found", "lfs")
# What finished work in the main checkout leaves, accepted as plain files only.
# Git writes the messages anew before it reads them, and reads no more than a
# commit id from the others.
MAIN_CHECKOUT = ("COMMIT_EDITMSG", "EDIT_DESCRIPTION", "NOTES_EDITMSG", "TAG_EDITMSG",
                 "FETCH_HEAD", "ORIG_HEAD", "AUTO_MERGE", "REBASE_HEAD")
ALTERNATES = "objects/info/alternates"      # other repositories to read objects from
TABLES = "reftable/tables.list"             # the files that hold the refs, in one format of them

# In a sandbox's run directory while it may be running: the names that were at
# the top of the shared directory before, and the content of ALTERNATES.
ENTRIES = "git-entries.json"


def git(*args, limited=True, **env):
    """Run git with no GIT_* variable but the ones given, and only from the
    absolute entries of PATH: another would resolve inside the worktree.

    Unless not `limited`, raises when git takes longer than TIMEOUT, so that no
    answer is never taken for an empty one."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    clean["GIT_NO_REPLACE_OBJECTS"] = "1"       # a ref an agent makes can stand in for a commit
    clean["PATH"] = os.pathsep.join(filter(os.path.isabs, os.get_exec_path())) or os.defpath
    _require_version(shutil.which("git", path=clean["PATH"]))
    try:
        return subprocess.run(["git", *NOTHING_EXTRA, *map(str, args)], capture_output=True,
                              text=True, errors="surrogateescape",      # file names are any bytes
                              env={**clean, **{k: str(v) for k, v in env.items()}},
                              timeout=TIMEOUT if limited else None)
    except subprocess.TimeoutExpired:
        raise RepoError(
            f"git did not finish within {TIMEOUT} seconds, so nothing could be checked: "
            f"git {shlex.join(map(str, args))}",
            "Try again when the machine is less busy. If it happens again, look for a named pipe "
            "where git expects a file:\n  find <folder> -type p",
        ) from None


@functools.lru_cache
def _require_version(program):
    """Older git ignores the variables that `_commands_off` sets."""
    if program is None:
        raise RepoError("git was not found in any absolute folder on PATH",
                        "Install git 2.31 or later.")
    p = subprocess.run([program, "version"], capture_output=True, text=True)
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
    may have left something in the common directory. Every call to git on a
    repository comes through here, so each one is preceded by the whole check:
    about 35 ms with 20,000 loose objects.
    """
    refuse_sandbox_workspace(root)
    root = pathlib.Path(root).resolve()
    try:
        git_dir = common = (root / ".git").resolve()
        if git_dir.is_file():                   # a submodule or a linked worktree
            git_dir = common = _follow(root, git_dir, "gitdir:")
            if (git_dir / "commondir").is_file():
                common = _follow(git_dir, git_dir / "commondir")
    except OSError as e:
        raise _unchecked(root / ".git", e) from e
    now = entries(common)
    _refuse_unexpected(root, common, now)
    _refuse_elsewhere(common, now)
    return git_dir, common


def _kind(entry):
    """What an os.DirEntry is, links not followed; None when it is gone."""
    if entry.is_symlink():
        return "link"
    if entry.is_dir(follow_symlinks=False):
        return "folder"
    if entry.is_file(follow_symlinks=False):
        return "file"
    return "other" if os.path.lexists(entry.path) else None


def _unchecked(path, e):
    return RepoError(f"{path} could not be checked: {e}",
                     "See what it is, and make it a readable file or folder, or delete it.")


def entries(common):
    """{name: its kind} at the top of the shared directory."""
    try:
        with os.scandir(common) as found:
            return {entry.name: kind for entry in found if (kind := _kind(entry))}
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError as e:
        raise _unchecked(common, e) from e


def _odd_beneath(top):
    """Paths beneath the folder `top` that are neither a plain file nor a
    folder, and folders that cannot be looked into."""
    folders = [str(top)]
    while folders:
        folder = folders.pop()
        try:
            with os.scandir(folder) as found:
                for entry in found:
                    kind = _kind(entry)
                    if kind == "folder":
                        folders.append(entry.path)
                    elif kind in ("link", "other"):
                        yield entry.path
        except (FileNotFoundError, NotADirectoryError):     # git has just deleted it
            continue
        except OSError:                         # no permission, or too long a path
            yield folder


def _refuse_elsewhere(common, now):
    """Stop at anything in what git writes that would make git read or write
    outside the repository, or wait for ever."""
    odd = []
    for name in SHARED:
        if now.get(name) == "folder":
            odd += _odd_beneath(common / name)
        elif now.get(name) in ("link", "other"):
            odd.append(str(common / name))
    if odd:
        raise RepoError(
            "not a plain file or a readable folder, in the shared git directory: "
            + _some_paths(sorted(odd)) + ". Git would follow a link out of the repository, or wait "
            "on a pipe, and a sandboxed agent can create one",
            "See what it is and where it points. If you did not make it, delete it and restore "
            "what it replaced before using git in this repository.\n"
            "  If you did, put the real file or folder there.",
        )
    if "reftable" in now:
        # Git opens and deletes the files listed here without checking their names.
        if _lists_a_path(common, TABLES):
            raise RepoError(f"{common / TABLES} names files outside its folder. A sandboxed agent "
                            "can write to it",
                            "Do not use git in this repository before you have restored the file.")


def _lists_a_path(common, tables):
    return "/" in (_read(common, tables) or "")


def _some_paths(paths, limit=5):
    # repr, because an agent can choose the name and this reaches a terminal.
    return ", ".join(repr(path if len(path) < 500 else path[:500] + "...")
                     for path in paths[:limit]) + (
        f" and {len(paths) - limit} more" if len(paths) > limit else "")


def check_worktrees(root, only=None):
    """Stop at anything in git's own folders for the worktrees, or for the one
    named, that would lead git elsewhere or make it wait. To be called before
    git reads them: it reads all of them to make a worktree or delete a branch.
    """
    _check_worktrees(locate(root)[1], only)


def _check_worktrees(common, only=None):
    top = common / "worktrees"
    for name, kind in sorted(entries(top).items()):
        if only not in (None, name):
            continue
        # Git's file monitor has a socket there, and git cannot open one as a file.
        odd = [str(top / name)] if kind == "link" else [
            path for path in _odd_beneath(top / name) if not _is_socket(path)]
        tables = f"worktrees/{name}/{TABLES}"
        if not odd and _lists_a_path(common, tables):
            odd = [str(common / tables)]
        if not odd:
            continue
        sandbox = (config.RUNS / name).is_dir()
        raise RepoError(
            f"git cannot safely read its own folder for the {'sandbox' if sandbox else 'worktree'} "
            f"{name!r}, because of {_some_paths(sorted(odd))}. Only plain files and readable "
            "folders belong there, and no list of tables with a path in it. A sandboxed agent can "
            "change that folder",
            f"Copy what you need from {config.WORKTREES / name}, then delete that sandbox:\n"
            f"  agent-sandbox rm {shlex.quote(name)} --force" if sandbox else
            "See what it is. If you did not make it, delete it and restore what it replaced.",
        )


def _is_socket(path):
    try:
        return stat.S_ISSOCK(os.lstat(path).st_mode)
    except OSError:
        return False


def _read(common, rel):
    """The text of a file in the shared directory, or None when there is none."""
    try:
        return os.fsdecode(safefs.read_beneath(common, rel))
    except FileNotFoundError:
        return None
    except OSError as e:
        raise _unchecked(common / rel, e) from e


def note_entries(sandbox_id, common, names):
    """Before a start, keep what is there. A note that an unfinished
    run left is older, so it stays."""
    note = config.RUNS / sandbox_id / ENTRIES
    if note.exists():
        return
    note.parent.mkdir(parents=True, exist_ok=True)
    tmp = note.with_suffix(".tmp")
    tmp.write_text(json.dumps({"common": str(common), "names": sorted(names),
                               "alternates": _read(common, ALTERNATES)}) + "\n")
    os.replace(tmp, note)


def forget_entries(sandbox_id):
    (config.RUNS / sandbox_id / ENTRIES).unlink(missing_ok=True)


def _left_by_git(common, name, kind):
    """Whether the user's own git in the main checkout can have left this new
    entry, and it does nothing by being there."""
    if kind != "file":
        return False
    if name == "MERGE_RR":
        # Git records resolutions from the paths in it. Finished work leaves it empty.
        return not _read(common, name)
    # Git takes nothing from a lock. It only refuses to work while there is one.
    return name in MAIN_CHECKOUT or name.endswith(".lock")


def _refuse_unexpected(root, common, now):
    """Stop at a new entry that git does not make in ordinary work, and at any
    link.

    With no run to compare with, only `commondir` is known to be wrong: it
    sends git to another directory's settings, and no main git directory has it.
    """
    unexpected, notes, former = {"commondir"} & now.keys(), [], None
    for note in config.RUNS.glob(f"*/{ENTRIES}"):
        try:
            before = json.loads(note.read_text())
        except FileNotFoundError:               # that run has just ended
            continue
        if before["common"] != str(common):
            continue
        new = {name for name, kind in now.items()
               if kind == "link" or not (name in before["names"] or name in SHARED
                                         or _left_by_git(common, name, kind))}
        # One the user had, as after `git clone --shared`, is theirs.
        if now.get("objects") == "folder" and _read(common, ALTERNATES) not in (
                None, before.get("alternates")):
            new.add(ALTERNATES)
            former = before.get("alternates")
        if new:
            unexpected |= new
            notes.append(note)
    if not unexpected:
        return
    accept = ""
    if former is not None:
        accept += (f"\n  {ALTERNATES} was there before, so do not delete it. It held: {former!r}")
    if notes and "commondir" not in now:
        accept += ("\n  If you made it and want to keep it, delete the list it is compared with:\n"
                   f"  rm {shlex.join(map(str, notes))}")
    raise RepoError(
        "unexpected in the shared git directory: "
        f"{_some_paths([str(common / name) for name in sorted(unexpected)])}. "
        "A sandboxed agent can put it there, and git on this machine could run commands, take "
        "settings or read other repositories because of it",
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


def run(root, *args, limited=True):
    """git on the source repository at `root`."""
    git_dir, common = locate(root)
    return _call(root, git_dir, common, *args, limited=limited)


def run_in_worktree(path, root, *args, limited=True):
    """git on the sandbox worktree at `path`, made from the repository at `root`."""
    git_dir, common = _locate_worktree(path, root)
    return _call(path, git_dir, common, *args, limited=limited, GIT_OPTIONAL_LOCKS="0")


def _locate_worktree(path, root):
    _, common = locate(root)
    name = pathlib.Path(path).resolve().name
    _check_worktrees(common, name)
    return common / "worktrees" / name, common


def _call(tree, git_dir, common, *args, limited=True, **env):
    where = {"GIT_DIR": git_dir, "GIT_COMMON_DIR": common, "GIT_WORK_TREE": tree}
    return git("-C", tree, *args, limited=limited,
               **env, **where, **_commands_off(_commands(tree, where)))


# Settings that name a command, by the section they are in.
_COMMANDS = {"filter": ("clean", "smudge", "process"), "hook": ("command", "event")}


def _commands(tree, where):
    """[(section, name)] of the filters and hooks the user has configured. None
    of them may run: one can name a script in the worktree, and an installed
    one such as git-lfs follows links and settings that an agent can leave for it."""
    pattern = "|".join(rf"{section}\..*\.({'|'.join(keys)})" for section, keys in _COMMANDS.items())
    p = git("-C", tree, "config", "-z", "--name-only", "--get-regexp", f"^({pattern})$", **where)
    keys = (key.rpartition(".")[0].partition(".") for key in p.stdout.split("\0") if key)
    return sorted({(section, name) for section, _, name in keys})


def _commands_off(commands):
    """Variables that turn these off. Not `-c`, which would split a name
    holding an equals sign. Git uses `process` instead of `clean` and `smudge`
    when it is set, and an empty one does nothing. Hooks in settings came with
    git 2.54, and `core.hooksPath` does not stop them."""
    pairs = []
    for section, name in commands:
        off = (("enabled", "false"),) if section == "hook" else (
            ("process", ""), ("required", "false"))
        pairs += [(f"{section}.{name}.{key}", value) for key, value in off]
    env = {"GIT_CONFIG_COUNT": len(pairs)}
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


def filters(path, root):
    """Names of the filters the user has configured for the worktree at `path`."""
    git_dir, common = _locate_worktree(path, root)
    where = {"GIT_DIR": git_dir, "GIT_COMMON_DIR": common, "GIT_WORK_TREE": path}
    return [name for section, name in _commands(path, where) if section == "filter"]
