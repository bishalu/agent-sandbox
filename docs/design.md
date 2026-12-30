# Design

How agent-sandbox works, what it protects and what it does not, and why it is built this way. The README covers
everyday use.

## How it works

A sandbox is three things that outlive any container:

- a git worktree in `~/agent-sandbox/worktrees/<id>/`, on its own branch `agent-sandbox/<id>`
- an agent home in `~/agent-sandbox/runs/<id>/agent-home/`, mounted at `/root/.claude` and `/root/.pi/agent`, so a
  conversation can be resumed in a later container
- a record in `~/agent-sandbox/runs/<id>/run.json`: settings, mounts, names of credentials, and one entry for every
  container started

The container itself is removed when it exits. A folder that is not a git repository is copied instead of getting a
worktree. `--direct` uses the live checkout and has no worktree at all.

`run` makes a sandbox or picks the one the repository already has. `enter` names one. From there both go through one
function, `_launch` in `cli.py`, in this order:

1. Check the folder or repository, read the settings, check that Docker answers and is rootless, and build the image if it is missing or its files
   changed. A custom image is only looked for. A failure here leaves no worktree or branch behind. `enter` reopens its
   sandbox before the image step, so that nothing removes it during a build.
2. Make or reopen the workspace, and save its record so that `list` and `rm` can see it whatever happens next.
3. Make the agent home if there is none.
4. Mirror the host's Claude Code plugins, and find the credentials to pass.
5. Work out the mounts. This also puts back any git pointer file an agent changed, and notes what the shared `.git`
   holds.
