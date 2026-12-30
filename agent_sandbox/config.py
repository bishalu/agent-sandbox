"""Paths, persistent config, and the flag > env > config > default ladder.

Every path the tool uses is resolved here so nothing else hardcodes a
location. Config precedence is deliberately explicit and testable.
"""

import difflib
import json
import math
import os
import pathlib
import re

from .errors import SandboxError

# Files shipped with the code: the image build context and the templates.
PACKAGE = pathlib.Path(__file__).resolve().parent

# State only: run records and git worktrees store absolute paths under ROOT, so
# it stays put wherever the package is installed.
HOME = pathlib.Path(os.path.expanduser("~"))
ROOT = pathlib.Path(os.environ.get("AGENT_SANDBOX_HOME", HOME / "agent-sandbox"))

WORKTREES = ROOT / "worktrees"
RUNS = ROOT / "runs"
LOGS = ROOT / "logs"
CACHE = ROOT / "cache"
CONFIG_FILE = ROOT / "config.json"
LOCK_DIR = RUNS / ".locks"
IMAGE_STATE = RUNS / ".image-state.json"

IMAGE_DIR = PACKAGE / "image"
DOCKERFILE = IMAGE_DIR / "Dockerfile"
IMAGE_NAME = "agent-sandbox:base"

# Labels let `clean --docker` find exactly our containers and nothing else.
LABEL_MANAGED = "agent-sandbox.managed"
LABEL_ID = "agent-sandbox.id"

# Rootless Docker socket for this user. Resolved at import so a polluted
# inherited environment (WSL interop PATH, stray DOCKER_HOST) cannot leak in.
UID = os.getuid()
DEFAULT_DOCKER_HOST = f"unix:///run/user/{UID}/docker.sock"

# "restricted" is reserved: a start with it is refused, never given a full network.
NETWORKS = ("full", "none", "restricted")

DEFAULTS = {
    "mode": "safe",
    # Docker refuses a limit above the number of CPUs, so 8 would stop every
    # start on a smaller machine. A value the user sets is passed on as it is.
    "cpus": str(min(8, os.cpu_count() or 8)),
    "memory": "16g",
    "pids": 2048,
    "timeout": "12h",
    "network": "full",
    "image": IMAGE_NAME,
    "disk_warn_gb": 40,
    # Persistent agent home: the template every new sandbox's
    # /root/.claude is seeded from. Relative to nothing; give an absolute path.
    "agent_home_template": str(PACKAGE / "templates" / "agent-home"),
    # Host skill directories mounted read-only into every sandbox's
    # /root/.claude/skills/<basename>. List-valued: edit config.json
    # by hand; `config set` handles scalars only.
    "skill_mounts": [],
    # Variables set in every container, as {"NAME": "value"}. Not for secrets:
    # the values are on the docker command line and in `config show`.
    "container_env": {},
    # Gitignored paths copied from the source checkout into every new worktree.
    # A worktree starts with tracked files only, so a repo's `.env` never
    # arrives on its own. Repo-relative files or directories; only
    # entries git ignores are copied. List-valued: edit config.json by hand.
    "worktree_seed": [],
    # Mirror the host's Claude Code plugins into every sandbox: the
    # registries are copied into the agent home and the cache and marketplace
    # directories mount read-only at their host paths.
    "mirror_plugins": True,
    # The memory log's staleness rule: a launch refuses when the newest
    # sample is older than this many seconds by the monotonic clock. Three
    # missed one-minute ticks; the timer's own cadence is not configurable.
    "admission_memlog_max_age_s": 180,
    # Admission control: off by default, so that starts take no global
    # lock unless a host opts in. The budget counts every running container's
    # limit; the floor is the MemAvailable the host keeps.
    "admission_enabled": False,
    "admission_memory_budget": "32g",
    "admission_mem_floor_gb": 8,
    "admission_wait_timeout_s": 1800,
    "admission_wait_interval_s": 30,
    # Disk guard: a launch refuses, at once, when the host drive
    # backing the guest or the guest root has less than this many GiB free.
    # Under WSL a full Windows drive kills the whole VM, because the guest's
    # disk is a file on it. `admission_disk_path` None means auto: /mnt/c when
    # /proc/version names Microsoft (WSL), else /.
    "admission_disk_floor_gb": 20,
    "admission_disk_path": None,
    # The Windows path of the WSL disk file, for `doctor`. None means look for it.
    "admission_vhdx_path": None,
    # Swap allowance per container; None means "equal to memory", so a
    # container cannot spill into the VM's swap.
    "memory_swap": None,
}

