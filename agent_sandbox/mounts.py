"""Typed bind mounts and per-run environment.

Everything a container sees beyond the workspace and the package caches is
declared here as a `Mount`: a host path, a container path, a read-only flag,
and a one-word purpose that the run record discloses. Mounts render as
`--mount type=bind,...` rather than `-v`, because `-v` silently creates a
missing host directory (empty, owned by the invoking user) and a forgotten
seeding step would then look like success. `--mount` refuses instead.

Credentials keep their own module and disclosure ladder (credentials.py);
this module owns the non-credential mounts: the persistent agent home, skill
directories, and the git common directory with its overlays. `plan_for()`
composes them for both `run` and `enter`, so the two entry points cannot
drift apart. `complete()` adds the workspace, the package caches and the
credentials: the one list the docker command, the printed summary and the run
record all use.
"""

import os
import pathlib
import re

from . import config, hostgit
from .errors import MountError, SandboxError

# Where the container's HOME lives; mirrors credentials.CONTAINER_HOME.
CONTAINER_HOME = "/root"


class Mount:
    """One bind mount. `purpose` is disclosed in run.json, never the mode alone."""

    def __init__(self, host, container, read_only=False, purpose="mount"):
        self.host = pathlib.Path(host)
        self.container = str(container)
        self.read_only = bool(read_only)
        self.purpose = purpose

    def docker_args(self):
        spec = f"type=bind,src={self.host},dst={self.container}"
        if self.read_only:
            spec += ",ro"
        return ["--mount", spec]

    def to_dict(self):
        return {
            "host": str(self.host),
            "container": self.container,
            "mode": "ro" if self.read_only else "rw",
            "purpose": self.purpose,
        }

    def validate(self):
        """A missing host source is a hard error, never a silent empty dir."""
        if not self.host.exists():
            raise MountError(
                f"mount source does not exist: {self.host} ({self.purpose})",
                "Create it, fix the path in ~/agent-sandbox/config.json, or remove "
                "the entry. agent-sandbox never creates a mount source implicitly.",
            )
        return self


class Volume(Mount):
    """A mount rendered as `-v`, so Docker creates a missing source: a deleted
    package cache comes back empty instead of failing the run."""

    def docker_args(self):
        return ["-v", f"{self.host}:{self.container}" + (":ro" if self.read_only else "")]


def complete(workspace, declared, credentials=None):
    """Every host path one container sees. A path missing here is not mounted."""
    out = [Volume(workspace.path, "/workspace", purpose="workspace")]
    # Shared between sandboxes, never the host's real caches.
    for name, target in (("npm", ".npm"), ("pnpm", ".local/share/pnpm/store"),
                         ("pip", ".cache/pip"), ("uv", ".cache/uv")):
        out.append(Volume(config.CACHE / name, f"{CONTAINER_HOME}/{target}",
                          purpose="package-cache"))
    out += declared or []
    if credentials:
        out += credentials.mounts
    return out


def render(mounts):
    args = []
    for m in mounts or []:
        args += m.docker_args()
    return args


class Plan:
    """What `run` and `enter` both feed into SandboxSpec: mounts plus env."""

    def __init__(self, mounts=None, env=None, trusted=None, warnings=None):
        self.mounts = list(mounts or [])
        self.env = dict(env or {})
        self.trusted = list(trusted or [])      # subset of mounts: rw into host git state
        self.warnings = list(warnings or [])


def plan_for(workspace, cfg, home=None, resources=None):
    """Compose every declared mount and env var for one container.

    One planner for both entry points, so `enter` reproduces exactly what
    `run` mounted, re-deriving the git set from the host each time. Order is
    disclosure order only; Docker sorts by destination when mounting.

    `resources` is the run's ResourceConfig; its thread caps land in
    the env here so every backend gets them. Callers that resolved limits
    from flags pass theirs; otherwise the config's limits decide.
    """
    from . import gitdir                      # gitdir imports Mount from here
    from . import resources as _resources
    if resources is None:
        resources = _resources.ResourceConfig(cfg=cfg)
    plan = Plan()
    if home is not None:
        plan.mounts += home.mounts()
        drift = home.drift()
        if drift:
            plan.warnings.append(drift)
        plan.mounts += skill_mounts(cfg)
        # The host's Claude Code plugins, read-only at their host paths.
        from . import plugins
        plan.mounts += plugins.mounts(cfg)
    if workspace.kind == "worktree":
        common, warning = gitdir.check(workspace.repo)
        real = common or gitdir.common_dir(workspace.repo)
        if real is not None:
            gitdir.require_admin_dir(workspace, real)
            gitdir.repair_pointers(workspace, real)
        if warning:
            plan.warnings.append(warning)
            # Git does not work in there, but the agent could still change
            # the pointer that git on the host follows.
            plan.mounts.append(gitdir.pointer_mount(workspace, "/workspace"))
        elif common is not None:
            git, trusted = gitdir.git_mounts(workspace, common)
            plan.mounts += git
            plan.trusted += trusted
            plan.env.update(gitdir.GIT_ENV)
        else:
            plan.warnings.append(
                f"source repository {workspace.repo} no longer resolves as a git "
                "repository; git will not work inside this sandbox.")
    plan.env.update(git_identity_env(workspace))
    plan.env.update(resources.thread_env())
    plan.env.update(container_env(cfg))         # last, so the user's setting wins
    for m in plan.mounts:
        m.validate()
    return plan


