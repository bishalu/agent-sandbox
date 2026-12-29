"""Workspace lifecycle: git worktrees, copied workspaces, and the --direct lock.

Worktrees live centrally under ~/agent-sandbox/worktrees/ rather than inside
the repo: a path inside the repo shows up in the repo's own
status/ignore/tooling surface and gets swept by cleaning scripts, and
nested worktrees confuse tools that walk upward looking for a repo root.
Central storage keeps the source repo untouched.
"""

import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import stat
import sys

from . import config, gitdir, hostgit, safefs, state
from .errors import LockHeld, RepoError, WorktreeError
from . import locks
from .locks import PidLock

_SLUG = re.compile(r"[^a-z0-9]+")


def slugify(name):
    s = _SLUG.sub("-", str(name).lower()).strip("-")
    return s or "workspace"


def new_sandbox_id(repo_path):
    """<repo-slug>-<8 hex>. Short and unique, no timestamp noise."""
    return f"{slugify(pathlib.Path(repo_path).name)}-{secrets.token_hex(4)}"


def repo_root(path):
    return hostgit.toplevel(path)


def current_branch(root):
    p = hostgit.run(root, "rev-parse", "--abbrev-ref", "HEAD")
    return p.stdout.strip() if p.returncode == 0 else None


def has_commits(root):
    return hostgit.run(root, "rev-parse", "HEAD").returncode == 0


def on_windows_filesystem(path):
    """WSL2: /mnt/... is the Windows filesystem and is markedly slower."""
    return str(pathlib.Path(path).resolve()).startswith("/mnt/")


class Workspace:
    """A resolved workspace ready to be mounted into a container."""

    def __init__(self, sandbox_id, path, kind, repo=None, branch=None, lock=None):
        self.sandbox_id = sandbox_id
        self.path = pathlib.Path(path)
        self.kind = kind          # "worktree" | "copy" | "direct"
        self.repo = str(repo) if repo else None
        self.branch = branch
        self.lock = lock

    def release(self):
        if self.lock:
            self.lock.release()


class DirectLock(PidLock):
    """Advisory per-repo lock, only for --direct.

    Worktree mode needs no lock: separate worktrees cannot race. --direct
    mutates the live checkout, so two concurrent runs genuinely conflict.
    The stale-holder rule lives in `locks.PidLock`.
    """

    def __init__(self, repo):
        super().__init__(config.LOCK_DIR / f"{locks.repo_hash(repo)}.lock", note=str(repo))
        self.repo = str(repo)

    def _held_error(self, holder):
        return LockHeld(
            f"another --direct sandbox is already running against {self.repo}\n"
            f"  lock: {self.path} ({holder})",
            "Wait for it to finish, or drop --direct to use an isolated "
            "worktree instead (worktree runs never conflict).",
        )


