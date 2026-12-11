# Code scanning follow-up

Review of the 12 open GitHub CodeQL alerts on 2026-10-29, plus the follow-up
items below. Alert links: https://github.com/algielen/botamusique/security/code-scanning

A local Sunfire quick scan (2026-12-11, `.sunfire/runs/20261211-200711-3bae1d`)
confirmed the open items before the fixes and re-confirmed closure after them:
1 high (TLS `CERT_NONE`), 3 medium (unanchored enumeration, Windows subprocess
pathname reopen, pathname tmp cleanup), 3 low (delete TOCTOU, upload cleanup
gap, PBKDF2-SHA1/100k), 0 critical.

## Closed (verified in code and tests)

- Alerts #1–#3: default both Docker workflows to `contents: read`.
- Alerts #11–#12 and the additional HTML follow-up: all web text fields use
  `textContent`; playlist links are built with DOM APIs guarded to `http(s):`;
  the API sends plain URLs, never HTML strings. CodeQL reports no alerts.
- Chat markup injection: all send paths escape via `html.escape`.
- Web/API input validation: bad indexes/floats/ranges/actions return 400;
  `add_url`/`add_radio` accept http(s) only.
- Alert #10 (protocol): TLS 1.2 minimum enforced explicitly with a
  regression test (`tests/test_tls.py`).
- TLS certificate verification: opt-in implemented (see below).
- Unanchored directory enumeration: `LocalFiles.walk()`/`scandir()` pin the
  directory chain (POSIX no-follow dir FDs, Windows deny-write/delete
  handles); `folders()`, the library scan and `!list`/`!listdir` enumerate
  through it.
- Pathname-based tmp cleanup: `clear_tmp_folder` enumerates via the pinned
  walk and deletes via the secured delete path.
- Delete TOCTOU: POSIX open+fstat+unlinkat with post-unlink replacement
  detection; Windows delete-by-handle (`FILE_DISPOSITION_INFO_EX` with
  `DELETE|POSIX_SEMANTICS`).
- Windows subprocess pathname reopen: `open()` returns a `PinnedFile` on
  Windows that keeps ancestor pins until close; the bot holds the input open
  for the whole ffmpeg playback.
- Upload failure cleanup: post-save failures delete the stored file and roll
  back the folder-label registration.

## TLS: certificate verification (alert #10 follow-up)

The control connection is always encrypted with TLS 1.2 or newer, but the
default remains `verify_mode=CERT_NONE` (historic behavior, non-breaking).
A loud warning is logged at startup whenever verification is off.

Opt-in verification is available through new `[server]` options:

- `tls_verify = on`: verify the server certificate chain against the system
  trust store plus `tls_ca_bundle` (if set), and check the hostname
  (`tls_server_name` overrides the verified name, e.g. when `host` is an IP).
- `tls_verify = pin`: skip chain validation but require the SHA-256
  fingerprint in `tls_pinned_fingerprint` to match the peer certificate
  (self-signed servers). The connection fails closed on mismatch.
- `tls_verify = off`: previous behavior, with the startup warning.

pymumble's `Mumble()` exposes the same knobs (`verify_mode`,
`server_hostname`, `cafile`, `capath`, `pinned_fingerprint`) with unchanged
defaults for library backward compatibility. Tests cover trusted,
self-signed, expired and wrong-host certificates plus pin accept/reject
against real TLS handshakes (`tests/test_tls.py`, `cryptography` dev dep).

## Depth-scan follow-ups (2026-12-11, run 20261211-203418-94f01d) — fixed

- Residual chat markup injection through unescaped `tr()` interpolations
  (format_title/url/tags/regex errors, PlaylistURLItem.format_song_string):
  all escaped at the call sites; regression test in tests/test_constants.py.
- Web auth: unknown `auth_method` failed open — now fails closed (403) plus a
  startup warning. Token accepted via POST form / Bearer header; the token page
  uses POST. CSRF: cross-origin state-changing requests rejected.
  Proxy headers only honored from `trusted_proxies` (default loopback).
  Uploads enforce `max_upload_file_size` (413). Passwords: PBKDF2-SHA256/600k
  with legacy verify + rehash on login.
- Radio `icy-metaint` unbounded read capped; pymumble debug logs no longer
  contain the password/tokens; `.dockerignore` excludes secrets and local
  data from the image build context (Docker build verified).

## Known residual risks (accepted)

- SSRF (CWE-918, by design): the bot fetches user-supplied URLs/radio streams
  via yt-dlp/ffmpeg/requests; only http(s) URLs are accepted, but there is no
  private-address allowlist because self-hosted streams are a core use case.
  Trusted Mumble users are the threat boundary here.
- On POSIX, a leaf renamed over between the delete-open and the unlinkat can
  still be unlinked instead of the validated inode; the post-unlink fstat now
  detects this and raises instead of failing silently. Closing it fully needs
  a delete-by-inode primitive Linux does not offer.
- Local filesystem races in general require write access to the music/tmp
  folders; the bot runs as a single trusted user against those folders.
- Admin checks (`is_admin`) match the Mumble display name, which is unique among
  connected users but not cryptographically bound to a registered account;
  `web_access_requires_registration` mitigates the web side.
- `delete_allowed` defaults to True (existing product behavior): library
  deletion from chat is available to all channel users when enabled.
- Token-in-URL (`?token=`) remains supported for API links; the web UI uses
  POST. Tokens are stored hashed and expire per `token_ttl`.

## Validation

- `uv run pytest tests/ -q` — full suite (266 passed, 4 platform-skipped on
  Windows at the time of writing).
- `node --test tests/test_web_text.mjs` — literal-text rendering and tag
  filtering.
- `uv run ruff check src tests` — no new findings introduced (the tree has
  pre-existing lint debt).
- Local Sunfire scans: quick before the fixes, depth after; reports under
  `.sunfire/runs/` (git-ignored).
- Re-run GitHub CodeQL after publishing the branch; local scans cannot confirm
  GitHub alert closure.