# ---------------------------------------------------------------- skills
def skill_mounts(cfg):
    """Host skill directories, read-only under /root/.claude/skills/.

    Each entry of `skill_mounts` in config.json is expanded and symlink-
    resolved on the host (a ~/.claude/skills entry is usually a symlink into
    a checkout elsewhere; the container cannot follow a host symlink), must
    be a directory, and lands at skills/<basename>. Two entries with the same
    basename would shadow each other, so that is an error too.
    """
    raw = config.resolve("skill_mounts", None, cfg) or []
    if not isinstance(raw, list):
        raise MountError(
            f"skill_mounts in config.json must be a list of paths, got {type(raw).__name__}",
            'Example: "skill_mounts": ["~/.claude/skills/my-skill"]',
        )
    out, seen = [], {}
    for entry in raw:
        src = pathlib.Path(os.path.expanduser(str(entry)))
        real = src.resolve()
        if not real.is_dir():
            raise MountError(
                f"skill_mounts entry is not a directory: {entry} (resolves to {real})",
                "Fix the path in ~/agent-sandbox/config.json or remove the entry.",
            )
        # A directory *of* skills (no SKILL.md of its own, children that have
        # one) expands to one mount per child, so "~/.claude/skills" mirrors
        # the host's whole skill set. Each child is symlink-resolved on its
        # own, because a host skills directory is usually a set of symlinks
        # into a checkout elsewhere, and the container cannot follow them.
        if not (real / "SKILL.md").is_file() and any(
                (c / "SKILL.md").is_file() for c in real.iterdir() if c.is_dir()):
            children = [(c.name, c) for c in sorted(src.iterdir())
                        if c.is_dir() and (c.resolve() / "SKILL.md").is_file()]
        else:
            children = [(src.name, src)]
        for name, child in children:
            if name in seen:
                raise MountError(
                    f"two skill_mounts entries share the name {name!r}: {seen[name]} and {child}",
                    "Skills mount by basename; rename or drop one of them.",
                )
            seen[name] = str(child)
            out.append(Mount(child.resolve(), f"{CONTAINER_HOME}/.claude/skills/{name}",
                             read_only=True, purpose="skill"))
    return out


# ---------------------------------------------------------------- configured variables
def container_env(cfg):
    """The `container_env` setting: variables given to every container.

    Not for secrets: the values are on the docker command line, which any user
    of the machine can list. A secret belongs in a file named by `worktree_seed`.
    """
    env = config.resolve("container_env", None, cfg)
    if not isinstance(env, dict) or not all(
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and isinstance(value, str)
            for name, value in env.items()):
        raise SandboxError(
            "container_env in config.json must map variable names to strings",
            'Example: "container_env": {"TOOLS_HOME": "/opt/tools"}',
        )
    return env


# ---------------------------------------------------------------- git identity
def _git_config(repo, key):
    p = hostgit.run(repo, "config", "--get", key)
    return p.stdout.strip() if p.returncode == 0 else ""


def git_identity_env(workspace):
    """GIT_AUTHOR_* / GIT_COMMITTER_* for the container.

    Resolved per run from the source repository, local config first, then the
    global one — the same answer `git commit` would find on the host. Needed
    because nothing mounts ~/.gitconfig and the read-only overlay on
    .git/config (see git_mounts) makes `git config user.*` fail inside.

    A copy-kind workspace has no repository and no commit phase: no variables.
    A worktree or direct workspace without an identity is an error before the
    container starts, not a mystery `git commit` failure inside it.
    """
    if workspace.kind == "copy" or not workspace.repo:
        return {}
    repo = workspace.repo
    if not pathlib.Path(repo).exists():
        # The source repository moved or was deleted: plan_for warns that git
        # will not work in this sandbox; an identity error on top would hide
        # that warning behind a less useful one.
        return {}
    name = _git_config(repo, "user.name")
    email = _git_config(repo, "user.email")
    if not name or not email:
        raise MountError(
            f"no git identity resolves for {repo} (user.name / user.email)",
            "Set one for the repository (git config user.name / user.email) or "
            "globally (git config --global ...). Commits inside the sandbox "
            "cannot fall back to a container identity.",
        )
    return {
        "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email,
    }
