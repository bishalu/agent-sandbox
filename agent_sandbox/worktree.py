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
import shlex
import shutil
import stat
import sys

from . import config, gitdir, hostgit, safefs, state
from .errors import LockHeld, RepoError, SandboxNotFound, WorktreeError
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


def _use_lock(sandbox_id):
    """Shared by every launch of the sandbox, exclusive for its removal. Not
    named `.lock`, which `doctor` expects to hold a pid."""
    return locks.FileFlock(config.LOCK_DIR / f"{sandbox_id}.in-use")


class Workspace:
    """A resolved workspace ready to be mounted into a container."""

    def __init__(self, sandbox_id, path, kind, repo=None, branch=None, lock=None):
        self.sandbox_id = sandbox_id
        self.path = pathlib.Path(path)
        self.kind = kind          # "worktree" | "copy" | "direct"
        self.repo = str(repo) if repo else None
        self.branch = branch
        self.lock = lock
        self.in_use = _use_lock(sandbox_id)

    def hold(self):
        """Keep the sandbox from being removed until `release` or the end of
        this process. Waits for a removal under way, then finds it gone."""
        self.in_use.acquire(shared=True)
        if not self.path.exists():
            raise SandboxNotFound(f"sandbox {self.sandbox_id} has just been removed",
                                  "agent-sandbox list")

    def release(self):
        self.in_use.release()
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


def check_target(target, direct=False):
    """(folder, its repository or None), or an error if `create` could not make
    a workspace from it. Makes nothing, so a launch asks before it builds an image."""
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
    elif root is not None:
        if not has_commits(root):
            raise RepoError(
                f"repository has no commits yet: {root}",
                "Make an initial commit, then run agent-sandbox again "
                "(a worktree needs a commit to branch from).",
            )
    else:
        for private in (config.WORKTREES.resolve(), config.HOME.resolve()):
            if target == private or target in private.parents:
                raise RepoError(
                    f"{target} is not a git repository, and copying it into a sandbox would copy "
                    f"{private} with it",
                    "Pass the folder of one project.",
                )
    return target, root


