# changelog

## 1.0.1 — 2026-12-09

one line, and it unblocks the standalone page: the login `Set-Cookie`
was `SameSite=Lax`, which is fine same-site (tunes ↔ add share the
`casuconsulto.click` site) but the standalone `/add` page runs on
`retention-pond-page.vercel.app` — cross-site — so the browser withheld
the session cookie on the follow-up auth check and the passcode gate
came straight back, even though the login itself had succeeded. the
cookie is now `SameSite=None` (still `Secure`, still `HttpOnly`), so a
cross-site client can hold a session. nothing else in the login path
or the auth model changed.

- `tests/test_login_cookie.py`: starts the real server in a temp dir
  with test-only credentials and asserts the login `Set-Cookie`
  carries `SameSite=None` + `Secure`, and a wrong passcode gets 401
  with no cookie.

## 1.0.0 — 2026-12-09

the extraction. tunes-add becomes its own project, descending from
tunes-add 1.1.2 — the service as it runs live on
`add.casuconsulto.click`, copied verbatim, no behaviour change.

- `app.py` 1.1.2, md5-verified identical to the live service
- `requirements.txt`, generated from the live venv (`pip freeze`) —
  there was none before this; the venv was the only record
- `tunes-add.service`, the systemd unit as it runs live
- `caddy/tunes-add.caddyfile`, the reverse-proxy block for the service
  host plus the file-server block for the audio dir
- `.env.example` (placeholder values only) + `setup-secrets.py`
  (hashes a typed passcode, generates the session secret)
- `README.md` with the frozen api contract (v1.0.0) and the operator's
  checklist

the api contract in the readme is frozen from here: new work is
additive only.

config-ification (same release, step 3 of the extraction): the
la.playa-isms are env vars now, defaults reproducing oz's instance
exactly — `CORS_ORIGINS` (comma-separated origins, `*` glob for one
dns-label segment), `AUDIO_ROOT`, `AUDIO_HOST`, `SEED_DIRS` (optional,
usually unset), `PORT` (default 8471). the service binds `127.0.0.1`
instead of `0.0.0.0`. `VERSION` is `1.0.0`.
