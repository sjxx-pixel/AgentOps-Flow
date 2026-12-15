import hudson.model.Node
import hudson.model.Queue
import hudson.model.queue.CauseOfBlockage
import hudson.model.queue.QueueTaskDispatcher
import jenkins.model.Jenkins
import org.jenkinsci.plugins.workflow.job.WorkflowJob

import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.Path
import java.nio.file.StandardCopyOption
import java.nio.file.attribute.PosixFilePermissions

class ReservedAgent extends CauseOfBlockage {
    private final String description

    ReservedAgent(String description) {
        this.description = description
    }

    @Override
    String getShortDescription() {
        return description
    }
}

class TrustedAgentDispatcher extends QueueTaskDispatcher {
    private final Set<String> trustedJobs

    TrustedAgentDispatcher(Set<String> trustedJobs) {
        this.trustedJobs = trustedJobs
    }

    @Override
    CauseOfBlockage canTake(Node node, Queue.BuildableItem item) {
        def owner = item.task.getOwnerTask()
        boolean trusted = owner instanceof WorkflowJob && (owner.fullName ==~ /^aof-cd-[0-9a-f]{32}$/ || trustedJobs.contains(owner.fullName))
        if (node.nodeName == 'trusted-cd-1' && !trusted) {
            return new ReservedAgent('Reserved for the platform-owned CD job')
        }
        if (node.nodeName == 'untrusted-eval-1' && trusted) {
            return new ReservedAgent('CD jobs require the trusted agent')
        }
        return null
    }
}

def controller = Jenkins.get()
def trustedJobs = (System.getenv('AOF_TRUSTED_CD_JOBS') ?: '').split(',')
    .collect { it.trim() }.findAll { it }.toSet()
controller.getExtensionList(QueueTaskDispatcher).add(
    new TrustedAgentDispatcher(trustedJobs)
)

[
    'untrusted-eval-1': '/var/jenkins_shared/untrusted-agent-secret',
    'trusted-cd-1': '/var/jenkins_cd_shared/trusted-agent-secret',
].each { name, location ->
    def computer = controller.getComputer(name)
    if (computer == null) {
        throw new IllegalStateException("Missing JCasC inbound node ${name}")
    }
    def destination = Path.of(location)
    Files.setPosixFilePermissions(destination.parent, PosixFilePermissions.fromString('rwx------'))
    def temporary = Files.createTempFile(destination.parent, '.agent-secret-', '.tmp',
        PosixFilePermissions.asFileAttribute(PosixFilePermissions.fromString('rw-------')))
    try {
        Files.writeString(temporary, computer.jnlpMac + '\n', StandardCharsets.UTF_8)
        Files.move(temporary, destination, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    } finally {
        Files.deleteIfExists(temporary)
    }
}
Files.createFile(Path.of('/run/aof/agents-ready'))
