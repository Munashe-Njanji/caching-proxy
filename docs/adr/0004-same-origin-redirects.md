# ADR 0004: Follow redirects only within the origin, and only for repeatable requests

- Status: accepted (supersedes following every redirect, used up to 2.0.0)
- Date: 2026-12-20

## Context

Version 1.1.0 started following origin redirects so that `--origin http://dummyjson.com`, which
redirects to `https://`, would be proxied and cached instead of sending the client away. It
followed every redirect, to any host, with the client's headers.

A redirect the proxy follows is a request made from the proxy's own network. An origin, or anyone
who can influence one of its responses, could answer `302 Location: http://127.0.0.1:8080/admin`
or point at a cloud metadata address, and the proxy would fetch it and hand the result back
(server-side request forgery). Custom credential headers such as `X-Api-Key` would go along too,
because an HTTP client can only recognise the standard ones.

## Decision

- Redirects are followed only to the configured origin: the same scheme, host and port, plus the
  usual `http` to `https` upgrade on the same host.
- Other hosts are followed only if the operator lists them with `--allow-redirect-host`, and then
  only with an allowlist of harmless headers (`Accept`, `User-Agent`, `X-Request-ID`, tracing
  headers...). `Authorization`, `Cookie` and anything unrecognised are dropped.
- Only `GET` and `HEAD` without a body are followed. Other methods get the redirect back.
- Any redirect that is not followed, and the last one after ten hops, is passed to the client
  unchanged, so the client can still decide to follow it from its own network.

## Reasons

- **Same-origin by default** keeps the original use case (TLS upgrade, moved paths) working and
  closes the internal-network hole without configuration.
- **An allowlist rather than a blocklist of private addresses.** Blocking `127.0.0.0/8`,
  `10.0.0.0/8`, `169.254.169.254` and the rest is easy to get wrong (DNS names that resolve to
  them, IPv6 forms, rebinding between check and connect). Naming the hosts that are trusted
  avoids all of that.
- **Not replaying bodies.** Request bodies are streamed to the origin and are gone by the time a
  `307` arrives, and silently turning a `POST` into a `GET` on `301`/`302`/`303` changes what the
  client asked for. Passing the redirect back lets the client choose.

## Consequences

- An origin that redirects to a CDN or another API host needs `--allow-redirect-host` for those
  responses to be cached. Without it the client receives the redirect, as with
  `--no-follow-redirects`.
- `caching_proxy_upstream_redirects_total{outcome}` counts redirects followed, refused by the
  policy, and stopped at the limit, so a refusal is visible in monitoring.
