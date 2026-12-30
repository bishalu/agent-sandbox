# agent-sandbox

[![CI](https://github.com/bishalu/agent-sandbox/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/bishalu/agent-sandbox/actions/workflows/ci.yml)

A command line tool for developers who want a coding agent to work on a git repository without giving it their home
directory or their checkout. It runs the agent in a rootless Docker container, on its own git worktree and branch. The
container is removed when it exits. The branch, the files and the agent's conversation stay until you remove them.

It is built for Claude Code. The image also has Pi, another coding agent, and any command can be run in it.

**It protects** your home directory, SSH keys and checked-out files from the agent, and it limits the memory, CPU and
processes the agent can use.

**It does not protect** the repository's history, anything you give the agent (including your Claude login), or
commands you run yourself inside a sandbox's worktree. The network is open. A container is not a virtual machine.
[Limits](#limits) has the full list. Read it before you run an agent, or a repository, that you do not trust.

## Requirements

- Linux, or Windows with WSL2. macOS is not supported.
- Docker in [rootless mode](https://docs.docker.com/engine/security/rootless/). A daemon that runs as root is refused.
- cgroup v2 and systemd, which rootless Docker needs to enforce the limits.
- git 2.31 or later, with your name and email set.
- [uv](https://docs.astral.sh/uv/) to install, and Python 3.10 or later.
- A Claude Code login on this machine, or `ANTHROPIC_API_KEY`, if you want to run Claude Code.

## Install

The package is not on PyPI. Install it from the repository:

```bash
uv tool install git+https://github.com/bishalu/agent-sandbox
```

Or from a clone. Do not clone into `~/agent-sandbox`, because the tool keeps its own files there.

```bash
git clone https://github.com/bishalu/agent-sandbox ~/src/agent-sandbox
cd ~/src/agent-sandbox
uv tool install .
```

If you do not have rootless Docker yet, [add Docker's apt repository](https://docs.docker.com/engine/install/ubuntu/),
then run the commands below. They turn off the system-wide Docker daemon, so do not run them on a machine that needs it.

```bash
sudo apt-get install -y ca-certificates curl iptables uidmap dbus-user-session slirp4netns fuse-overlayfs
sudo apt-get install -y docker-ce docker-ce-cli docker-ce-rootless-extras containerd.io
sudo systemctl disable --now docker.service docker.socket
dockerd-rootless-setuptool.sh install
systemctl --user enable --now docker
sudo loginctl enable-linger "$USER"
```

Then build the image and check the machine. The build downloads a lot and takes several minutes.

```bash
agent-sandbox build
agent-sandbox doctor
```

`doctor` starts test containers and says what to do about each problem it finds.

On WSL2:

- Keep repositories on the Linux filesystem. Those under `/mnt` are much slower.
- The setup tool copies your `PATH` into `docker.service`, and Windows folders with spaces in their names can break that
  line. If the daemon does not start, set a plain `PATH` and run the setup tool again.
- If `doctor` says limits are not enforced, look for `native.cgroupdriver=cgroupfs` in `~/.config/docker/daemon.json` and
  remove it.

## First use

```bash
cd ~/src/my-project
agent-sandbox . -- claude
```

This makes a worktree in `~/agent-sandbox/worktrees/<id>/` on a new branch, `agent-sandbox/<id>`, and starts Claude Code
in it. Before the container starts, the tool prints every host path it mounts and names every credential it passes (with
`--json` they are in the result). Claude
Code's permission prompts are off inside the sandbox, so it does not stop to ask.

A command started from a terminal gets that terminal, and its output is not saved. If you redirect its input, output or
errors, start it with `&` or pass `--json`, it gets no input, and its output is saved in `~/agent-sandbox/runs/<id>/`.

Later runs use the same sandbox. `agent-sandbox . -- claude --resume` continues the conversation. A folder that is not a
git repository is copied instead of getting a worktree.

When the agent has committed its work and the run has ended, review the branch from your main checkout:

```bash
git diff HEAD...agent-sandbox/<id>
git merge agent-sandbox/<id>
agent-sandbox rm <id>
```

## Commands

| Command | What it does |
|---|---|
| `agent-sandbox .` | Open a shell in this repository's sandbox, or in a new one if it has none. If it has several, you are asked which |
| `agent-sandbox . -- <command>` | Run one command in it |
| `agent-sandbox . --new` | Make another sandbox for the same repository |
| `agent-sandbox enter <id>` | Open a sandbox by its id |
| `agent-sandbox list` | List all sandboxes |
| `agent-sandbox status` | Show what each sandbox's containers are doing |
| `agent-sandbox rm <id>` | Delete a sandbox: its worktree, branch, conversation and logs |
| `agent-sandbox clean` | Do the same for sandboxes older than 14 days. `--dry-run` only lists them |
| `agent-sandbox doctor` | Check the machine |
| `agent-sandbox build` | Build the image |
| `agent-sandbox config show` | Print the defaults with your settings file applied |

`rm` refuses if the sandbox is in use, has uncommitted changes, has another git repository inside it, or has commits
that no other branch holds. `rm --force` stops its containers and deletes it anyway. `clean` keeps such sandboxes, and
even `clean --force` keeps one that is in use. Files that git ignores do not count as work, so they are deleted without
a warning. Files marked `skip-worktree` or `assume-unchanged` do count. A copied folder has no history to compare with,
so it always needs `--force`. If a sandbox leaves commits that no branch holds, such as amended ones, `rm` prints their
ids. If `clean` cannot check a sandbox, it keeps it, says why, goes on with the others and exits with 1.

Useful flags for a run:

| Flag | Effect |
|---|---|
| `--cpus`, `--memory`, `--pids-limit`, `--timeout` | Change a limit for this run |
| `--network none` | No network. Claude Code cannot reach its API without one |
| `--with-github-auth` | Pass your `gh` token, with all its scopes. Without this flag no GitHub token is passed |
| `--rm` | Delete the sandbox after a successful run, **including its saved conversation**. Unsaved work stops the deletion, as with `rm` |
| `--direct` | Work on your live checkout instead of a worktree. See [Limits](#limits) |

`agent-sandbox run --help` lists the rest.

## Settings

Settings are in `~/agent-sandbox/config.json`. `agent-sandbox config set memory 8g` changes a simple value. Edit the file
for lists and maps:

```json
{
  "memory": "8g",
  "worktree_seed": [".env"],
  "skill_mounts": ["~/.claude/skills"],
  "container_env": {"TZ": "UTC"}
}
```

If the file has a syntax error, an unknown setting or a bad value, a run stops with an error. It does not fall back to the
defaults. The four limits must be above 0, because Docker would take 0 as no limit.

| Setting | Default | Meaning |
|---|---|---|
| `cpus` | 8, or all of them on a smaller machine | CPU limit. Docker refuses more than the machine has |
| `memory` | `16g` | Memory limit |
| `pids` | 2048 | Process limit |
| `timeout` | `12h` | A number alone is in hours. The container is asked to stop, then killed 30 seconds later. The worktree is kept |
| `network` | `full` | `full` or `none` |
| `image` | `agent-sandbox:base` | Your own image. Build it from the default one |
| `worktree_seed` | none | Files that git ignores, such as `.env`, to copy into each worktree. They are copied again at each start, except those the agent changed |
| `skill_mounts` | none | Claude Code skill folders to mount read-only |
| `mirror_plugins` | `true` | Give the sandbox your Claude Code plugins, read-only |
| `container_env` | none | Variables for every container. Not for secrets: the values are visible in the machine's process list |

The first six can also be set by a flag or by a variable such as `AGENT_SANDBOX_MEMORY`. A flag wins over a variable,
which wins over the file. An optional
check can also hold back a start until memory and disk are free; it is off by default and described in
[docs/design.md](docs/design.md).

## What is protected

Tests marked "real" run in a real rootless container, with a small test image. The others use a stand-in for Docker, or do
not need it. CI runs both.

| Protection | Tests |
|---|---|
| Your home directory, SSH keys and the Docker socket are not mounted | real: [test_container.py](tests/integration/test_container.py), [test_hardening.py](tests/test_hardening.py) |
| Your checked-out files are not mounted. The worktree and the repository's `.git` are | [test_hardening.py](tests/test_hardening.py) |
| Everything in the repository's `.git` that commits do not need, settings and hooks included, is read-only in the container, except files that your own git replaces during a run. See [Limits](#limits) | real: [test_container.py](tests/integration/test_container.py), [test_gitdir.py](tests/test_gitdir.py) |
| The container has six Linux capabilities, the ones `apt` needs, and cannot gain more | real: [test_container.py](tests/integration/test_container.py) |
| Memory, CPU and process limits are enforced, except with `--experimental-gvisor` | real: [test_container.py](tests/integration/test_container.py) |
| A Docker daemon that runs as root is refused | [test_hardening.py](tests/test_hardening.py) |
| The tool's own git commands do not run code an agent left in the worktree or in `.git` | real: [test_container.py](tests/integration/test_container.py), [test_hostgit.py](tests/test_hostgit.py) |
| They do not follow links an agent left in `.git`, or read another repository because of it, unless another agent changes something at that moment | real: [test_container.py](tests/integration/test_container.py), [test_hostgit.py](tests/test_hostgit.py) |
| Seeded files and plugin settings are not written through links an agent left | [test_worktree_seed.py](tests/test_worktree_seed.py), [test_plugins.py](tests/test_plugins.py) |
| An API key or GitHub token does not appear in the process list, the run record or the tool's output | real: [test_container.py](tests/integration/test_container.py), [test_credentials.py](tests/test_credentials.py) |
| `rm`, `clean` and `--rm` keep unsaved work and sandboxes in use | [test_removal.py](tests/test_removal.py) |
| Every mount is recorded, and printed unless you pass `--json` | [test_hardening.py](tests/test_hardening.py) |

## Limits

- **Git inside a sandbox's worktree.** Git that you or your editor run there can run code the agent left. Review from
  the main checkout, and do not open the worktree in an editor that runs git.
- **Builds, tests and scripts in a sandbox's worktree.** Do not run them there on your own machine. They can run code the
  agent wrote, with your rights. Run them in the sandbox: `agent-sandbox enter <id> -- <command>`.
- **Git in your main checkout, until the tool has checked it.** The worktree shares the repository's `.git`, and an agent
  can add something there that makes your own git run commands, such as a rebase you did not start. When a run ends, and
  before each of its own git commands, the tool names anything new there and stops until you have looked. It cannot protect
  git that you run before that, such as while the agent is still working or after the tool itself was killed. A merge or
  rebase you have started during a run and not finished is named too: finish it first. Finished work is not. Links that an
  agent left anywhere in `.git`, and other repositories it made git read from, are named in the same way.
- **Several agents in one repository.** The tool checks `.git` just before each git command. An agent still running in
  another sandbox of the same repository could change something right after that check, and so make the tool's git read or
  change files elsewhere. If you do not trust the agents, make and remove sandboxes while none of them runs.
- **A sandbox with a damaged git folder.** If an agent leaves a link, a pipe or something unreadable in the sandbox's own
  folder in `.git/worktrees/`, the tool names that sandbox and makes no new one for the repository until you run
  `agent-sandbox rm <id> --force`. Copy what you need from its worktree first.
- **Links of your own in `.git`.** The tool refuses such a repository. Put the real file or folder there.
- **Settings you change while an agent runs.** `git config`, `git remote add` and `git push -u` replace `.git/config`, and
  the new file may not be protected. Change settings when no sandbox of the repository is running. `git add`, `git commit`
  and `git switch` do the same to `.git/index` and `.git/HEAD`, which say what is staged and which branch you are on. Look
  at `git status` before you commit, if you used git during a run.
- **History.** Branches, tags and commits in the shared `.git` are writable, because committing needs that. An agent can
  delete or rewrite them. One that sets out to can also make `rm` believe that unmerged work is on another branch.
- **git-lfs, git-crypt and other filters** do not run for a sandbox's files. A git-lfs file is a small pointer until you
  fetch it inside the sandbox, and a git-crypt file stays encrypted.
- **Submodules and linked worktrees.** Git does not work inside a sandbox made from one. The tool warns you at the start.
- **`--direct`.** The agent changes your live checkout, and nothing in its `.git` is read-only. The container and its
  limits still apply.
- **Credentials and data.** The agent can read your Claude login, the files in the worktree, the repository's whole
  history and git settings, seeded files, and your plugins and skills. It can use them or send them away.
- **Network.** It is open unless you pass `--network none`. There is no list of allowed hosts.
- **Pushing.** The sandbox's Claude Code settings deny `git push` and several `gh` commands. That only prevents mistakes:
  the agent can edit those settings. It can push if it finds credentials, for example in a remote's URL or a seeded file.
- **Package caches.** All sandboxes share one set of npm, pnpm, pip and uv caches, so one agent could leave a bad package
  for another. They are separate from your own caches.
- **Disk.** Nothing limits how much disk space a container uses.
- **Timeout.** The `agent-sandbox` process that started the container enforces it. If that process is killed, the container
  can keep running with no time limit. `agent-sandbox status` then shows it as `orphaned`, with its name for `docker stop`.
- **The kernel.** A container shares it with your machine. A process that escaped the container would have your user's
  rights, not root's.
- **The code itself.** Merged code was written by the agent. Read it before you run it.

If you do not trust the agent, run the tool on a separate clone, so that your own `.git` is never mounted, and fetch the
branch from that clone to review it. For a clone on the same machine use `git clone --no-hardlinks`. Without that option
the two repositories share the files that hold their history.

[docs/design.md](docs/design.md) has the threat model, how each protection works and why it was built that way.

## The image

The base image and the main tools (Node, pnpm, uv, GitHub CLI, AWS CLI, Terraform, Playwright, Claude Code and Pi) are
pinned in the [Dockerfile](agent_sandbox/image/Dockerfile) and its lockfiles. Packages from Ubuntu's archive are not
pinned, so two builds can differ in those. CI builds the image for amd64 when its files change, and weekly. No CI job
builds it for arm64.

## Development

```bash
uv run --locked pytest
```

This runs the tests on your machine. The container tests skip if there is no rootless Docker, and fail in
[CI](.github/workflows/ci.yml) if there is none.

The code is written with AI coding agents under the author's direction. The tests check it, and CI runs them on every
pull request.

MIT license. See [LICENSE](LICENSE).
