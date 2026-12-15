# Contributing

Read [AGENTS.md](AGENTS.md) and the architecture documents relevant to your change. Use synthetic data and keep credentials, local state, and generated reports out of patches.

Use Python 3.12+, Node.js 22, and Git. In a Python virtual environment, run from `backend/`:

```sh
python -m pip install . pytest ruff
python -m ruff check .
python -m pytest
```

For migrations, point `DATABASE_URL` at a disposable SQLite database and run Alembic upgrade to `head`, downgrade to `base`, then upgrade to `head` again.

From `frontend/`:

```sh
npm ci
npm run typecheck
npm test
npm run build
```

See the [official demo](examples/order-support-agent/README.md) for evaluation commands. Include test results and dependency or licensing changes in your pull request. Contributions use the [Apache-2.0 license](LICENSE).
