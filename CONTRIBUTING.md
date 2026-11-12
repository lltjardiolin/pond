# Contributing

Thanks for helping. A few rules keep Pond safe and easy to review:

1. **Open an issue first** for anything bigger than a small fix, so we can agree on the approach.
2. **Keep the safety model.** Anything that can reach outside the company must stay a card the owner taps;
   untrusted text stays data; engines in Chat stay read-only. Changes to `policy.py`, `agent_tools.py`, the
   connector or the CLI lock-down need tests that show the guard still holds.
3. **Tests and checks pass:**
   ```bash
   cd backend && UACC_TEST_DATABASE_URL=postgresql://pond@127.0.0.1:5432/pond_test uv run pytest -q
   cd frontend && npx tsc -b && npx eslint . && npm run check && npm run build
   ```
4. **No private data.** Use made-up names (Agent A, Sam, example.com, 192.0.2.x) in code, tests and docs, and run
   `scripts/publish-check` before you push.
5. **Migrations are append-only:** add a new numbered file in `backend/uacc/migrations/`; never edit one that has
   shipped in a release.
6. English only in code, comments, logs and UI text. Small, focused commits with a clear message.

By contributing you agree that your contribution is licensed under the MIT License (see LICENSE).
