# Security

## Reporting a problem

Please report security issues privately, using "Report a vulnerability" on the repository's
Security tab, rather than in a public issue.

## Running it safely

- **Set an admin token when the proxy is reachable from other machines.** The proxy refuses to
  start on a non-loopback interface without `CACHING_PROXY_ADMIN_TOKEN`, because the stats,
  metrics, cache listing and purge endpoints would otherwise be open to anyone who can reach the
  port. `--allow-unauthenticated-admin` overrides that, for networks you control; the health
  check is always open. Pass the token through the environment rather than `--admin-token`,
  which shows in process listings.
- **Put TLS in front of it.** The proxy speaks plain HTTP to clients. Terminate TLS at a load
  balancer or reverse proxy.
- **Know what it shares.** It is a shared cache: it never stores responses to requests with
  `Authorization` or `Cookie`, responses that set cookies, `private` or `no-store` responses, or
  responses that vary on request headers. Origins that personalise responses without saying so
  through these headers should not be put behind a shared cache.
- **Logs are redacted.** Query-string values are replaced with `*` in every log line, and origin
  URLs with credentials in them are rejected.
- **Redirects stay on the origin.** The proxy follows redirects only within the configured origin
  (and the `http` to `https` upgrade), so an origin response can't make it fetch an internal
  address. Add other hosts with `--allow-redirect-host` only if you trust them; client credentials
  are never sent to them.
- **The monitoring stack is for local use.** `deploy/docker-compose.yml` publishes its ports on
  `127.0.0.1` only and uses a fixed demonstration token and lets anyone view Grafana without signing in. Change both
  before exposing it.
- **One process per cache file.** Two processes writing the same file overwrite each other.
