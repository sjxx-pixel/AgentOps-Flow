FROM jenkins/inbound-agent:jdk21

COPY --from=docker:27-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker:27-cli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl git openssh-client ca-certificates python3 python3-yaml util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*' \
    && printf '%s\n' '#!/bin/sh' 'exec docker compose "$@"' > /usr/local/bin/docker-compose \
    && chmod 0755 /usr/local/bin/docker-compose \
    && usermod -u 1001 jenkins \
    && install -d -o jenkins -g jenkins /home/jenkins/agent /tmp/aof-releases

COPY --chmod=0755 agent-trusted/entrypoint.sh /usr/local/bin/aof-inbound-agent
COPY --chmod=0555 agent-trusted/aof_snapshot_fetch.py /opt/aof/aof_snapshot_fetch.py
USER jenkins
ENTRYPOINT ["/usr/local/bin/aof-inbound-agent"]
