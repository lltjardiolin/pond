# Security

Pond holds the keys to your agents, your email and your documents, so security reports are very welcome.

## Reporting a vulnerability

Please do **not** open a public issue. Use GitHub's private vulnerability reporting on this repository
(Security → Report a vulnerability). Include what you found, how to reproduce it, and the impact you expect.
You should get an answer within a week. Please give us a reasonable time to fix it before you disclose it.

In scope: anything that lets text from an agent, an email, a file or a model cause an action without the owner's
tap; bypasses of the classifier, the hard rules, the taint or the probe gates; sign-in, session, step-up and
connector (OAuth) flaws; SSRF; secrets leaking into logs, responses or the database in plaintext; escapes from the
attachment sandbox or the CLI lock-down.

Out of scope: setups that expose the app itself (not just the connector paths) to the internet, and issues in the
agent runtimes or CLIs themselves (report those upstream).

## Hardening checklist for your install

- Reach Pond only over a private network (Tailscale); serve only the connector paths publicly, if at all.
- Run it as its own user (`deploy/systemd/pond-hardened.service.example`), with a least-privilege database role.
- Keep `.secrets/` (or `UACC_SECRETS_DIR`) at 0700 and back it up encrypted: it holds the vault master key.
- Pin the Claude and Codex CLIs to read-only copies and re-run the probes after every update.
- Run `scripts/publish-check` before you publish a fork.