def create(target, sandbox_id=None, direct=False):
    """Resolve `target` into a Workspace ready for mounting."""
    target, root = check_target(target, direct)

    if direct:
        sid = sandbox_id or new_sandbox_id(root)
        lock = DirectLock(root).acquire()
        return Workspace(sid, root, "direct", repo=root,
                         branch=current_branch(root), lock=lock)

    if root is not None:
        sid = sandbox_id or new_sandbox_id(root)
        dest = config.WORKTREES / sid
        ws = Workspace(sid, dest, "worktree", repo=root, branch=f"agent-sandbox/{sid}")
        hostgit.check_worktrees(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Relative pointers would not resolve at /workspace. Git would copy the
        # sparse checkout list to where every sandbox can read it, even if an
        # agent had made it a link to a private file.
        _require(root, hostgit.run(
            root, "-c", "worktree.useRelativePaths=false",
            "-c", "core.sparseCheckout=false",
            "worktree", "add", "--no-checkout", "-b", ws.branch, dest, "HEAD", limited=False))
        try:
            _check_out(ws)
        except BaseException:           # Ctrl-C, for one
            _delete(dest)
            _forget_worktree(ws)
            raise
        return ws

    # Not a git repo: copy into an isolated workspace.
    sid = sandbox_id or new_sandbox_id(target)
    dest = config.WORKTREES / sid
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(target, dest, symlinks=True, dirs_exist_ok=False)
    return Workspace(sid, dest, "copy", repo=target)


def _require(root, p):
    if p.returncode != 0:
        raise WorktreeError(
            f"git worktree add failed for {root}\n{p.stderr.strip()}",
            "Check the repository state and try again.",
        )


def _check_out(ws):
    """Put the files in a new worktree, as `git worktree add` would. An agent
    can move the source branch, so they may be its own, and the user's settings
    can name a filter for this branch or folder only. So git is asked for the
    filters once both exist."""
    filters = hostgit.filters(ws.path, ws.repo)
    if filters:
        print("agent-sandbox: warning: git filters are not run for a sandbox's files, since an "
              f"agent could misuse them: {', '.join(filters)}. A file that needs one is left as "
              "git stores it: for git-lfs a small pointer, for git-crypt the encrypted content.\n"
              "  → If the work needs the real files, fetch them inside the sandbox. For git-lfs, "
              "install it there, then: git lfs install --skip-repo && git lfs pull",
              file=sys.stderr)
    _require(ws.repo, hostgit.run_in_worktree(
        ws.path, ws.repo, "reset", "--hard", "--no-recurse-submodules",
        limited=False))                 # a large checkout takes as long as it takes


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


def _size(f):
    return os.fstat(f.fileno()).st_size


def _refresh(top, rel, source, recorded, first):
    """Copy the open host file `source` to `rel` in the worktree `top`. Returns
    its sha256, or None when what is there is the run's and was kept. `recorded`
    is the (sha256, size) of the last copy; an older version kept no size."""
    digest = _sha256(source)
    source.seek(0)
    try:
        try:
            with safefs.open_beneath(top, rel) as have:
                # Sizes first: the run can leave a file that takes days to read.
                ours = [known for known, size in dict([recorded, (digest, _size(source))]).items()
                        if known and size in (None, _size(have))]
                if not first and (not ours or _sha256(have) not in ours):
                    return None
        except FileNotFoundError:
            pass
        safefs.write_beneath(top, rel, source, stat.S_IMODE(os.fstat(source.fileno()).st_mode))
    except (safefs.Refused, PermissionError):
        return None                 # a link or a folder the run put there, or a file it locked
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


def _load_manifest(path, key="files"):
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}              # unreadable: treat every existing copy as unrecorded
    files = data.get(key) if isinstance(data, dict) else None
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
    sizes = dict(_load_manifest(manifest, "sizes") or {})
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
                size = _size(source)
                digest = _refresh(wt, frel, source, (recorded.get(frel), sizes.get(frel)), first)
            if digest is None:
                kept.append(frel)
                warnings.append(f"worktree_seed: kept run-modified seed path {frel}")
                continue
            recorded[frel], sizes[frel] = digest, size
            placed = True
        if placed:
            copied.append(rel)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest.with_name(manifest.name + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "files": recorded, "sizes": sizes},
                              indent=2, sort_keys=True) + "\n")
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
    if hostgit.in_sandbox_workspace(ws.repo):
        return ["another sandbox's workspace as its source, so its changes cannot be checked"]
    reasons = []
    if present:
        _repair_pointers(ws)
        if has_uncommitted_work(ws):
            reasons.append("uncommitted changes")
        hidden, nested = unseen_by_status(ws)
        if hidden:
            reasons.append(f"{len(hidden)} file(s) whose changes git was told to ignore "
                           f"({_some(map(repr, hidden))})")
        if nested:
            reasons.append(f"a nested repository ({', '.join(map(repr, nested))})")
    if has_autostash(ws):
        reasons.append("changes set aside by --autostash")
    ahead = unpushed_commits(ws)
    if ahead is None:
        reasons.append("commits git could not check")
    elif ahead:
        # Ids only: an agent wrote the messages, and this reaches a terminal.
        reasons.append(f"{len(ahead)} commit(s) not present on any other branch ({_some(ahead)})")
    return reasons


def _some(names, limit=5):
    names = list(names)
    return ", ".join(names[:limit]) + (", ..." if len(names) > limit else "")


def _repair_pointers(ws):
    common = gitdir.common_dir(ws.repo)
    if common is not None:
        gitdir.repair_pointers(ws, common)


