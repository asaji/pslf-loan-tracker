# Security & Privacy Architecture

Student loan records contain highly sensitive personal and financial data (SSNs, loan award IDs, employer EINs, bank account numbers, payment histories). This toolkit is designed from the ground up so **zero data ever leaves your computer**.

## Core Protections

1. **100% Local Execution:** Zero external API calls, zero telemetry, zero third-party CDNs, and zero cloud dependencies.
2. **Local-Only Git Guard:** `./loanctl init` installs a Git `pre-push` hook that blocks `git push` unless explicitly overridden with `ALLOW_SENSITIVE_PUSH=1`. Binary archives (`PDF`, screenshots) and raw inboxes are ignored in `.gitignore`.
3. **Hardened Localhost Web UI (`./loanctl ui`):**
   - Binds strictly to loopback (`127.0.0.1`, `localhost`, or `::1`); refuses non-loopback addresses.
   - **DNS-Rebinding Defense:** Rejects every HTTP request (page, API, or file) whose `Host` header hostname is not loopback (`403 Forbidden`).
   - **CSRF & Read Protection:** Embeds a per-session cryptographically random token required on all API reads (`X-Loanctl-Token` header or `?t=` on inline file URLs) and all `POST` mutations (plus strict loopback `Origin` checks).
   - **Archived File Sandboxing:** Never serves archived documents as `text/html` or `image/svg+xml`; enforces `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, strict `Content-Security-Policy` (`sandbox` on non-PDF files), and a path-traversal jail confined strictly to each borrower's `archive/` directory.
   - **XSS Defense:** Escapes all HTML entities and serializes inline JS handler arguments safely via `jsArg()` (`JSON.stringify` + HTML entity escaping).
4. **Atomic Writes & Cross-Process Locking:**
   - All CSV and JSON updates use atomic same-directory temp-file + `fsync` + `os.replace`.
   - `vault_lock` combines a reentrant thread lock with `fcntl.flock` stored outside cloud-synced folders so concurrent CLI, AI agent, and Web UI operations cannot overwrite each other.
5. **Borrower Isolation & Chain of Custody:**
   - Separate per-borrower vaults under `borrowers/<id>/`.
   - Cross-borrower SHA-256 duplicate blocking and optional `MyStudentData.txt` legal-name identity checks.
   - SHA-256 verification on every archived document (`./loanctl verify`) and every exported dispute exhibit (`./loanctl export-packet`).

## Reporting Security Issues

If you discover a security bug (such as path traversal, XSS, CSRF bypass, or data-loss race), please open a private security advisory or minimal reproducible issue **without including any real personal data**.