_ENV = {
    "mode": "AGENT_SANDBOX_MODE",
    "cpus": "AGENT_SANDBOX_CPUS",
    "memory": "AGENT_SANDBOX_MEMORY",
    "pids": "AGENT_SANDBOX_PIDS",
    "timeout": "AGENT_SANDBOX_TIMEOUT",
    "network": "AGENT_SANDBOX_NETWORK",
    "image": "AGENT_SANDBOX_IMAGE",
    "admission_memlog_max_age_s": "AGENT_SANDBOX_ADMISSION_MEMLOG_MAX_AGE_S",
    "admission_enabled": "AGENT_SANDBOX_ADMISSION_ENABLED",
    "admission_memory_budget": "AGENT_SANDBOX_ADMISSION_MEMORY_BUDGET",
    "admission_mem_floor_gb": "AGENT_SANDBOX_ADMISSION_MEM_FLOOR_GB",
    "admission_wait_timeout_s": "AGENT_SANDBOX_ADMISSION_WAIT_TIMEOUT_S",
    "admission_wait_interval_s": "AGENT_SANDBOX_ADMISSION_WAIT_INTERVAL_S",
    "admission_disk_floor_gb": "AGENT_SANDBOX_ADMISSION_DISK_FLOOR_GB",
    "admission_disk_path": "AGENT_SANDBOX_ADMISSION_DISK_PATH",
    "memory_swap": "AGENT_SANDBOX_MEMORY_SWAP",
}
# Not settings: where the tool's files are, and two that containers are given.
_OTHER_ENV = ("AGENT_SANDBOX_HOME", "AGENT_SANDBOX_ID", "AGENT_SANDBOX_THREADS")

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}

PROC_VERSION = pathlib.Path("/proc/version")
WSL_HOST_DISK = "/mnt/c"


def ensure_dirs():
    for d in (ROOT, WORKTREES, RUNS, LOGS, LOCK_DIR,
              CACHE / "npm", CACHE / "pnpm", CACHE / "pip", CACHE / "uv"):
        d.mkdir(parents=True, exist_ok=True)


def read_config():
    """The settings file as it is, or {} if there is none. A file that cannot
    be read is an error, so that nothing replaces it or runs without it."""
    if not os.path.lexists(CONFIG_FILE):
        return {}
    try:
        data = json.loads(CONFIG_FILE.read_text())
    except (ValueError, OSError) as e:
        raise SandboxError(f"cannot read the settings in {CONFIG_FILE}: {e}",
                           "Correct the file, or move it away to use the defaults.")
    if not isinstance(data, dict):
        raise SandboxError(f"the settings in {CONFIG_FILE} are not a JSON object",
                           'Example: {"memory": "8g"}')
    return data


def load_config():
    """The user's settings, checked. A mistake is an error and never falls back
    to a default: the mistake may be in a setting that protects the user."""
    known = {*_ENV.values(), *_OTHER_ENV}
    for name in os.environ:
        if name.startswith("AGENT_SANDBOX_") and name not in known:
            raise SandboxError(f"unknown variable {name}", _suggest(name, known, "variables"))
    data = read_config()
    for key, value in data.items():
        check(key, value, f"in {CONFIG_FILE}")
    return data


def _suggest(name, known, what):
    close = difflib.get_close_matches(name, known, n=1)
    return f"Did you mean {close[0]!r}?" if close else f"The {what} are: {', '.join(sorted(known))}."


def save_config(data):
    ensure_dirs()
    tmp = CONFIG_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(CONFIG_FILE)


