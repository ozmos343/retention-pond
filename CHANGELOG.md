# changelog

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
additive only. the la.playa-isms still hardcoded in `app.py` (cors
allowlist, audio host/root, seed dirs, bind address, port) become
config in the next step — not in this release.