def has_uncommitted_work(ws):
    """True if the worktree holds changes that would be lost by removal."""
    # Untracked files are asked for by name: a repository can hide them. A
    # submodule's own settings are the agent's, so git must not look into one.
    p = hostgit.run_in_worktree(ws.path, ws.repo, "status", "--porcelain",
                                "--ignore-submodules=all", "--untracked-files=normal")
    # A folder git may not read is only a warning, with exit code 0.
    if p.returncode != 0 or p.stdout.strip() or p.stderr.strip():
        return True
    # That leaves out a staged submodule change too. This compares the index
    # with the commit, and looks at no file.
    return hostgit.run_in_worktree(ws.path, ws.repo, "diff-index", "--cached", "--quiet",
                                   "--ignore-submodules=none", "HEAD", "--").returncode != 0


def unseen_by_status(ws):
    """What `git status` leaves out: (files marked skip-worktree or
    assume-unchanged that are here, changed or not; repositories the index links
    to that have content here, or that were made in a folder with tracked files).
    Git is never run in one of those, because its settings are the agent's, so
    its work counts as unsaved."""
    p = hostgit.run_in_worktree(ws.path, ws.repo, "ls-files", "-v", "--stage", "-z")
    hidden, nested, folders = [], [], set()
    for entry in filter(None, p.stdout.split("\0")):
        about, _, rel = entry.partition("\t")
        mark, mode, *_ = about.split()
        folder = rel.rpartition("/")[0]
        while folder and folder not in folders:
            folders.add(folder)
            folder = folder.rpartition("/")[0]
        if mode == "160000":
            if not _is_empty(ws.path / rel):
                nested.append(rel)
        elif (mark == "S" or mark.islower()) and os.path.lexists(ws.path / rel):
            hidden.append(rel)
    # A folder replaced by a link is a change that status shows.
    nested += [folder for folder in sorted(folders) if os.path.lexists(ws.path / folder / ".git")]
    return hidden, nested


def has_autostash(ws):
    """Whether a stopped rebase or merge holds changes, which no branch does."""
    admin = _admin_dir(ws)
    return any(os.path.lexists(admin / name) for name in
               ("rebase-merge/autostash", "rebase-apply/autostash", "MERGE_AUTOSTASH"))


def _admin_dir(ws):
    """Where git keeps this worktree's own state, in the source repository."""
    return hostgit.locate(ws.repo)[1] / "worktrees" / ws.path.name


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
    if ws.path.exists() or _admin_dir(ws).exists():
        hostgit.check_worktrees(ws.repo, ws.path.name)
        tips.append(f"worktrees/{ws.path.name}/HEAD")
    if ws.branch:
        # A branch that is gone prints nothing; a broken one prints a warning,
        # and is kept here so that the count fails on it.
        ref = f"refs/heads/{ws.branch}"
        p = hostgit.run(ws.repo, "for-each-ref", ref)
        if p.returncode != 0 or p.stdout or p.stderr:
            tips.append(ref)
    return _on_no_other_branch(ws, tips)


def _on_no_other_branch(ws, tips):
    """Ids of the commits reachable from `tips` alone; None when git cannot say."""
    if not tips:
        return []
    # A branch that only points to another one holds nothing by itself.
    p = hostgit.run(ws.repo, "for-each-ref", "--format=%(symref) %(refname)",
                    "refs/heads", "refs/remotes")
    aliases = [line.partition(" ")[2] for line in p.stdout.splitlines() if line[:1] != " "]
    # --exclude patterns for --branches are matched against the short name
    # (no refs/heads/ prefix); with the prefix the sandbox branch was never
    # excluded and this always returned 0, so the guard never fired.
    held = ["--exclude=agent-sandbox/*"]
    for option, prefix in (("--branches", "refs/heads/"), ("--remotes", "refs/remotes/")):
        held += [f"--exclude={ref.removeprefix(prefix)}" for ref in aliases
                 if ref.startswith(prefix)]
        held.append(option)
    p = hostgit.run(ws.repo, "rev-list", "--abbrev-commit", *tips, "--not", *held, "--")
    return p.stdout.split() if p.returncode == 0 else None


