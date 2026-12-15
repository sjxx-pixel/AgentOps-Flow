# ADR 0001 — Modular monolith with Jenkins asynchronous execution

**Accepted at Phase 0 for Developer v1.**

A local operator must be able to restart the platform and recover an in-flight Pipeline Run without operating a message broker. Keep FastAPI routes thin and business invariants in typed domain modules with direct SQLAlchemy Session access and injected Protocols. Persist command intent in SQLite with WAL enabled. Use Jenkins for asynchronous execution and a FastAPI asyncio reconciler for bounded polling and durable state transitions.

Microservices introduce remote failure and transaction boundaries before there are independent scaling requirements. Redis and Celery add a second durable-work boundary while Jenkins already owns external execution. Neither alternative resolves an ambiguous Jenkins submission.

**Consequence.** SQLite serializes writers. Keep transactions short and external I/O outside them. A restart scans durable state. Revisit distributed claims and PostgreSQL when measured write contention or multi-instance availability requires them. Validate recovery by stopping FastAPI after Jenkins accepts a command. See the [execution model](../architecture/execution-model.md).
