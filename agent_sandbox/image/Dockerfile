# agent-sandbox base image.
#
# One reusable image for general software development. Layers are ordered
# least-changing first so rebuilds reuse cache. Deliberately does NOT try to
# preinstall every ecosystem — agents install project dependencies inside
# their own disposable container.
#
# No credentials are ever baked in. Auth arrives at run time as a narrow
# read-only mount or an environment variable (see credentials.py).
#
# What is pinned: the base image and the tools copied from other images, by
# digest; the GitHub CLI and pnpm, by version and checksum; Claude Code and Pi,
# by lockfile; Playwright, by version. What is not: packages from Ubuntu's apt
# archive, which moves, so two builds of this file can differ in those.
#
# A note on users: the default run executes as UID 0 *inside the container*.
# Under rootless Docker that maps to the host user, so it is not host root,
# and it keeps files written into the bind-mounted workspace owned correctly.
# An unprivileged `agent` user is created for callers who want it.

FROM node:22.24.0-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS node

FROM ubuntu:noble-20261214@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# System packages, at whatever version Ubuntu's archive holds on the day of the
# build. One layer, cleaned in the same step so nothing lingers.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl wget gnupg git bash jq \
        build-essential pkg-config \
        python3 python3-pip python3-venv python3-dev \
        ripgrep fd-find \
        unzip zip tar gzip bzip2 xz-utils \
        less nano vim-tiny procps psmisc file openssh-client \
        sudo tini just sqlite3 ffmpeg \
    && ln -sf /usr/bin/fdfind /usr/local/bin/fd \
    && rm -rf /var/lib/apt/lists/*

# Node.js 22, copied from the official image pinned by digest. The commands are
# links, which COPY would turn into plain files, so they are made here. pnpm
# comes through corepack, which checks the package against this hash. The package
# downloads the program for this architecture on first use and checks its
# signature itself; the version check makes that happen here.
COPY --from=node /usr/local/bin/node /usr/local/bin/
COPY --from=node /usr/local/include/node /usr/local/include/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s node /usr/local/bin/nodejs \
    && ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && ln -s ../lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack \
    && corepack enable \
    && corepack prepare --activate pnpm@12.31.0+sha512.90cdfee8c65ef9820815252693b0ca14d16bb15283fb5729d82b37dc33c46f69a0dc2539c0cca8a7f737a5a1e20a351d630611ce0809504f824daa7e36f4b9d0 \
    && test "$(node --version)" = v22.24.0 \
    && test "$(pnpm --version)" = 12.31.0

# GitHub CLI: the release package, checked against the checksums published with it.
RUN arch="$(dpkg --print-architecture)" \
    && case "$arch" in \
        amd64) sum=76a64c047e63e296c7dc193ec56918dd852b6da8f1dbeeab5e60eb1faed01b7f ;; \
        arm64) sum=dc79baf37de1cd59e48ea51176ab2e2f86822da14fc1f7aec7a9c5f6792843ac ;; \
        *) echo "no GitHub CLI checksum for $arch" >&2; exit 1 ;; \
    esac \
    && curl -fsSL "https://github.com/cli/cli/releases/download/v2.108.0/gh_2.108.0_linux_${arch}.deb" -o /tmp/gh.deb \
    && echo "$sum  /tmp/gh.deb" | sha256sum -c - \
    && dpkg -i /tmp/gh.deb \
    && rm /tmp/gh.deb \
    && gh --version

# AWS CLI v2, so an agent holding scoped AWS credentials can use it directly.
# Copied from AWS's own image on Docker Hub, pinned by digest: its copy on Amazon ECR
# often refuses downloads without an account. The version is checked because
# the tag of a newer image was found to hold different versions for amd64 and arm64.
COPY --from=amazon/aws-cli:2.44.8@sha256:907b541299a1205cec6fb80ac7c4aec3c7bff7159b1cf5e2241a03fe253e60a1 \
    /usr/local/aws-cli /usr/local/aws-cli
RUN ln -s /usr/local/aws-cli/v2/current/bin/aws /usr/local/aws-cli/v2/current/bin/aws_completer /usr/local/bin/ \
    && aws --version | grep -q '^aws-cli/2\.44\.8 '

# Terraform, copied from HashiCorp's image pinned by digest. Tools an agent
# installs into the container at run time do not survive a restart; only the
# worktree and the agent home persist, so anything an agent needs on PATH
# belongs here.
COPY --from=hashicorp/terraform:1.17.3@sha256:6d6999dfef9c3b8c2e2b34bd13cd8c5f856b17565933d505c62add4893891a0f \
    /bin/terraform /usr/local/bin/
RUN terraform version

# uv and uvx, copied from the official image pinned by digest.
COPY --from=ghcr.io/astral-sh/uv:0.12.10@sha256:2bb3ebca0a796a155094a27773d290c4b074572e6107f171d88d086682fd2500 \
    /uv /uvx /usr/local/bin/

# Node toolchain: Claude Code and Pi, installed from the committed lockfile so
# the pin is the lockfile rather than a version string. Auto-update is off;
# IS_SANDBOX lets Claude Code run with bypass as container root, and
# CLAUDE_CONFIG_DIR keeps its state inside the mounted agent home.
COPY toolchain/package.json toolchain/package-lock.json /opt/agent-sandbox/toolchain/
RUN cd /opt/agent-sandbox/toolchain && npm ci --omit=dev && npm cache clean --force
ENV PATH=/opt/agent-sandbox/toolchain/node_modules/.bin:$PATH \
    DISABLE_AUTOUPDATER=1 \
    IS_SANDBOX=1 \
    CLAUDE_CONFIG_DIR=/root/.claude

# Pi agent template: the bridge package tree plus settings, seeded into each
# sandbox's agent home at run time. Built outside /root because /root is
# shadowed by the runtime home mount.
COPY pi-agent-template/ /opt/agent-sandbox/pi-agent-template/
RUN cd /opt/agent-sandbox/pi-agent-template/npm && npm ci --omit=dev && npm cache clean --force

# Fail the build if the pinned tools or the bridge template are not usable.
# The template is checked through a scratch copy so pi's first-run files
# (auth.json, models-store.json) do not end up in the template itself.
RUN test "$(claude --version | grep -o '[0-9][0-9.]*' | head -1)" = "2.1.263" \
    && test "$(pi --version | grep -o '[0-9][0-9.]*' | head -1)" = "0.85.1" \
    && cp -r /opt/agent-sandbox/pi-agent-template /tmp/pi-agent-check \
    && PI_CODING_AGENT_DIR=/tmp/pi-agent-check pi --list-models | grep -q claude-bridge \
    && rm -rf /tmp/pi-agent-check

# Every shell in the container exports /workspace/.env when it exists: login
# shells through profile.d, interactive ones through .bashrc, and the
# non-interactive `bash -c` an agent's tool runner spawns through BASH_ENV
# (set at run time). Secrets stay in the seeded file and never pass through
# docker's argument list.
RUN printf '%s\n' \
        '# agent-sandbox: export the seeded workspace .env into every shell' \
        '# -r, not -f: the seeded .env is 0600 and owned by the workspace user, so a shell' \
        '# another account opens (su postgres -c ... in a gate) must skip it, not fail on it.' \
        'if [ -r /workspace/.env ]; then set -a; . /workspace/.env; set +a; fi' \
        > /etc/profile.d/agent-sandbox-dotenv.sh \
    && chmod 0644 /etc/profile.d/agent-sandbox-dotenv.sh \
    && printf '\n. /etc/profile.d/agent-sandbox-dotenv.sh\n' >> /root/.bashrc

# Playwright's Chromium and its system libraries, for agents that
# check a frontend in a browser.
# Installed system-wide, so every user finds it. The version decides which
# Chromium is downloaded; the system libraries come from apt.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN npx --yes playwright@1.66.1 install --with-deps chromium \
    && chmod -R a+rX /opt/playwright \
    && npm cache clean --force

# Unprivileged user available on request. uid 1000 matches the common host uid;
# the Ubuntu image gives it to a user of its own, which is removed first.
RUN userdel ubuntu && rm -rf /home/ubuntu \
    && useradd -m -u 1000 -s /bin/bash agent

# Git refuses a repository that belongs to another user. The mounted worktree
# belongs to container root, so without this git would fail for `agent`, or for
# any account a test suite switches to. Every path, because the worktree is also
# mounted at its host path, which is not known here.
RUN git config --system --add safe.directory '*'

WORKDIR /workspace

# tini reaps zombies, so a killed agent cannot leave orphans behind.
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