def create(target, sandbox_id=None, direct=False):
    """Resolve `target` into a Workspace ready for mounting."""
    target = pathlib.Path(target).expanduser().resolve()
    if not target.exists():
        raise RepoError(
            f"path does not exist: {target}",
            "Pass a path to a git repository or a directory.",
        )

    root = repo_root(target)

    if direct:
        if root is None:
            raise RepoError(
                f"--direct requires a git repository, but {target} is not one",
                "Drop --direct to run against a copied workspace instead.",
            )
        sid = sandbox_id or new_sandbox_id(root)
        lock = DirectLock(root).acquire()
        return Workspace(sid, root, "direct", repo=root,
                         branch=current_branch(root), lock=lock)

    if root is not None:
        sid = sandbox_id or new_sandbox_id(root)
        dest = config.WORKTREES / sid
        branch = f"agent-sandbox/{sid}"
        if not has_commits(root):
            raise RepoError(
                f"repository has no commits yet: {root}",
                "Make an initial commit, then run agent-sandbox again "
                "(a worktree needs a commit to branch from).",
            )
        hostgit.refuse_links(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # An agent can move the source branch, so the files checked out may be
        # its own. Relative pointers would not resolve at /workspace.
        filters = hostgit.unsafe_filters(root)
        if filters:
            print("agent-sandbox: warning: git filters not applied in the sandbox, since they "
                  f"could run a file an agent edited: {', '.join(filters)}", file=sys.stderr)
        p = hostgit.run(root, *hostgit.AGENT_FILES, "-c", "worktree.useRelativePaths=false",
                        "worktree", "add", "-b", branch, dest, "HEAD",
                        **hostgit.filters_off(filters))
        if p.returncode != 0:
            raise WorktreeError(
                f"git worktree add failed for {root}\n{p.stderr.strip()}",
                "Check the repository state and try again.",
            )
        return Workspace(sid, dest, "worktree", repo=root, branch=branch)

    # Not a git repo: copy into an isolated workspace.
    sid = sandbox_id or new_sandbox_id(target)
    dest = config.WORKTREES / sid
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(target, dest, symlinks=True, dirs_exist_ok=False)
    return Workspace(sid, dest, "copy", repo=target)


SEED_MANIFEST = "seed-manifest.json"


class SeedResult(tuple):
    """(copied, warnings), so `copied, warnings = seed(...)` keeps working,
    plus `.kept`: the repo-relative files left alone because the run changed
    them. A gate reads `.kept` to mark evidence from this worktree dirty."""

    def __new__(cls, copied, warnings, kept):
        self = super().__new__(cls, (copied, warnings))
        self.kept = kept
        return self

    @property
    def copied(self):
        return self[0]

    @property
    def warnings(self):
        return self[1]


def _sha256(f):
    h = hashlib.sha256()
    for chunk in iter(lambda: f.read(1 << 20), b""):
        h.update(chunk)
    return h.hexdigest()


def _refresh(top, rel, source, recorded, first):
    """Copy the open host file `source` to `rel` in the worktree `top`. Returns
    its sha256, or None when what is there is the run's and was kept."""
    digest = _sha256(source)
    source.seek(0)
    try:
        try:
            with safefs.open_beneath(top, rel) as have:
                if not first and _sha256(have) not in (recorded, digest):
                    return None
        except FileNotFoundError:
            pass
        safefs.write_beneath(top, rel, source, stat.S_IMODE(os.fstat(source.fileno()).st_mode))
    except safefs.Refused:
        return None                 # a link or a folder the run put there
    return digest


def _seed_files(src, rel):
    """(source file, repo-relative posix path) for every file under a seed entry.
    Symlinks in the source are followed, as the copy always did."""
    if not src.is_dir():
        yield src, rel
        return
    for dirpath, dirnames, filenames in os.walk(src, followlinks=True):
        dirnames.sort()
        base = pathlib.Path(dirpath)
        for name in sorted(filenames):
            f = base / name
            yield f, str(pathlib.PurePosixPath(rel) / f.relative_to(src).as_posix())


def _load_manifest(path):
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}              # unreadable: treat every existing copy as unrecorded
    files = data.get("files") if isinstance(data, dict) else None
    return files if isinstance(files, dict) else {}


def seed(ws, paths, manifest=None):
    """Copy gitignored paths from the source checkout into a worktree.

    Runs on creation and again on every `enter`, so the host checkout stays the
    source of truth for secrets: a key rotated on the host reaches the sandbox.

    `git worktree add` gives a worktree the tracked files only, so the secrets a
    repo keeps in a gitignored `.env` never arrive on their own and an agent
    runs against a silently degraded setup. `worktree_seed` in config.json
    lists repo-relative paths (files or directories) to copy in after creation.

    Only paths git ignores in the source repo are copied: a tracked path is
    already in the worktree, and an untracked-but-not-ignored one would be a
    commit waiting to happen inside the sandbox. Entries missing from the
    source are skipped (a repo without a `.env` has nothing to seed). Copies
    preserve permissions, so a 0600 `.env` stays 0600.

    A refresh never overwrites what the run changed. Each copy's sha256 is
    recorded per file in `manifest` (default runs/<id>/seed-manifest.json,
    never inside the worktree, where it could be committed). On a later seed a
    file is copied when its worktree copy is missing or still matches the
    record; otherwise the run changed it (or replaced it with a symlink or
    directory), so it is kept and a warning names the path, never its
    contents. Directories follow the rule per file; files only the worktree
    has are left alone. With no manifest at all, everything is copied.

    Returns a SeedResult: unpacks to (copied, warnings), the seed entries at
    least one of whose files is in place from the source and one warning per
    non-gitignored or kept path; `.kept` lists the kept files.
    """
    if not paths:
        return SeedResult([], [], [])
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise WorktreeError(
            "worktree_seed in config.json must be a list of repo-relative paths, "
            f"got {type(paths).__name__}",
            'Example: "worktree_seed": [".env", "secrets"]',
        )
    if ws.kind != "worktree" or not ws.repo:
        return SeedResult([], [], [])
    root = pathlib.Path(ws.repo)
    manifest = pathlib.Path(manifest) if manifest else \
        config.RUNS / require_sandbox_id(ws.sandbox_id) / SEED_MANIFEST
    wt = ws.path.resolve()
    if manifest.resolve() == wt or wt in manifest.resolve().parents:
        raise WorktreeError(
            f"seed manifest {manifest} is inside the worktree {ws.path}",
            "Keep the manifest in the sandbox's run directory, where it cannot be committed.",
        )
    recorded = _load_manifest(manifest)
    first = recorded is None
    recorded = dict(recorded or {})
    copied, warnings, kept = [], [], []
    for raw in paths:
        rel = raw.strip().strip("/")
        parts = pathlib.PurePosixPath(rel).parts
        if not rel or pathlib.PurePosixPath(raw.strip()).is_absolute() or ".." in parts:
            raise WorktreeError(
                f"worktree_seed entry must be a relative path inside the repo: {raw!r}",
                'Example: "worktree_seed": [".env", "secrets"]',
            )
        src = root / rel
        if not src.exists():
            continue
        p = hostgit.run(root, "check-ignore", "-q", "--", rel)
        if p.returncode != 0:
            warnings.append(
                f"worktree_seed: {rel} is not gitignored in {root}; not copied "
                "(a tracked path is already in the worktree, and an untracked one "
                "would be committed from inside the sandbox)")
            continue
        placed = False
        for src_file, frel in _seed_files(src, rel):
            real = src_file.resolve()
            with safefs.open_beneath(real.parent, real.name) as source:
                digest = _refresh(wt, frel, source, recorded.get(frel), first)
            if digest is None:
                kept.append(frel)
                warnings.append(f"worktree_seed: kept run-modified seed path {frel}")
                continue
            recorded[frel] = digest
            placed = True
        if placed:
            copied.append(rel)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest.with_name(manifest.name + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "files": recorded}, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, manifest)
    return SeedResult(copied, warnings, kept)


