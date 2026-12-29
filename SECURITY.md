# Security Policy

## Reporting a vulnerability

Please report security issues **privately** using GitHub's private vulnerability reporting for this repository (Security → Report a vulnerability), if available. If that is not enabled, open a minimal issue asking the maintainers for a private channel — do **not** include exploit details, tokens, cookies, server addresses, or personal data in a public issue.

Please include:

- the affected version and commit/tag;
- a short description of the impact and reproduction steps;
- whether the issue requires a non-default configuration (e.g. a configured remote server, LLM endpoint, or exposed port).

## Scope and threat model

MoeFlow Client is a **local-first desktop client**:

- Its local HTTP service binds to loopback (`127.0.0.1`) by default. It is designed to be accessed only from the local machine and the local desktop shell.
- Server passwords/tokens and LLM API keys are stored locally only (tokens are kept in the local process; on Windows the server token uses DPAPI-backed storage). They are not intentionally exposed to the embedded WebView or uploaded to the configured server.
- A configured remote server receives project data only when you log in / upload / sync. A configured LLM endpoint (including a LAN or cloud endpoint) receives the prompts and images you send through it.
- The client does not ship models, fonts, or third-party runtimes. Review upstream advisories for Python/Node dependencies, ONNX Runtime, psd-studio's npm packages, and locally installed models.

**Do not expose the local client port to a LAN, public network, or reverse proxy.** Do not commit your data directory (`app.db`, `config.toml`, `secrets.json`, `webview/`, images/exports) or any API keys. See `.gitignore` and the README.

## Supported versions

Security fixes are targeted at the latest 0.4.x release. Older versions may not receive fixes.

## Out of scope (examples)

- Issues that require exposing the loopback service to untrusted networks or running it with elevated privileges;
- Vulnerabilities in third-party models, fonts, or upstream services (please report those upstream too);
- Social-engineering or physical-access scenarios;
- Reports without a reproducible impact on the current client.

Thanks for helping keep users safe.
