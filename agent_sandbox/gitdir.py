"""Git inside a worktree sandbox: the common-dir mount and its overlays.

A linked worktree's `.git` is a file pointing at `<repo>/.git/worktrees/<id>`,
and that admin dir points back at the common directory. With only the
worktree mounted, every git command inside the container would fail. This is
the narrowest mount that makes git work:

  <repo>/.git                     read-write, at its own host path (git
                                  follows the absolute gitdir pointer)
  <worktree>                      a second time, at its host path, so
                                  `git worktree list|prune` sees the
                                  back-pointer as valid instead of prunable
  <repo>/.git/config              read-only   } every path a write could turn
  <repo>/.git/config.worktree     read-only   } (the main checkout's own)
  <repo>/.git/hooks               read-only   } into code that runs on the host
  <repo>/.git/modules             read-only   } the next time the user runs git
  <repo>/.git/info                read-only   } (fsmonitor, hooks, hooksPath,
  <repo>/.git/worktrees           read-only   }  submodule dirs, other
  <repo>/.git/worktrees/<id>      read-write  }
  <repo>/.git/worktrees/<id>/config.worktree  read-only  } worktrees' config)
  <repo>/.git/worktrees/<id>/commondir, gitdir  read-only  } the pointers git
  <worktree>/.git                 read-only at both places   } follows to find
                                  the worktree is mounted    } those settings
  <repo>/.git/HEAD, <repo>/.git/index  read-only: the main checkout's own
                                  state, which the worktree never needs
  everything else in <repo>/.git  read-only, unless git in a worktree writes
                                  it (`hostgit.SHARED`): a rebase the user has
                                  in progress, for example

The parent checkout itself is never mounted. An overlay named above whose host
source does not exist is served from an empty file or directory under
runs/<id>/git-overlays/ so the overlay is never skipped. That does not work for
names git reacts to even when they are empty, so what was there is noted
(`hostgit.note_entries`) and compared after the run. What stays writable
is a known limit (docs/design.md): refs and objects
of the host repository, which an agent can create, rewrite, or delete. The
worktree's own HEAD, index, logs and rebase state stay writable too: git
replaces them by rename, which a file mount would block.

The pointers are also checked, and repaired, before every start and removal
(`repair_pointers`): a sandbox made before they were mounted read-only may
already hold a changed one.

Only a repository whose common dir is `<repo>/.git` qualifies. A submodule
or a repository that is itself a linked worktree gets no git mounts and
a warning, rather than failing after the branch exists.
"""

import io
import os
import pathlib
import secrets
import sys

from . import config, hostgit, safefs
from .errors import MountError
from .mounts import Mount

OVERLAY_DIRNAME = "git-overlays"
RO_DIRS = ("hooks", "info", "modules", "worktrees")
# config.worktree at the common dir is the MAIN checkout's per-worktree config
# once extensions.worktreeConfig is on (git sets it on sparse-checkout): the
# same fsmonitor/hooksPath vector as config, so it is overlaid too.
RO_FILES = ("config", "config.worktree", "HEAD", "index")
# `git gc` would write info/refs, which only plain HTTP serving needs, and
# report an error each time because info is read-only.
GIT_ENV = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "repack.updateServerInfo",
           "GIT_CONFIG_VALUE_0": "false"}


