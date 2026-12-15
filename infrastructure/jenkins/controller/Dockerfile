FROM jenkins/jenkins:lts-jdk21

ENV JAVA_OPTS="-Djenkins.install.runSetupWizard=false -Xmx512m" \
    CASC_JENKINS_CONFIG=/var/jenkins_home/casc_configs/casc.yaml

USER root
RUN install -d -m 0700 -o jenkins -g jenkins /var/jenkins_shared /var/jenkins_cd_shared \
    && touch /var/jenkins_shared/.bootstrap /var/jenkins_cd_shared/.bootstrap
USER jenkins

COPY --chown=jenkins:jenkins plugins.txt /usr/share/jenkins/ref/plugins.txt
RUN jenkins-plugin-cli --plugin-file /usr/share/jenkins/ref/plugins.txt

COPY --chown=jenkins:jenkins casc.yaml /var/jenkins_home/casc_configs/casc.yaml
# The upstream entrypoint installs the reference copy into persisted Jenkins homes.
COPY --chown=jenkins:jenkins casc.yaml /usr/share/jenkins/ref/casc_configs/casc.yaml.override
COPY --chown=jenkins:jenkins init.groovy.d/01-agent-secret.groovy /usr/share/jenkins/ref/init.groovy.d/01-agent-secret.groovy.override
