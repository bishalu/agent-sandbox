"""What Docker really enforces, seen from inside a sandbox."""

import re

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
    config = (git / "config").read_bytes()
    hooks = sorted(p.name for p in (git / "hooks").iterdir())
    result, out = host.run(f"""
        cd /workspace && echo change > change && git add change && git commit -qm inside || exit 1
        admin=$(git rev-parse --absolute-git-dir)
        for f in config config.worktree HEAD index; do
            (echo x >> "{git}/$f") 2>/dev/null && echo "WRITABLE $f"
        done
        for d in hooks modules worktrees; do
            touch "{git}/$d/planted" 2>/dev/null && echo "WRITABLE $d"
        done
        (echo x >> "$admin/config.worktree") 2>/dev/null && echo "WRITABLE worktree config"
        echo checked""")
    assert result["exit_code"] == 0, out
    assert "WRITABLE" not in out and "checked" in out
    assert (git / "config").read_bytes() == config
    assert sorted(p.name for p in (git / "hooks").iterdir()) == hooks
    assert host.git("log", "-1", "--format=%s", result["branch"]) == "inside\n"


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