def _name_commits_left_behind(ws):
    """Print the commits the worktree has had checked out and no branch holds,
    since removal deletes the log that names them. Not a reason to refuse:
    amending and rebasing leave the same traces. Nor is failing to name them."""
    try:
        hostgit.check_worktrees(ws.repo, ws.path.name)
        p = hostgit.run(ws.repo, "rev-list", "--walk-reflogs",
                        f"worktrees/{ws.path.name}/HEAD", "--")
        left = _on_no_other_branch(ws, sorted(set(p.stdout.split())))
    except RepoError as e:
        print(f"agent-sandbox: warning: commits that {ws.sandbox_id} leaves on no branch could "
              f"not be named: {e}", file=sys.stderr)
        return
    if left:
        print(f"agent-sandbox: {ws.sandbox_id} leaves {len(left)} commit(s) that no other branch "
              f"holds: {_some(left, 20)}\n"
              f"  → Git deletes them in time. To keep one: git -C {shlex.quote(ws.repo)} branch "
              "<name> <id>", file=sys.stderr)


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


def after_run(ws):
    """Raise, naming it, if the run left something in the shared git directory.
    Otherwise forget what was there before, unless the sandbox is still used."""
    from .metadata import RunRecord
    if ws.kind == "copy":
        return
    lock = _use_lock(ws.sandbox_id)
    alone = lock.acquire(blocking=False)
    try:
        hostgit.locate(ws.repo)
        up = state.containers()
        if alone and up is not None and not state.in_use(
                ws.sandbox_id, RunRecord.load(ws.sandbox_id), up):
            hostgit.forget_entries(ws.sandbox_id)
    finally:
        lock.release()


def remove(sandbox_id, force=False, keep_in_use=False):
    """Remove a sandbox workspace. Refuses to discard work, or to remove a
    sandbox in use, unless forced; its containers are then stopped.
    `keep_in_use` keeps the second refusal even when forced, for a sweep, where
    the user named no sandbox."""
    from .metadata import RunRecord
    require_sandbox_id(sandbox_id)
    run_dir = config.RUNS / sandbox_id
    if not run_dir.exists() and not (config.WORKTREES / sandbox_id).exists():
        raise SandboxNotFound(f"no sandbox {sandbox_id!r}", "agent-sandbox list")
    lock = _use_lock(sandbox_id)
    alone = lock.acquire(blocking=False)
    try:
        rec = RunRecord.load(sandbox_id)        # not before: a start may just have ended
        _remove(recorded(sandbox_id, rec), rec, run_dir, force,
                check_use=keep_in_use or not force, alone=alone)
        if alone:                               # or its holder's lock would guard nothing
            lock.path.unlink(missing_ok=True)
    finally:
        lock.release()
    return True


