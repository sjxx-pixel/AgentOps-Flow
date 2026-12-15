#!/bin/bash
set -euo pipefail
export HOME=/home/jenkins USER=jenkins LOGNAME=jenkins

# Only the short-lived root bootstrap can read the controller-owned volume.
for ((attempt = 0; attempt < 60; attempt++)); do
    if [[ -s "$AOF_AGENT_SECRET_FILE" ]]; then
        # Remoting expands @file in Java. The pipe drains at startup, and the
        # secret never appears in argv, the agent environment, or a workspace.
        exec setpriv --reuid=jenkins --regid=jenkins --clear-groups --no-new-privs \
            /bin/bash -c '
                # Own the pipe inode so Java can reopen it as /proc/self/fd/0.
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
