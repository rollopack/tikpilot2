# Tikpilot² Security Policy

Tikpilot² is an independently maintained evolution of
[Tikpilot by maximdr86](https://github.com/maximdr86/tikpilot). It stores
recoverable credentials for managed routers and can perform privileged router
operations. The project has not undergone a formal third-party security audit.

## Reporting a vulnerability

Please do **not** open a public issue. Use GitHub's private reporting instead:
[Report a vulnerability](https://github.com/rollopack/tikpilot2/security/advisories/new).

Include the affected version or commit, deployment method, impact, and a
minimal reproduction. Do not include live router credentials, customer
configurations, or other sensitive data. This is a spare-time project, so there
is no guaranteed response or fix timeline; reports involving credential
disclosure or authentication bypass receive priority.

Please report against the latest published release when possible. Security
fixes for older releases are not guaranteed.

## What matters most here

Tikpilot² stores credentials for an entire router fleet. In rough order of
severity:

1. **Router credential exposure:** access to decrypted passwords, the
   encryption key and database together, or accidental disclosure through an
   API response, page, export, backup, or log.
2. **Authentication or OTP bypass:** access without valid credentials, bypass
   of a required one-time code, unverified delivery-channel use, or reuse of a
   consumed recovery code.
3. **Authorization bypass:** acting outside a user's granted capabilities or
   device scope, including unauthorized access to router operations.
4. Session fixation, CSRF on state-changing requests, and stored XSS in device
   names, comments, or job results.

## Known design limits

These behaviors are intentional by themselves. A bypass, exposure, or unsafe
deployment that changes their security impact is still worth reporting.

* **Router passwords are reversibly encrypted with Fernet, not hashed.** The
  app needs to use them to log in to routers. Protect the database and
  `data/fernet.key` together; backups and panel archives can contain both.
* **HTTPS is not built in.** The app serves plain HTTP and should sit behind a
  TLS-terminating reverse proxy when accessed over an untrusted network. Set
  `COOKIE_SECURE=1` when HTTPS is configured.
* **Conditional OTP is optional and disabled by default.** With
  `OTP_AUTH_ENABLED=1`, browser sign-ins from outside `ADMIN_NETWORKS` require a
  one-time code after the password; users on a configured trusted network do
  not get this additional prompt. Configure trusted CIDRs and trusted proxies
  deliberately.
* **OTP channels must be verified per account.** Email and Telegram can be used
  for delivery. Telegram delivery also requires `OTP_TELEGRAM_ENABLED=1` and
  uses the first configured notification bot; verify the Telegram channel again
  after changing that bot. Telegram delivery is separate from enabling OTP
  authentication.
* **Recovery codes are opt-in.** A user must explicitly request them with their
  current password after verifying a delivery channel. Each code is single-use
  and is shown only when generated.
* **Use a unique administrator password.** The Ubuntu installer generates one
  for a fresh installation, and Docker Compose requires `ADMIN_PASSWORD`.
  Direct application runs default to `admin` / `admin` unless configured
  otherwise. Changing `.env` does not change existing account passwords.
* **Docker binds to localhost by default and runs as UID/GID `10001`.** An empty
  `ADMIN_NETWORKS` allows access from any reachable network and logs a warning;
  configure trusted CIDRs and deliberately configure any public binding.
* **Permissions are enforced server-side.** Users have capabilities and device
  scopes. RouterOS commands are an intended feature, but a way to invoke an
  operation without the required permission or scope is a security issue.

## Deployment advice

* Keep the panel on a management network or behind a VPN; do not expose it
  directly to the internet.
* Give the RouterOS API user only the policies it needs and restrict the API
  service to the panel server's address.
* Tikpilot² encrypts API-SSL connections but does not verify the router's TLS
  certificate. Treat API-SSL as transport encryption, not router identity
  verification; retain network and service-address restrictions.
* Protect `DATA_DIR`, including the database, `fernet.key`, backups, and panel
  archives. Back up the encryption key securely: losing it requires re-entering
  router passwords; exposing it with the database exposes those passwords.
