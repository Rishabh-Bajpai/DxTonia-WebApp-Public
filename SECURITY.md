# Security Policy

## Supported Versions

Security updates are applied to the `main` branch.

| Branch | Supported |
|--------|-----------|
| `main` | Yes |

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities.

Instead, report security issues privately through GitHub's **Private Vulnerability Reporting** feature on the repository (**Security → Report a vulnerability**). Include:

- A clear description of the issue and potential impact
- Steps to reproduce or a minimal proof of concept
- Any relevant configuration details (without real secrets or patient data)

We will acknowledge reports and work on a fix as quickly as possible.

## Production Deployment Hardening Checklist

When deploying DxTonia Web in production or any shared environment:

1. **Secrets:** Generate a unique, cryptographically strong `SECRET_KEY` (never use example or fallback dev keys).
2. **Admin bootstrap:** Set `DXTONIA_ADMIN_EMAIL_AUTO_GRANT=false` so self-registration cannot mint administrator accounts. Provision admins explicitly with:

   ```bash
   python scripts/grant_admin.py admin@example.com
   ```

3. **HTTPS & cookies:** Serve the app strictly behind HTTPS and set:

   ```env
   DXTONIA_SESSION_COOKIE_SECURE=true
   DXTONIA_SECURITY_HEADERS_HSTS_ENABLED=true
   ```

4. **Isolated runtime roots:** Keep `DXTONIA_UPLOAD_FOLDER`, `DXTONIA_OUTPUT_FOLDER`, `DXTONIA_INSTANCE_FOLDER`, `DXTONIA_DATABASE_PATH`, `DXTONIA_BACKUP_ROOT`, `DXTONIA_REDIS_URL`, and `DXTONIA_RQ_QUEUE_NAME` completely isolated per environment.
5. **Network binding:** Keep Redis and local dev servers bound to `127.0.0.1` unless fronted by a properly secured reverse proxy and firewall.
6. **Data protection:** Because videos and analysis outputs may contain sensitive clinical or personal data, ensure host-level access controls, disk encryption, and encrypted off-host backups.

## Reference Implementation Notice

This public repository is shared for **research and educational purposes only**, as a reference implementation of the background application code used in our paper. It is provided **"as is" without warranties or guarantees**, and is not intended to be deployed directly to production without additional hardening.

The original deployed server associated with the paper may differ from this public repository due to additional infrastructure- and deployment-level controls not included here (such as external identity/SSO via Zitadel/OIDC, reverse-proxy/WAF protections, RAID/AES-256 storage encryption, incremental backups, and automated 30-day retention/purge policies).