def _remove(ws, rec, run_dir, force, check_use, alone):
    sandbox_id, path, repo = ws.sandbox_id, ws.path, ws.repo

    if ws.kind == "direct":
        # A --direct run has no workspace of ours: it used the real checkout.
        # Removing it clears the run record only, and never touches the repo.
        if not force:
            raise WorktreeError(
                f"{sandbox_id} was a --direct run against your real checkout",
                "There is no sandbox workspace to delete. To clear just its run "
                f"record and logs:\n  agent-sandbox rm {sandbox_id} --force",
            )
        gitdir.guard_removal(run_dir, repo)
        _delete(run_dir)
        return

    if not _inside(path, config.WORKTREES) and ws.kind == "worktree":
        raise WorktreeError(
            f"refusing to remove {path}: not a sandbox worktree under {config.WORKTREES}",
            "The record's workspace path is outside the worktrees directory; inspect it by hand.",
        )
    if check_use:
        why = state.in_use(sandbox_id, rec, state.containers()) or (
            None if alone else "a command is starting or running it")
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
    gitdir.guard_removal(run_dir, repo)
    # Before git looks for what the containers left, so that nothing comes later.
    writing = _stop_containers(sandbox_id) or (
        None if alone else "a command that starts or runs it has not ended")
    if ws.kind != "worktree" or not repo or not pathlib.Path(repo).exists():
        _delete(path)
    elif hostgit.in_sandbox_workspace(repo):
        # Only an older version made these. Git there is another agent's.
        _delete(path)
        print(f"agent-sandbox: warning: {sandbox_id} was made from another sandbox's workspace, "
              f"where git is not run, so its branch {ws.branch} stays in the repository",
              file=sys.stderr)
    elif gitdir.common_dir(repo) is None:
        _delete(path)
        print(f"agent-sandbox: warning: git cannot use {repo}, so whatever it still holds of "
              f"{sandbox_id} stays there, such as the branch {ws.branch}", file=sys.stderr)
    else:
        _name_commits_left_behind(ws)
        if path.exists():
            _repair_pointers(ws)
        # The folders go first: then git has none of the agent's files to read.
        _delete(path)
        _forget_worktree(ws)
    if writing and (run_dir / hostgit.ENTRIES).exists():
        _delete_all_but_the_note(ws, run_dir, writing)
    else:
        _delete(run_dir)


def _stop_containers(sandbox_id):
    """Kill the sandbox's containers. Returns why one may still run, or None."""
    up = state.containers()
    ours = sorted(name for name, sid in (up or {}).items() if sid == sandbox_id)
    if ours:
        print(f"agent-sandbox: stopping {', '.join(ours)}", file=sys.stderr)
        config.run_docker(["rm", "-f", *ours])
        up = state.containers(running=True)
    if up is None:
        return "Docker does not answer"
    left = sorted(name for name, sid in up.items() if sid == sandbox_id)
    return f"container {', '.join(left)} could not be stopped" if left else None


def _delete_all_but_the_note(ws, run_dir, writing):
    """What still runs can add to the shared git directory. Without the note
    that would never be named, and without the record no later `rm` would look."""
    for path in run_dir.iterdir():
        if path.name in (hostgit.ENTRIES, "run.json"):
            continue
        if path.is_dir() and not path.is_symlink():
            _delete(path)
        else:
            path.unlink(missing_ok=True)     # the ending command may have moved it
    print(f"agent-sandbox: warning: {writing}, so {ws.sandbox_id} may still write to the git "
          f"directory of {ws.repo}. Its record is kept, with the list of what was there, so that "
          "anything new is named\n"
          f"  → When nothing of it runs any more: agent-sandbox rm {ws.sandbox_id}",
          file=sys.stderr)


def _delete(path):
    if path.exists():
        safefs.delete_folder(path)
    if path.exists():
        raise WorktreeError(f"could not delete all of {path}",
                            "See who owns what is left, then run the command again.")


def _forget_worktree(ws):
    """Delete git's record of this worktree, locked, damaged or not, and the
    sandbox branch. No other worktree is pruned: one may be on a disk not
    plugged in. Not `git worktree remove`, which first reads what the agent
    left in the record."""
    admin = _admin_dir(ws)
    _delete(admin)
    try:
        admin.parent.rmdir()            # as git does after the last one
    except OSError:
        pass
    if ws.branch:
        try:
            hostgit.check_worktrees(ws.repo)
        except RepoError as e:
            raise RepoError(f"the branch {ws.branch} was not deleted: {e.message}",
                            f"{e.remedy}\n  Then run the command again.") from e
        p = hostgit.run(ws.repo, "branch", "-D", ws.branch)
        left = hostgit.run(ws.repo, "for-each-ref", f"refs/heads/{ws.branch}")
        # It may be gone already, which is no failure.
        if p.returncode != 0 and (left.stdout or left.stderr):
            raise WorktreeError(f"the branch {ws.branch} was not deleted: {p.stderr.strip()}",
                                "Fix what git reports, then run the command again.")