def resolve_source(key, flag_value=None, config=None):
    """(value, tier) with tier one of flag, env, config, default: the same
    ladder as `resolve`, keeping the tier so admission can say where a number
    came from. A bad value is an error in every tier."""
    if flag_value is not None:
        return check(key, flag_value, "given for this run"), "flag"
    env_name = _ENV.get(key)
    if env_name and os.environ.get(env_name):
        return check(key, os.environ[env_name], f"in {env_name}"), "env"
    cfg = load_config() if config is None else config
    if key in cfg and cfg[key] is not None:
        return check(key, cfg[key], f"in {CONFIG_FILE}"), "config"
    return DEFAULTS.get(key), "default"


def resolve(key, flag_value=None, config=None):
    """flag > env > config.json > built-in default."""
    return resolve_source(key, flag_value, config)[0]


def read_proc_version():
    try:
        return PROC_VERSION.read_text()
    except OSError:
        return ""


def host_disk_path(cfg=None, read_version=None):
    """The host drive backing the guest, for the disk guard.

    `admission_disk_path` when set (flag > env > config); otherwise auto:
    /mnt/c when /proc/version names Microsoft, because under WSL the guest
    root is a file (ext4.vhdx) on the Windows drive and that drive filling
    is what kills the VM; / anywhere else.
    """
    return host_disk_path_source(cfg, read_version)[0]


def host_disk_path_source(cfg=None, read_version=None):
    """(path, tier) with tier "auto" when the path was derived, not set."""
    path, tier = resolve_source("admission_disk_path", None, cfg)
    if path:
        return str(path), tier
    version = (read_version or read_proc_version)()
    return (WSL_HOST_DISK if "microsoft" in version.lower() else "/"), "auto"


CGROUP_USER_SLICE = pathlib.Path("/sys/fs/cgroup/user.slice")


def user_manager_cgroup(*parts, uid=None):
    """A path under this user's systemd user manager in the cgroup v2 tree:
    /sys/fs/cgroup/user.slice/user-<uid>.slice/user@<uid>.service/<parts>.
    Rootless Docker's container scopes, the delegated controllers file and
    agent-sandbox.slice all live there; this is the one place the shape is
    spelled out."""
    uid = UID if uid is None else uid
    return CGROUP_USER_SLICE.joinpath(f"user-{uid}.slice", f"user@{uid}.service", *parts)


def slice_cgroup_parts(slice_name):
    """The nested directory names systemd gives a slice: "agent-sandbox.slice"
    lives at agent.slice/agent-sandbox.slice, because a dash in a slice name
    means "child of". A container started with
    --cgroup-parent=agent-sandbox.slice lands under
    user@<uid>.service/agent.slice/agent-sandbox.slice/docker-<id>.scope."""
    stem = slice_name[:-len(".slice")] if slice_name.endswith(".slice") else slice_name
    pieces = stem.split("-")
    return tuple("-".join(pieces[:i]) + ".slice" for i in range(1, len(pieces) + 1))


def slice_cgroup(slice_name, uid=None):
    """The cgroup directory of a user-manager slice, nesting included."""
    return user_manager_cgroup(*slice_cgroup_parts(slice_name), uid=uid)


def as_bool(value):
    """Booleans arrive as JSON booleans from config.json and as strings from
    the environment; both must read the same way."""
    if isinstance(value, bool) or value is None:
        return bool(value)
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValueError(f"not a boolean: {value!r}")


# ---------------------------------------------------------------- what a setting accepts
# Docker takes 0 for a limit as "no limit", so a limit has to be above it.
def _is_number(value):
    return not isinstance(value, bool) and math.isfinite(float(value))


def _is_cpu_limit(value):
    return _is_number(value) and float(value) > 0


def _is_process_limit(value):
    return _is_number(value) and int(value) == float(value) > 0


def _is_text(value):
    return isinstance(value, str) and value != ""


def _is_text_list(value):
    return isinstance(value, list) and all(map(_is_text, value))


def _is_bool(value):
    as_bool(value)
    return True


def _is_memory(value):
    from . import resources
    return not isinstance(value, bool) and resources.parse_memory(value) >= 0


