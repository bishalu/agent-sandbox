"""What Docker really enforces, seen from inside a sandbox."""

import hashlib
import os
import re
import subprocess
import time

from agent_sandbox import config

# CHOWN, DAC_OVERRIDE, FOWNER, FSETID, SETGID, SETUID: bits 0, 1, 3, 4, 6, 7.
SIX_CAPABILITIES = "00000000000000db"


def test_no_new_privileges_and_only_six_capabilities(host):
    result, out = host.run(
        "grep -E '^(NoNewPrivs|Cap(Prm|Eff|Bnd))' /proc/self/status;"
        " echo euid=$(setpriv --reuid=1000 --regid=1000 --clear-groups /usr/local/bin/setuid-id -u)")
    assert result["exit_code"] == 0, out
    status = dict(line.split(":\t") for line in out.splitlines() if ":\t" in line)
    assert status == {"NoNewPrivs": "1", "CapPrm": SIX_CAPABILITIES,
                      "CapEff": SIX_CAPABILITIES, "CapBnd": SIX_CAPABILITIES}
    # A setuid-root program run by an ordinary user stays an ordinary user.
    assert "euid=1000" in out


def test_no_host_home_ssh_key_or_docker_socket_is_visible(host):
    _, out = host.run(
        r"find / \( -path /proc -o -path /sys \) -prune -o "
        r"\( -name 'host-only-*' -o -name docker.sock -o -name visible-file \) -print 2>/dev/null")
    found = out.split()
    assert "/workspace/visible-file" in found, out  # the search itself works
    assert [p for p in found if not p.endswith("/visible-file")] == []


def test_git_commits_inside_while_the_overlays_refuse_writes(host):
    git = host.repo / ".git"
    (git / "sequencer").mkdir()                     # as if the user had stopped a cherry-pick
    config = (git / "config").read_bytes()
    hooks = sorted(p.name for p in (git / "hooks").iterdir())
    result, out = host.run(f"""
        cd /workspace && echo change > change && git add change && git commit -qm inside || exit 1
        admin=$(git rev-parse --absolute-git-dir)
        for f in config config.worktree HEAD index; do
            (echo x >> "{git}/$f") 2>/dev/null && echo "WRITABLE $f"
        done
        for d in hooks info modules sequencer worktrees; do
            touch "{git}/$d/planted" 2>/dev/null && echo "WRITABLE $d"
        done
        mv "{git}/info" "{git}/lfs" 2>/dev/null && echo "MOVED info"
        (echo x >> "$admin/config.worktree") 2>/dev/null && echo "WRITABLE worktree config"
        echo checked""")
    assert result["exit_code"] == 0, out
    assert "WRITABLE" not in out and "MOVED" not in out and "checked" in out
    assert (git / "config").read_bytes() == config
    assert sorted(p.name for p in (git / "hooks").iterdir()) == hooks
    assert host.git("log", "-1", "--format=%s", result["branch"]) == "inside\n"


def test_the_worktree_pointers_cannot_be_written_deleted_or_replaced(host):
    result, out = host.run("""
        cd /workspace
        admin=$(git rev-parse --absolute-git-dir)
        outside=$(cat "$admin/gitdir")                  # the worktree at its host path
        test "$outside" != /workspace/.git && test -f "$outside" || exit 1
        for f in /workspace/.git "$outside" "$admin/commondir" "$admin/gitdir"; do
            before=$(cat "$f")
            (echo x > "$f") 2>/dev/null && echo "WROTE $f"
            rm -f "$f" 2>/dev/null && echo "DELETED $f"
            mv "$f" "$f.moved" 2>/dev/null && echo "MOVED $f"
            echo x > "$(dirname "$f")/other" || exit 1  # the folder itself is writable
            mv -f "$(dirname "$f")/other" "$f" 2>/dev/null && echo "REPLACED $f"
            test "$(cat "$f")" = "$before" || echo "CHANGED $f"
            echo checked
        done""")
    assert result["exit_code"] == 0, out
    assert out.split() == ["checked"] * 4


def test_everyday_git_works_with_the_pointers_read_only(host):
    result, out = host.run("""
        set -ex
        cd /workspace
        commit() { echo "$1" > "$1"; git add "$1"; git commit -qm "$1"; }
        start=$(git rev-parse --abbrev-ref HEAD)
        commit one
        git switch -qc topic;       commit two
        git switch -q "$start";     commit three
        git merge -q --no-ff -m merged topic
        git switch -qc picked HEAD~1
        git cherry-pick topic
        git switch -qc rebased topic; commit four
        git rebase -q "$start"
        echo stashed >> one; git stash -q; git stash pop -q; git checkout -q one
        git switch -q "$start"
        git branch -D picked
        git gc -q --prune=now 2> gc.log
        test ! -s gc.log
        rm gc.log
        git worktree prune
        git fsck --strict --lost-found
        git status --porcelain""")
    assert result["exit_code"] == 0, out
    subjects = host.git("log", "--format=%s", result["branch"]).split()
    assert sorted(subjects) == ["init", "merged", "one", "three", "two"]
    assert host.git("log", "-1", "--format=%s", "rebased") == "four\n"
    # None of it is taken for tampering, nor is what Docker made to mount over.
    p = host.tool("clean", "--older-than", "0", "--dry-run")
    assert p.returncode == 0 and "unexpected" not in p.stderr, p.stderr


