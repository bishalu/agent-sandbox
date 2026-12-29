"""Base image build and fingerprinting (spec R-11).

Every file under agent_sandbox/image/ (Dockerfile, lockfiles, template files)
is hashed; a changed hash or a missing image triggers a rebuild. This avoids
the stale-image trap where an edited Dockerfile or lockfile keeps serving the
previously built image.

Only the tool's own tag, config.IMAGE_NAME, is ever built. An image the user
names with --image is used as it is.
"""

import hashlib
import json
import subprocess
import sys

from . import config
from .errors import ImageError


def fingerprint():
    if not config.DOCKERFILE.exists():
        raise ImageError(
            f"Dockerfile missing at {config.DOCKERFILE}",
            "The installation is incomplete; reinstall agent-sandbox.",
        )
    h = hashlib.sha256()
    files = sorted(
        p for p in config.IMAGE_DIR.rglob("*")
        if p.is_file() and "node_modules" not in p.relative_to(config.IMAGE_DIR).parts
    )
    for p in files:
        rel = p.relative_to(config.IMAGE_DIR).as_posix()
        h.update(rel.encode("utf-8") + b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def _state():
    if config.IMAGE_STATE.exists():
        try:
            return json.loads(config.IMAGE_STATE.read_text())
        except (ValueError, OSError):
            return {}
    return {}


def _save_state(data):
    config.RUNS.mkdir(parents=True, exist_ok=True)
    tmp = config.IMAGE_STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(config.IMAGE_STATE)


def exists(image=None):
    image = image or config.IMAGE_NAME
    p = subprocess.run(["docker", "image", "inspect", image],
                       capture_output=True, text=True, env=config.docker_env())
    return p.returncode == 0


def needs_build():
    if not exists():
        return True, "image not present"
    if _state().get(config.IMAGE_NAME) != fingerprint():
        return True, "image/ changed since last build"
    return False, "up to date"


def _running(rows):
    """`docker ps -a` rows whose status says the container is up (paused counts)."""
    return [r for r in rows if str(r.get("status", "")).startswith("Up")]


def refuse_build_while_running(list_containers=None, force=False):
    """Refuse an image build while any managed container runs (R10, KTD7).

    One helper for both build paths: `cmd_build` calls it before `build()`,
    `ensure()` before a fingerprint-triggered rebuild. A build beside a
    running sandbox competes with it for memory and disk on a host that has
    already been taken down by exactly that. `list_containers` is injected
    for tests; the default asks the local daemon. Returns the running rows so
    a forced caller can say what it built beside.
    """
    if list_containers is None:
        from .docker_backend import LocalDockerBackend
        list_containers = LocalDockerBackend().list_containers
    running = _running(list_containers() or [])
    if running and not force:
        names = ", ".join(r.get("name") or r.get("id", "?") for r in running)
        raise ImageError(
            f"refusing to build the image while {len(running)} managed "
            f"container{'s' if len(running) != 1 else ''} run{'s' if len(running) == 1 else ''}: {names}",
            "Build when idle (wait for the sandbox to finish or stop it), or pass "
            "--force-build to build beside it.",
        )
    return running


def build(no_cache=False, quiet=False, stream=True):
    """Build the base image. Returns True on success."""
    image = config.IMAGE_NAME
    args = ["docker", "build", "-t", image, "-f", str(config.DOCKERFILE)]
    if no_cache:
        args.append("--no-cache")
    args.append(str(config.IMAGE_DIR))

    if not quiet:
        print(f"[agent-sandbox] building {image} (first run takes a few minutes)...",
              file=sys.stderr, flush=True)

    if stream and not quiet:
        p = subprocess.run(args, env=config.docker_env())
        rc = p.returncode
        err = ""
    else:
        p = subprocess.run(args, capture_output=True, text=True,
                           env=config.docker_env())
        rc = p.returncode
        err = p.stderr

    if rc != 0:
        raise ImageError(
            f"image build failed{': ' + err.strip()[-800:] if err else ''}",
            "Run `agent-sandbox build` to see the full build output, and check "
            "network access to the apt/npm registries.",
        )

    st = _state()
    st[image] = fingerprint()
    _save_state(st)
    if not quiet:
        print(f"[agent-sandbox] built {image}", file=sys.stderr, flush=True)
    return True


def ensure(image=None, quiet=False, *, list_containers=None, force=False):
    """Auto-build transparently on first use (R-11), unless a sandbox runs.

    A stale fingerprint on a launch used to rebuild beside whatever was
    running; now it fails fast through `refuse_build_while_running` with the
    remedy, and `force` (the CLI's --force-build) is the way past (KTD7).
    A custom image is never built, only checked for.
    """
    image = image or config.IMAGE_NAME
    if image != config.IMAGE_NAME:
        if not exists(image):
            raise ImageError(
                f"image not found: {image}",
                "Build or pull it first, or drop the custom image setting to use "
                f"{config.IMAGE_NAME}.",
            )
        return image
    need, why = needs_build()
    if need:
        refuse_build_while_running(list_containers, force)
        if not quiet:
            print(f"[agent-sandbox] {why}", file=sys.stderr, flush=True)
        build(quiet=quiet)
    return image
