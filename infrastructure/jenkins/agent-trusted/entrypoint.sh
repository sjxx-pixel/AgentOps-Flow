#!/bin/bash
set -euo pipefail
export HOME=/home/jenkins USER=jenkins LOGNAME=jenkins

group_arg="--clear-groups"
if [[ -S /var/run/docker.sock ]]; then
    sock_gid="$(stat -c '%g' /var/run/docker.sock)"
    group_arg="--groups=${sock_gid}"
fi

# Only the short-lived root bootstrap can read the controller-owned volume.
for ((attempt = 0; attempt < 60; attempt++)); do
    if [[ -s "$AOF_AGENT_SECRET_FILE" ]]; then
        exec setpriv --reuid=jenkins --regid=jenkins "$group_arg" --no-new-privs \
            /bin/bash -c '
                exec 3<&0
                exec java "-Xmx$AOF_AGENT_HEAP" -XX:+DisableAttachMechanism \
                    -jar /usr/share/jenkins/agent.jar -url "$AOF_AGENT_URL" \
                    -name "$AOF_AGENT_NAME" -webSocket -workDir /home/jenkins/agent \
                    -secret @/proc/self/fd/0 < <(cat <&3) 3<&-
            ' < <(cat -- "$AOF_AGENT_SECRET_FILE")
    fi
    sleep 2
done

echo 'Timed out waiting for the Jenkins inbound agent secret' >&2
exit 1