def reopen(sandbox_id):
    """Workspace for an existing sandbox id, or None. Like `create`, it holds
    the lock of a --direct checkout until `release`."""
    from .metadata import RunRecord
    rec = RunRecord.load(sandbox_id)
    if rec is None:
        return None
    path = rec.data.get("workspace")
    if not path or not pathlib.Path(path).exists():
        return None
    ws = recorded(sandbox_id, rec)
    if ws.kind == "direct":
        ws.lock = DirectLock(ws.repo).acquire()
    return ws


def recorded(sandbox_id, rec):
    """The Workspace a run record (or None) describes, whether or not it still exists."""
    data = rec.data if rec else {}
    return Workspace(sandbox_id, data.get("workspace") or config.WORKTREES / sandbox_id,
                     data.get("workspace_kind") or "worktree",
                     repo=data.get("repo"), branch=data.get("branch"))


def unsaved_work(ws):
    """Why removing this workspace would lose work; empty when it would not."""
    present = ws.path.exists()
    if not present and (ws.kind == "copy" or not ws.repo or not pathlib.Path(ws.repo).exists()):
        return []                  # neither a folder nor a branch is left to remove
    if ws.kind == "copy":
        return ["a copied workspace, whose changes cannot be checked"]
    if not ws.repo:
        return ["no record of its source repository, so its changes cannot be checked"]
    reasons = []
    if present:
        _repair_pointers(ws)
        if has_uncommitted_work(ws):
            reasons.append("uncommitted changes")
        nested = nested_repositories(ws)
        if nested:
            reasons.append(f"a nested repository ({', '.join(map(repr, nested))})")
    ahead = unpushed_commits(ws)
    if ahead is None:
        reasons.append("commits git could not check")
    elif ahead:
        # Ids only: an agent wrote the messages, and this reaches a terminal.
        named = ", ".join(ahead[:NAMED_COMMITS]) + (", ..." if len(ahead) > NAMED_COMMITS else "")
        reasons.append(f"{len(ahead)} commit(s) not present on any other branch ({named})")
    return reasons


NAMED_COMMITS = 5


def _repair_pointers(ws):
    common = gitdir.common_dir(ws.repo)
    if common is not None:
        gitdir.repair_pointers(ws, common)


def has_uncommitted_work(ws):
    """True if the worktree holds changes that would be lost by removal."""
    # Untracked files are asked for by name: a repository can hide them.
    p = hostgit.run_in_worktree(ws.path, ws.repo, "status", "--porcelain",
                                "--ignore-submodules=all", "--untracked-files=normal")
    return p.returncode != 0 or bool(p.stdout.strip())


def nested_repositories(ws):
    """Repositories the index links to that have content here. Git is never run
    in one, because its settings are the agent's, so its work counts as unsaved."""
    p = hostgit.run_in_worktree(ws.path, ws.repo, "ls-files", "--stage", "-z")
    links = [entry.partition("\t")[2] for entry in p.stdout.split("\0")
             if entry.startswith("160000 ")]
    return [rel for rel in links if not _is_empty(ws.path / rel)]


def _is_empty(path):
    try:
        return not path.is_symlink() and not any(path.iterdir())
    except FileNotFoundError:
        return True
    except OSError:
        return False


def unpushed_commits(ws):
    """Ids of the commits no other branch or remote holds, on the
    worktree's checkout and on the sandbox branch, since an agent can leave
    that branch and removal deletes both. None when git cannot say.

    Asked of the source repository, which keeps both when the worktree's
    folder is gone.
    """
    tips = []
    if ws.path.exists() or (hostgit.locate(ws.repo)[1] / "worktrees" / ws.path.name).exists():
        tips.append(f"worktrees/{ws.path.name}/HEAD")
    if ws.branch:
        # A branch that is gone prints nothing; a broken one prints a warning,
        # and is kept here so that the count fails on it.
        ref = f"refs/heads/{ws.branch}"
        p = hostgit.run(ws.repo, "for-each-ref", ref)
        if p.returncode != 0 or p.stdout or p.stderr:
            tips.append(ref)
    if not tips:
        return []
    # --exclude patterns for --branches are matched against the short name
    # (no refs/heads/ prefix); with the prefix the sandbox branch was never
    # excluded and this always returned 0, so the guard never fired.
    p = hostgit.run(ws.repo, "rev-list", "--abbrev-commit", *tips, "--not",
                    "--exclude=agent-sandbox/*", "--branches", "--remotes", "--")
    return p.stdout.split() if p.returncode == 0 else None


SANDBOX_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def require_sandbox_id(sandbox_id):
    """One id names one sandbox. An empty id once resolved `RUNS / ""` and
    `WORKTREES / ""` to the roots themselves and rm --force emptied both,
    so an id must be a single non-empty path segment."""
    if not isinstance(sandbox_id, str) or not SANDBOX_ID_RE.match(sandbox_id) or ".." in sandbox_id:
        raise WorktreeError(
            f"not a sandbox id: {sandbox_id!r}",
            "Pass one id as `agent-sandbox list` prints it, for example myrepo-1a2b3c4d.",
        )
    return sandbox_id


def _inside(path, root):
    path, root = pathlib.Path(path).resolve(), pathlib.Path(root).resolve()
    return path != root and root in path.parents


def remove(sandbox_id, force=False, keep_in_use=False):
    """Remove a sandbox workspace. Refuses to discard work, or to remove a
    sandbox in use, unless forced. `keep_in_use` keeps the second refusal
    even when forced, for a sweep, where the user named no sandbox."""
    from .metadata import RunRecord
    require_sandbox_id(sandbox_id)
    rec = RunRecord.load(sandbox_id)
    ws = recorded(sandbox_id, rec)
    path, kind, repo = ws.path, ws.kind, ws.repo

    if kind == "direct":
        # A --direct run has no workspace of ours: it used the real checkout.
        # Removing it clears the run record only, and never touches the repo.
        if not force:
            raise WorktreeError(
                f"{sandbox_id} was a --direct run against your real checkout",
                "There is no sandbox workspace to delete. To clear just its run "
                f"record and logs:\n  agent-sandbox rm {sandbox_id} --force",
            )
        run_dir = config.RUNS / sandbox_id
        gitdir.guard_removal(run_dir, repo)
        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)
        return True

    if not _inside(path, config.WORKTREES) and kind == "worktree":
        raise WorktreeError(
            f"refusing to remove {path}: not a sandbox worktree under {config.WORKTREES}",
            "The record's workspace path is outside the worktrees directory; inspect it by hand.",
        )
    if keep_in_use or not force:
        why = state.in_use(sandbox_id, rec, state.containers())
        if why:
            raise WorktreeError(
                f"{sandbox_id} is in use ({why}) — refusing to delete",
                f"See what it is doing: agent-sandbox status {sandbox_id}\n"
                f"  Then, if you really want it gone: agent-sandbox rm {sandbox_id} --force",
            )
    if not force:
        what = unsaved_work(ws)
        if what:
            raise WorktreeError(
                f"{sandbox_id} has {' and '.join(what)} — refusing to delete",
                f"Inspect it first: agent-sandbox enter {sandbox_id}\n"
                f"  Then, if you really want it gone: agent-sandbox rm {sandbox_id} --force",
            )

    # Never delete anything inside the host repository's git directory, which
    # the sandbox mounts read-write. Only the worktree, its branch and our own
    # run directory are ours to remove.
    gitdir.guard_removal(path, repo)
    gitdir.guard_removal(config.RUNS / sandbox_id, repo)
    if repo and pathlib.Path(repo).exists() and kind == "worktree":
        hostgit.refuse_links(repo)
        if path.exists():
            _repair_pointers(ws)
        hostgit.run(repo, *hostgit.AGENT_FILES, "worktree", "remove", "--force", path)
        if ws.branch:
            hostgit.run(repo, "branch", "-D", ws.branch)
        hostgit.run(repo, "worktree", "prune")

    if path.exists():
        shutil.rmtree(path, ignore_errors=True)

    run_dir = config.RUNS / sandbox_id
    if run_dir.exists():
        shutil.rmtree(run_dir, ignore_errors=True)
    return True