def common_dir(path):
    """Absolute git common dir for `path`, or None when it is not a repo."""
    p = hostgit.run(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if p.returncode != 0 or not p.stdout.strip():
        return None
    return pathlib.Path(p.stdout.strip()).resolve()


def check(repo_root):
    """Decide before anything is created whether git mounts are possible.

    Returns (common_dir, warning). A warning means: run without git mounts.
    """
    if repo_root is None:
        return None, None
    root = pathlib.Path(repo_root).resolve()
    common = common_dir(root)
    if common is None:
        return None, None
    expected = (root / ".git").resolve()
    if common != expected or not common.is_dir():
        return None, (
            f"{root} is a submodule or a linked worktree (git dir {common}); "
            "git will not work inside this sandbox. Run agent-sandbox against "
            "the main repository, or use --direct."
        )
    return common, None


def _overlay_source(sandbox_id, real, kind):
    """The read-only source for an overlay: the real path, or an empty stand-in."""
    if real.exists():
        return real
    stand_in = config.RUNS / sandbox_id / OVERLAY_DIRNAME / real.name
    stand_in.parent.mkdir(parents=True, exist_ok=True)
    if kind == "dir":
        stand_in.mkdir(exist_ok=True)
    else:
        stand_in.touch()
    return stand_in


def _admin_dir(workspace, common):
    return common / "worktrees" / pathlib.Path(workspace.path).resolve().name


def require_admin_dir(workspace, common):
    admin = _admin_dir(workspace, common)
    if not admin.is_dir():
        raise MountError(
            f"worktree admin directory missing: {admin}",
            "The worktree was not created by git. Remove the sandbox and retry.",
        )
    return admin


def pointer_mount(workspace, container):
    """The worktree's `.git` file, read-only over the worktree mounted at `container`."""
    return Mount(pathlib.Path(workspace.path).resolve() / ".git", f"{container}/.git",
                 read_only=True, purpose="git-overlay")


def git_mounts(workspace, common):
    """The mount set for one worktree sandbox. Returns (mounts, trusted).
    Also notes what the shared directory holds, for the check after the run."""
    sid = workspace.sandbox_id
    ws_path = pathlib.Path(workspace.path).resolve()
    admin = require_admin_dir(workspace, common)
    present = hostgit.entries(common)
    links = [str(common / name) for name, kind in sorted(present.items()) if kind == "link"]
    if links:
        # The mount would land on what the link points to, and leave the link
        # itself for the agent to replace.
        raise MountError(
            f"a link in the shared git directory cannot be protected: {', '.join(map(repr, links))}",
            "Replace it with a real file or folder. For hooks kept elsewhere, delete the link "
            "and set core.hooksPath instead.",
        )
    protected = {*RO_FILES, *RO_DIRS}
    others = sorted(name for name in present.keys() - protected if name not in hostgit.SHARED
                    and not name.endswith(".lock"))     # the user's git is at work just now
    hostgit.note_entries(sid, common, present.keys() | protected)

    trusted = [
        Mount(common, common, purpose="git-common-dir"),
        Mount(ws_path, ws_path, purpose="worktree-path"),
        Mount(admin, admin, purpose="git-worktree-admin"),
    ]
    overlays = []
    for name in RO_FILES:
        overlays.append(Mount(_overlay_source(sid, common / name, "file"),
                              common / name, read_only=True, purpose="git-overlay"))
    for name in RO_DIRS:
        overlays.append(Mount(_overlay_source(sid, common / name, "dir"),
                              common / name, read_only=True, purpose="git-overlay"))
    for name in others:
        overlays.append(Mount(common / name, common / name, read_only=True,
                              purpose="git-overlay"))
    overlays.append(Mount(_overlay_source(sid, admin / "config.worktree", "file"),
                          admin / "config.worktree", read_only=True,
                          purpose="git-overlay"))
    for name in ("commondir", "gitdir"):
        overlays.append(Mount(admin / name, admin / name, read_only=True,
                              purpose="git-overlay"))
    overlays.append(pointer_mount(workspace, "/workspace"))
    overlays.append(pointer_mount(workspace, ws_path))
    return trusted + overlays, trusted


def repair_pointers(workspace, common):
    """Put back, with a warning, any git pointer that is not what git wrote.

    Compared as text rather than by where it leads: a path through a symlink
    in the worktree can lead somewhere else a moment later.
    """
    ws_path = pathlib.Path(workspace.path).resolve()
    admin = _admin_dir(workspace, common)
    if not admin.is_dir():
        return                                  # nothing for the pointers to join
    for path, accepted in ((ws_path / ".git", (f"gitdir: {admin}",)),
                           (admin / "commondir", ("../..", str(common))),
                           (admin / "gitdir", (str(ws_path / ".git"),))):
        if _read_pointer(path) in [os.fsencode(text) for text in accepted]:
            continue
        kept = _replace_pointer(path, os.fsencode(accepted[0]) + b"\n")
        print(f"agent-sandbox: warning: {path} was changed so that git would look elsewhere "
              "for its settings; it has been repaired"
              + (f" and what was there kept as {kept}" if kept else ""), file=sys.stderr)


def _read_pointer(path):
    """The file's text without its line end; None when it is not a plain file."""
    try:
        with safefs.open_beneath(path.parent, path.name) as f:
            return f.read(65536).rstrip(b"\r\n")
    except OSError:
        return None


def _replace_pointer(path, content):
    """Swap in a new file, never writing through what is there. A directory
    may hold work, so it is renamed; returns its new path."""
    kept = None
    try:
        if path.is_dir() and not path.is_symlink():
            kept = path.with_name(f"{path.name}.replaced-{secrets.token_hex(4)}")
            path.rename(kept)
        safefs.write_beneath(path.parent, path.name, io.BytesIO(content), 0o644)
    except OSError as e:
        raise MountError(
            f"{path} was changed so that git would look elsewhere for its settings, "
            f"and it could not be repaired: {e}",
            "Make its folder writable, then run the command again.",
        ) from e
    return kept


def guard_removal(path, repo):
    """Refuse to delete anything under the host repository's git directory."""
    if not repo:
        return
    target = pathlib.Path(path).resolve()
    gitdir = (pathlib.Path(repo) / ".git").resolve()
    if target == gitdir or gitdir in target.parents:
        raise MountError(
            f"refusing to remove {target}: it is inside the host repository's git directory",
            "This is a bug guard; nothing was deleted. Report it with the sandbox id.",
        )