def test_what_the_agent_adds_to_the_shared_git_directory_is_named(host):
    git = host.repo / ".git"
    p = host.tool("run", str(host.repo), "--new", "--image", host.image, "--cpus", "1",
                  "--memory", "512m", "--timeout", "2m", "--",
                  "mkdir", str(git / "rebase-merge"))
    assert p.returncode == 1 and repr(str(git / "rebase-merge")) in p.stderr, p.stderr
    (git / "rebase-merge").rmdir()
    p = host.tool("clean", "--older-than", "0")
    assert p.returncode == 0 and "removed" in p.stdout, p.stderr


def test_what_would_lead_git_elsewhere_is_named_and_read_only_folders_are_removed(host):
    git = host.repo / ".git"
    flags = ("--image", host.image, "--cpus", "1", "--memory", "512m", "--timeout", "2m")
    p = host.tool("run", str(host.repo), "--new", *flags, "--", "bash", "-c", f"""
        ln -s /nowhere "{git}/refs/heads/elsewhere"
        mkdir -p /workspace/cache/deep && touch /workspace/cache/deep/f
        chmod 0 /workspace/cache/deep && chmod 555 /workspace/cache""")
    link = git / "refs" / "heads" / "elsewhere"
    assert p.returncode == 1 and repr(str(link)) in p.stderr, p.stderr
    p = host.tool("run", str(host.repo), "--new", *flags, "--", "true")
    assert p.returncode == 1 and repr(str(link)) in p.stderr, p.stderr
    link.unlink()
    (sandbox,) = (host.home / "agent-sandbox" / "worktrees").iterdir()
    p = host.tool("rm", sandbox.name, "--force")
    assert p.returncode == 0 and not sandbox.exists(), p.stderr


def test_what_an_agent_leaves_in_its_own_git_folder_is_named_and_removable(host):
    git = host.repo / ".git"
    flags = ("--image", host.image, "--cpus", "1", "--memory", "512m", "--timeout", "2m")
    result, out = host.run("""
        cd /workspace
        admin=$(git rev-parse --absolute-git-dir)
        mkfifo "$admin/pipe" && ln -sf pipe "$admin/HEAD" && echo planted""")
    assert "planted" in out
    sandbox = result["sandbox_id"]
    for command in (("run", str(host.repo), "--new", *flags, "--", "true"), ("rm", sandbox)):
        p = host.tool(*command)
        assert p.returncode == 1 and str(git / "worktrees" / sandbox / "HEAD") in p.stderr, p.stderr
        assert f"agent-sandbox rm {sandbox} --force" in p.stderr
    p = host.tool("rm", sandbox, "--force")
    assert p.returncode == 0, p.stderr
    assert not (git / "worktrees" / sandbox).exists()
    p = host.tool("run", str(host.repo), "--new", *flags, "--", "true")
    assert p.returncode == 0, p.stderr


def test_a_forced_rm_stops_the_container(host):
    p = host.start("run", str(host.repo), "--new", "--image", host.image, "--cpus", "1",
                   "--memory", "512m", "--timeout", "2m", "--",
                   "bash", "-c", "touch /workspace/started; sleep 100")
    started = []
    while not started and p.poll() is None:             # --timeout ends a run that hangs
        time.sleep(0.1)
        started = list(host.home.glob("agent-sandbox/worktrees/*/started"))
    assert started, p.communicate()
    sandbox = started[0].parent
    removed = host.tool("rm", sandbox.name, "--force")
    out, err = p.communicate()
    assert removed.returncode == 0 and "stopping agent-sandbox-" in removed.stderr, removed.stderr
    assert "could not be stopped" not in removed.stderr
    assert not sandbox.exists() and p.returncode != 0, out + err
    left = subprocess.run(["docker", "ps", "-a", "-q", "--filter",
                           f"label=agent-sandbox.id={sandbox.name}"],
                          env=config.docker_env(), check=True, capture_output=True, text=True)
    assert left.stdout == ""
    # Nothing was left in the repository, so the list of what was there is gone.
    assert not list(host.home.glob("agent-sandbox/runs/*/git-entries.json"))


