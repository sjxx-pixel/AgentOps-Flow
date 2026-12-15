# ADR 0002 — Jenkins Configuration as Code and split execution trust

**Accepted at Phase 0 for Developer v1.**

Repository code can run arbitrary build steps. A shared executor with deployment authority would let that code act on a Deployment Environment. Declare a zero-executor Jenkins Controller through Jenkins Configuration as Code (JCasC). Separate inbound identities, permissions and worker filesystems. Bind platform-owned jobs to the permitted pool.

The default `untrusted-eval` pool runs build and evaluation work without a host Docker socket. Enable the `trusted-cd` pool only under the opt-in cd profile. Deploy pinned images through trusted definitions into an isolated `aof-target-*` Compose namespace. A node label alone cannot authorize CD.

Building on the Controller or mounting the same Docker socket on both agents would collapse these trust boundaries. The split costs a second agent configuration and a separate image handoff. Verify effective executor count, mounts, job permissions and rejected cross-pool dispatch after loading JCasC. See [Jenkins controller isolation](https://www.jenkins.io/doc/book/security/controller-isolation/).