6. Copy in the gitignored files named by `worktree_seed`.
7. Record and print every mount, credential and configured variable, by name and never by value.
8. If admission is on, wait for memory or refuse. Then start the container.
9. When it has ended, compare the shared `.git` with the note. See [below](#the-shared-git-directory).

A command gets the terminal if standard input, output and error are all terminals, it was not started with `&`, and
`--json` is not given. A shell always
gets the input. In both cases the output goes straight to the user and is not logged, and in a terminal Ctrl-C goes to the
program inside. Any other command gets no input, its output is logged in `runs/<id>/` and Ctrl-C kills the container. The
timeout is the same for all of them. Nothing limits the size of the logs.

`test_run_and_enter_are_the_same_launch` compares the Docker command, the printed lines and the record of the two.

The package can also be used as a library. The docstring of `agent_sandbox/__init__.py` has an example.

| Module | What it holds |
|---|---|
| `cli.py` | arguments, printing, the launch |
| `worktree.py`, `cleanup.py` | making, seeding, checking and removing workspaces |
| `mounts.py`, `gitdir.py` | everything the container sees; the git mounts |
| `hostgit.py`, `safefs.py` | running git, and writing files, where an agent could have left something |
| `credentials.py`, `agent_home.py`, `plugins.py` | what the agent logs in with and remembers |
| `docker_backend.py` | the `docker run` command, timeout and logs |
| `admission.py`, `memlog.py`, `locks.py` | the optional memory and disk gate |
| `metadata.py`, `state.py` | the record, and what is true when the record is out of date |
| `image.py`, `doctor.py` | the image, and the checks of the machine |

## Threat model

The agent is assumed to do anything a program can do inside its container, by mistake or because something it read told
it to. The host user, their configuration and the image are trusted.

### What is protected

| What | How | Test |
|---|---|---|
| Your home, SSH keys, the Docker socket | never mounted | `test_no_host_home_ssh_key_or_docker_socket_is_visible` |
| Root on the host | a rootful daemon is refused, so container root is your own user | `test_a_rootful_daemon_is_refused_before_any_container_starts` |
| Privileges in the container | all capabilities dropped, six added back; `no-new-privileges` | `test_no_new_privileges_and_only_six_capabilities` |
| Host memory, processes and CPU | cgroup limits on every container | `test_a_process_over_the_memory_limit_is_killed` and the two after it |
| Your checkout's files | the parent checkout is not mounted, only `.git` and the worktree | `test_default_command_is_exactly_this` |
| Git settings and hooks of the repository | everything in the shared `.git` that git in a worktree does not write is mounted read-only | `test_git_commits_inside_while_the_overlays_refuse_writes`, `test_everything_git_in_a_worktree_does_not_write_is_read_only` |
| Your main checkout, from a merge, rebase or settings an agent left in the shared `.git` | anything new there is named after the run, and stops the tool until you have looked | `test_what_a_run_leaves_in_the_shared_directory_is_named` |
| The tool's own git commands on the host | directories named explicitly; hooks, file monitor, submodules and every filter off; only programs from absolute `PATH` entries | `test_a_script_the_users_settings_name_runs_for_no_sandbox`, `test_a_redirected_pointer_runs_nothing`, `test_a_relative_path_entry_finds_no_program` |
| Host files, when the tool makes or deletes a branch | a link in the shared `.git` stops it, except in the case below | `test_a_link_in_the_shared_directory_stops_git_from_writing` |
| Host files, when the tool writes into a sandbox | folders opened by handle, links refused | `test_a_link_left_by_the_agent_is_not_followed`, `test_a_folder_swapped_for_a_link_during_the_copy_is_not_followed` |
| API key and GitHub token | passed by name, so the value is not on the command line, in the record or in the output | `test_secrets_reach_the_container_but_no_process_listing` |
| Unmerged work | `rm`, `clean` and `--rm` check the worktree, its checked-out commit and its branch, and keep what they cannot check | `tests/test_removal.py` |

The tests in `tests/integration/` need a real rootless Docker and run in CI, with a small image of their own rather than
the shipped one. The others use a stand-in for Docker, or do not need it.

### What is not protected

- **Git you run yourself.** Git run by hand inside a sandbox worktree can run code the agent left there. In the main
  checkout, git can run code from something the agent added to the shared `.git`, if you run it before the tool has
  looked: while the agent works, or after the tool was killed. Review the work from a separate clone if you do not trust
  the agent.
- **Settings you change while an agent runs.** `git config`, `git remote add` or `git push -u` in the main checkout
  replaces `.git/config`. The read-only mount covers the old file and may not cover the new one, so an agent could then
  change it. Change settings when no sandbox of the repository is running, or read `.git/config` afterwards.
- **Builds, tests and scripts you run yourself.** Run on the host inside a sandbox worktree, they can run code the agent
  wrote, with your rights. Run them in the sandbox.
- **Links in the shared `.git`, while an agent runs.** Git follows links when it writes branches. The tool looks for them
  before it makes or deletes a sandbox branch, and stops if it finds one. An agent still running in another sandbox of
  the same repository could add one just after that look. Git you run yourself does not look at all.
- **History.** Refs and objects of the repository are writable, because committing needs them. An agent can delete or
  rewrite branches. Run against a separate clone to protect them. A clone made from a path on the same machine shares its
  object files with the original through hard links, so make it with `git clone --no-hardlinks`.
- **What the agent is given.** It can read and send away the workspace, the repository's history and git settings
  (including a password in a remote's URL), seeded secrets, your plugins and skills, your Claude login and, with
  `--with-github-auth`, your `gh` token with all its scopes. The network is open unless you pass `--network none`.
- **Other sandboxes, in part.** All sandboxes share one set of package caches, so one could leave a bad package for
  another. The caches are separate from your own.
- **Values Docker keeps.** Docker stores variables in the container's configuration while it exists. Variables from
  `container_env` are also on the Docker command line, so do not put secrets there.
- **Logs.** The output of a command run without a terminal is kept in `runs/<id>/`, including any secret it prints. Only
  your user can open that folder.
- **The timeout, once the launcher is gone.** A timer in the `agent-sandbox` process enforces it. If that process is
  killed, the container can keep running with no time limit. Its memory, CPU and process limits still hold. `status` shows
  it as `orphaned`.
- **Disk space.** Nothing limits what a container writes. Admission, below, only looks at free space before a start.
- **The kernel.** A container is not a virtual machine.
- **`--direct`.** The agent works on your live checkout, with its `.git` writable. Only a lock against a second `--direct`
  run guards it.

The deny list in the seeded Claude settings (`git push`, `gh pr` and others) prevents mistakes. It is not a boundary: it
binds only Claude Code, and the agent can edit its own settings.

### The shared git directory

A sandbox shares the repository's `.git`, because its commits must arrive there. A few files make git run commands or
read other settings merely by being present, and git has no complete list of them. So the tool does not look for bad
names. It knows the few names that git writes when it works in a worktree (`SHARED` in `hostgit.py`): objects, refs, logs,
packed refs and the like. Everything else is treated as yours:

- What is there before a run is mounted read-only, so `.git/info` is too. A link at the top of `.git` refuses the start,
  because the mount would protect what it points to and not the link.
- What is not there cannot be mounted over without creating it, and git reacts to some names even when they are empty.
  So the tool notes the names before a run. When the run ends, and before each git command it makes itself, it stops and
  names whatever is new, and any link. The note is a file in `runs/<id>/`, so the check still happens if the run was
  killed. It is deleted when a run ends with nothing found and nothing else uses the sandbox.

The state of an agent's own rebase, merge or bisect is in `.git/worktrees/<id>/`, so ordinary work raises no alarm
(`test_an_ordinary_session_raises_no_alarm`). Your own can: a rebase you start in the main checkout during a run is named
too, since the tool cannot tell who made it. Finish it, or delete the note if you mean to keep what is new.

The check does not catch:

- git that you run before it, as said above
- what is inside the names git writes: rewritten branches, recorded conflict resolutions in `rr-cache`, git-lfs objects,
  and links below them. The tool checks the ones it writes through itself
- something you deleted during the run and the agent put back under the same name
- what an agent left before this check existed. The first note takes it for yours

## Why it is built this way

**Root inside the container.** Under rootless Docker, container root is your host user, so files written to the worktree
belong to you.

**Six capabilities added back.** `apt` changes user and file ownership while it installs, which needs them.
`--strict-caps` drops them all.

**Worktrees outside the repository.** A worktree inside it would show up in its status and be swept by its cleaning
scripts.

**`.git` at its own host path.** A worktree's `.git` is a file holding an absolute path, so the shared directory has to be
at the same place inside. The worktree is mounted a second time at its host path, so that `git worktree prune` inside
does not take it for a deleted one. Where a path to protect does not exist yet, an empty file or folder is mounted
there, so it cannot be created either.

**Read-only `.git/config` breaks some commands.** `git config` and `git remote add` fail inside, as do submodule
operations. The commit identity is passed as variables instead, and a repository without one is refused before the start.
So is the setting that keeps `git gc` from writing `.git/info/refs`, a file only needed to serve a repository as plain
files over HTTP.

**No filter runs on the host, git-lfs and git-crypt included.** A filter named in your settings can be a script in the
worktree. An installed one is no safer: git-lfs follows links and reads settings that an agent can leave for it. So files
that need a filter are left as git stores them, a git-lfs file as its pointer. The tool says so when it makes a sandbox.
Once such files are fetched inside, they can look changed, and removal then needs `--force`. Turning filters off needs
git 2.31, and an older one is refused.

**No sparse checkout.** Git copies the list of paths to the new worktree through whatever link an agent left in its
place, so a sandbox always gets all tracked files.

**A lock for each sandbox.** Every launch of it holds the lock shared from before its first preparation until its end.
Removal needs it alone, so `clean` cannot delete a sandbox that is being prepared. The kernel drops the lock when its
holder dies.

**Removal deletes the folder first.** Git then has none of the agent's files to read, and drops its record of the
worktree even when that is damaged or locked. It never prunes, since another worktree may be on a disk that is not
plugged in. Commits that were checked out and that no branch holds are named, but do not stop removal: amending and
rebasing leave the same traces.

**Declared mounts use `--mount`.** `-v` creates a missing source as an empty folder, which would hide a wrong path. Only
the package caches, the workspace and the credentials use `-v`.

**The record is not trusted.** The process that writes `run.json` can be killed. `status` therefore asks Docker for the
container and the system for the launcher, and `status --reconcile` corrects the record unless it changed in the meantime.

**Seeded files are refreshed, but the run's changes win.** A key rotated on the host reaches the sandbox at its next
start. The digest of each copy is kept outside the worktree, so a file the run changed is recognised, kept and named.

**Plugins at their host paths.** Claude Code's registries hold absolute paths, so the folders are mounted read-only at
those paths. The registries are copied, so the sandbox cannot change the host's.

**A mistake in the settings stops the tool.** An ignored typo could drop `"network": "none"`. A file that cannot be read,
an unknown name or a value of the wrong kind is therefore an error, and `config set` does not write over a file it could
not read.

**Timeout stops before it kills.** The container gets SIGTERM and 30 seconds to finish writing, then SIGKILL.

**Admission is optional.** Without it, starts take no global lock and never wait. With it, a start needs a recent sample in
the memory log (`agent-sandbox memlog install` starts that log), room in the memory budget and free disk. A stale log
refuses, because old numbers would look like free memory. Low disk refuses at once, because waiting does not free it. One
lock covers the reading and the start, so two launches cannot both take the last of the memory. A run tagged
`--tag milestone=<n>` also holds a lock, so that a repository has one such run at a time. `--tag lane=<name>` gives it a
separate lock for each lane.

**The CPU default depends on the machine.** Docker refuses a `--cpus` value above the number of CPUs, so the default is 8
or that number, whichever is smaller. A value the user sets is passed on unchanged.

**Pinned tools, unpinned apt.** The base image and the tools copied from vendors' images are pinned by digest, for amd64
and arm64 together. The GitHub CLI and pnpm are pinned by version and checksum, Claude Code and Pi by lockfile, and
Playwright by version, which also decides the Chromium build. Packages from Ubuntu's archive are not pinned: the archive
drops old versions, and a private snapshot of it would be one more thing to keep up. CI builds amd64 only.

**An old agent home is kept.** When the image files change, containers get the new image but each home keeps its old
settings. The tool says so and changes nothing, because the home also holds the conversation.

**No image build beside a running sandbox.** A build competes with it for memory and disk. `--force-build` overrides.

## Known limits

- `--network restricted` is recognised and refused. It never falls back to an open network.
- `fast` and `safe` are the same today.
- gVisor cannot enforce resource limits under rootless Docker, so `--experimental-gvisor` gives them up and says so.
- Git does not work inside a sandbox made from a submodule or a linked worktree. The start prints a warning.
- The Claude login is mounted read-only, so a token refreshed inside is not saved. `doctor` warns when under an hour is
  left on it. Running `claude` on the host refreshes it.
- A sandbox that an old version made from inside another sandbox's workspace is never inspected with git. `rm --force`
  deletes its folder and record, and leaves its branch in the repository.
- A file marked `skip-worktree` or `assume-unchanged` counts as unsaved work even if it was not edited.
- A copied workspace has no history to compare with, so removing one always needs `rm --force`.
- Two containers may run in one sandbox at once, and they share its files. Their writes to `run.json` can overwrite each
  other. Removal therefore asks Docker as well as the record.
- `--rm` deletes the agent home with the workspace, and gitignored files are not counted as unsaved work.