def test_nothing_the_agent_plants_runs_when_the_host_cleans_up(host):
    marker = host.home / "PLANTED_CODE_RAN"
    result, out = host.run(f"""
        cd /workspace
        admin=$(git rev-parse --absolute-git-dir)
        common=$(git rev-parse --path-format=absolute --git-common-dir)
        outside=$(dirname "$(cat "$admin/gitdir")")
        git init -q evil
        git -C evil config core.fsmonitor "touch '{marker}'; false"
        printf '#!/bin/sh\ntouch "{marker}"\n' > hook && chmod +x hook
        for h in reference-transaction post-index-change; do cp hook evil/.git/hooks/$h; done
        (echo "gitdir: $outside/evil/.git" > .git) 2>/dev/null
        (echo "$outside/evil/.git" > "$admin/commondir") 2>/dev/null
        git init -q sub && cd sub && echo '* filter=x' > .gitattributes && echo 1 > f
        git add . && git -c user.name=a -c user.email=a@example.com commit -qm nested && cd ..
        git add sub && git commit -qm gitlink || exit 1
        git -C sub config filter.x.clean "touch '{marker}'; cat" && echo 2 > sub/f
        echo "$outside/evil/.git" > "$common/commondir"
        echo planted""")
    assert "planted" in out
    planted = host.repo / ".git" / "commondir"
    sweep = ("clean", "--older-than", "0", "--dry-run")
    for command in (("rm", result["sandbox_id"]), sweep):
        p = host.tool(*command)
        assert p.returncode == 1 and str(planted) in p.stderr, p.stderr
    planted.unlink()
    p = host.tool("rm", result["sandbox_id"])
    assert p.returncode == 1 and "nested repository ('sub')" in p.stderr, p.stderr
    assert "nested repository" in host.tool(*sweep).stdout
    assert not marker.exists()


def test_a_process_over_the_memory_limit_is_killed(host):
    # With no newline to stop at, tail holds all 256 MB in memory.
    script = "head -c 256M /dev/zero | tail -n 1 > /dev/null"
    allowed, out = host.run(script, "--memory", "1g")
    assert allowed["exit_code"] == 0, out
    killed, out = host.run(script, "--memory", "64m")
    assert killed["exit_code"] == 137, out          # 128 + SIGKILL


def test_a_process_over_the_process_limit_is_refused(host):
    script = """perl -e '
        for my $n (1..64) {
            my $pid = fork;
            if (!defined $pid) { print "refused at $n: $!\\n"; exit }
            if (!$pid) { sleep 60; exit }
        }
        print "started 64\\n"'"""
    _, out = host.run(script, "--pids-limit", "256")
    assert "started 64" in out
    _, out = host.run(script, "--pids-limit", "32")
    refused = re.search(r"refused at (\d+): Resource temporarily unavailable", out)
    assert refused and int(refused.group(1)) <= 32, out


def test_the_cpu_limit_reaches_the_kernel(host):
    _, out = host.run("cat /sys/fs/cgroup/cpu.max", "--cpus", "1")
    assert out.split() == ["100000", "100000"]


def test_secrets_reach_the_container_but_no_process_listing(host):
    key, token = "fake-api-key-value", "fake-github-token-value"
    (host.home / ".claude" / ".credentials.json").unlink()      # so the key is used
    gh = host.home / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(f"#!/bin/sh\necho {token}\n")
    gh.chmod(0o755)
    # The command is itself in the listing, so it knows the values by digest only.
    expected = hashlib.sha256(f"{key} {token} {token}".encode()).hexdigest()
    p = host.start(
        "run", str(host.repo), "--new", "--json", "--image", host.image, "--with-github-auth",
        "--cpus", "1", "--memory", "512m", "--timeout", "2m", "--", "bash", "-c", f"""
            got=$(printf '%s' "$ANTHROPIC_API_KEY $GH_TOKEN $GITHUB_TOKEN" | sha256sum)
            test "${{got%% *}}" = {expected} || exit 9
            touch /workspace/received
            until test -e /workspace/listed; do sleep 0.1; done""",
        PATH=f"{gh.parent}{os.pathsep}{os.environ['PATH']}", ANTHROPIC_API_KEY=key)
    received = []
    while not received and p.poll() is None:            # --timeout ends a run that hangs
        time.sleep(0.1)
        received = list(host.home.glob("agent-sandbox/worktrees/*/received"))
    listing = subprocess.run(["ps", "-eww", "-o", "args="], check=True,
                             capture_output=True, text=True).stdout
    if received:
        received[0].with_name("listed").touch()
    out, err = p.communicate()
    assert received and p.returncode == 0, out + err
    docker = [line for line in listing.splitlines()
              if line.startswith("docker run ") and "-e ANTHROPIC_API_KEY " in line]
    assert docker, listing                              # the listing does show the command
    (record,) = host.home.glob("agent-sandbox/runs/*/run.json")
    for text in (listing, record.read_text(), out, err):
        assert key not in text and token not in text