def _is_memory_limit(value):
    from . import resources
    return _is_memory(value) and resources.parse_memory(value) >= 6 * 1024 ** 2     # Docker's least


def _is_time_limit(value):
    from . import resources
    return not isinstance(value, bool) and resources.parse_duration(value) > 0


def _is_seed_list(value):
    return _is_text_list(value) and all(
        entry.strip().strip("/") and not entry.strip().startswith("/")
        and ".." not in pathlib.PurePosixPath(entry.strip()).parts for entry in value)


def _is_variables(value):
    return isinstance(value, dict) and all(
        re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and isinstance(text, str)
        for name, text in value.items())


_NUMBER = (_is_number, "a number")
_MEMORY = (_is_memory, "a size such as 512m or 8g")
_BOOL = (_is_bool, "true or false")
_TEXT = (_is_text, "text")
_TEXT_LIST = (_is_text_list, 'a list such as [".env"]')

# For every key of DEFAULTS: a test, which may also raise, and what it asks for.
_ACCEPTS = {
    "mode": (("fast", "safe").__contains__, "fast or safe"),
    "cpus": (_is_cpu_limit, "a number above 0"),
    "memory": (_is_memory_limit, "a size such as 512m or 8g, and at least 6m"),
    "memory_swap": (lambda v: str(v) == "-1" or _is_memory_limit(v), "a size such as 8g, or -1"),
    "pids": (_is_process_limit, "a whole number above 0"),
    "timeout": (_is_time_limit, "a time such as 45m or 12h, above 0"),
    "network": (NETWORKS.__contains__, f"one of {', '.join(NETWORKS)}"),
    "image": _TEXT,
    "disk_warn_gb": _NUMBER,
    "agent_home_template": _TEXT,
    "skill_mounts": _TEXT_LIST,
    "container_env": (_is_variables, 'a map of names to text such as {"TZ": "UTC"}'),
    "worktree_seed": (_is_seed_list, 'a list of paths inside the repository such as [".env"]'),
    "mirror_plugins": _BOOL,
    "admission_memlog_max_age_s": _NUMBER,
    "admission_enabled": _BOOL,
    "admission_memory_budget": _MEMORY,
    "admission_mem_floor_gb": _NUMBER,
    "admission_wait_timeout_s": _NUMBER,
    "admission_wait_interval_s": _NUMBER,
    "admission_disk_floor_gb": _NUMBER,
    "admission_disk_path": _TEXT,
    "admission_vhdx_path": _TEXT,
}


def check(key, value, where):
    """`value`, or an error saying what is wrong with it and `where` it is set.
    None is accepted for every setting: it means the default."""
    if key not in _ACCEPTS:
        raise SandboxError(f"unknown setting {key!r} {where}", _suggest(key, _ACCEPTS, "settings"))
    accepts, wanted = _ACCEPTS[key]
    try:
        ok = value is None or accepts(value)
    except (TypeError, ValueError, OverflowError, SandboxError):
        ok = False
    if not ok:
        # A variable's value may be private.
        shown = "" if key == "container_env" else f": {value!r}"
        raise SandboxError(f"bad {key} {where}{shown}", f"It must be {wanted}.")
    return value


def parse_value(text):
    """How `config set` reads a value: true/false/null and integers become
    themselves, anything else stays a string. None means "unset the key"."""
    low = text.strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if text.isdigit():
        return int(text)
    return text


def run_docker(args):
    """One docker CLI call with the rootless daemon's environment, output
    captured. Shared by every module that reads the daemon without owning a
    backend (cleanup, admission, memlog)."""
    import subprocess
    return subprocess.run(["docker"] + args, env=docker_env(),
                          capture_output=True, text=True)


def docker_env():
    """A clean environment for docker subprocesses.

    WSL2 inherits a $PATH containing Windows interop entries with spaces,
    which systemd units cannot parse. Docker
    invocations get a deliberately minimal, predictable environment.
    """
    return {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(HOME),
        "XDG_RUNTIME_DIR": f"/run/user/{UID}",
        "DOCKER_HOST": os.environ.get("DOCKER_HOST", DEFAULT_DOCKER_HOST),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }
