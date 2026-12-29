# The smallest image agent-sandbox can run: git, an init, and the Pi template
# directory a new sandbox is seeded from. The shipped image has its own CI job.
FROM ubuntu:24.04
RUN apt-get update \
    && apt-get install -y --no-install-recommends git tini \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*' \
    && mkdir -p /opt/agent-sandbox/pi-agent-template \
    && install -m 4755 /usr/bin/id /usr/local/bin/setuid-id
ENTRYPOINT ["/usr/bin/tini", "--"]
