# ADR 0005 — Apache-2.0 and the core dependency boundary

**Accepted at Phase 0 for Developer v1.**

License AgentOpsFlow under Apache-2.0. Its express patent grant and redistribution terms support adoption of a single codebase across editions. MIT was considered for the project, but Apache-2.0 makes the patent terms explicit. Ship the license text with distributions and retain applicable notices. See the [Apache License, Version 2.0](https://www.apache.org/licenses/LICENSE-2.0).

Limit required core library dependencies to MIT or Apache-2.0. Review the selected version, transitive dependencies, bundled components and notice obligations before adoption or upgrade. Track independently deployed tools and container images separately, including their own redistribution terms.

Defer ELv2 dependencies and commercial Enterprise Edition features that would make core operation depend on restricted distribution or a vendor entitlement. Optional future integrations belong behind a Protocol and require a separate licensing decision. This narrows library choice and preserves a Developer installation that runs without commercial feature keys.

**Release check.** Compare a versioned dependency inventory against approved licenses. Resolve unknown licenses, preserve required notices and confirm a clean installation exercises the core workflows without deferred components.
