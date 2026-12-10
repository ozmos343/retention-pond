#!/usr/bin/env python3
"""Build the standalone /add page from the tunes-add ui/ source.

One static site, three files: index.html + add.js + add.css — served
from any static host, no player, no build step at serve time. The page
drives the tunes-add service over its api (search, enqueue, queue,
status, library) exactly like the la.playa embed; the only difference
is the wrapping: a minimal header here, the player chrome there, and
recently-added rows link to the mp3s here (add.js decides that from
whether the player's row registry exists — see canPlayInline()).

The service url is the ONE config value. It is baked into the page at
build time as the section's data-service attribute:
  --service https://add.casuconsulto.click   (the default)
  or ADD_SERVICE_URL in the environment. A residential deploy builds
  with their own service origin, and that origin must be in the
  service's CORS_ORIGINS — the page cannot work cross-origin without it.

Usage:
  python3 ui/build-standalone.py [--service URL] [--out DIR]
Default out dir is <repo>/../tunes-add-page (next to the repo, not in
it — the deploy source lives outside the repo on purpose).
"""
import argparse
import os
import sys

UI_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(UI_DIR)

# ---- the one config value ----------------------------------------------
# Default: oz's live service. Override per deploy: --service, or the
# ADD_SERVICE_URL env var. Nothing else in the page is per-instance.
DEFAULT_SERVICE_URL = "https://add.casuconsulto.click"

NOTHING_ADDED = '<li><span class="sub">nothing added yet — search above and queue a track.</span></li>'

PAGE_HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<title>add — tunes-add</title>
<meta name="description" content="search youtube, soundcloud and suno, queue downloads, grow the library." />
<meta name="theme-color" content="#050505" />
<link rel="stylesheet" href="add.css" />
</head>
<body>
<header class="mini-head">
<a class="wordmark" href="/">tunes-add</a>
<p class="sub">search youtube, soundcloud and suno — queue downloads.</p>
</header>
<h1>add<span class="accent">_</span></h1>
<p class="sub">one box: type to search youtube + soundcloud, or paste a link to download it. suno works by link — paste a suno song, playlist or album url, or a bare clip id.</p>
"""

PAGE_TAIL = """
<script src="add.js"></script>
</body>
</html>
"""


def fail(msg):
    raise SystemExit(f"build-standalone: {msg}")


def main():
    ap = argparse.ArgumentParser(description="build the standalone /add page")
    ap.add_argument("--service", default=os.environ.get("ADD_SERVICE_URL", DEFAULT_SERVICE_URL),
                    help="tunes-add service origin (default: %(default)s)")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(REPO_DIR), "tunes-add-page"),
                    help="output directory (default: %(default)s)")
    args = ap.parse_args()
    service = args.service.rstrip("/")

    template_path = os.path.join(UI_DIR, "add.html")
    js_path = os.path.join(UI_DIR, "add.js")
    css_path = os.path.join(UI_DIR, "add.css")
    for p in (template_path, js_path, css_path):
        if not os.path.exists(p):
            fail(f"missing ui source file: {p}")

    with open(template_path) as f:
        template = f.read()
    begin = "<!-- ADD-INTERFACE-BEGIN -->"
    end = "<!-- ADD-INTERFACE-END -->"
    if begin not in template or end not in template:
        fail(f"{template_path} is missing the ADD-INTERFACE markers")
    fragment = template.split(begin, 1)[1].split(end, 1)[0]
    for placeholder in ("{{SERVICE_URL}}", "{{RECENT_COUNT}}", "<!-- ADD-RECENT-ROWS -->"):
        if placeholder not in fragment:
            fail(f"{template_path} is missing placeholder {placeholder}")

    fragment = (fragment
                .replace("{{SERVICE_URL}}", service)
                .replace("{{RECENT_COUNT}}", "0 tracks")
                .replace("<!-- ADD-RECENT-ROWS -->", NOTHING_ADDED))

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "index.html"), "w") as f:
        f.write(PAGE_HEAD + fragment + PAGE_TAIL)
    for name in ("add.js", "add.css"):
        with open(os.path.join(UI_DIR, name), "rb") as src, \
                open(os.path.join(args.out, name), "wb") as dst:
            dst.write(src.read())
    print(f"standalone /add built: {args.out}/index.html (+ add.js, add.css)")
    print(f"service: {service}")


if __name__ == "__main__":
    main()
