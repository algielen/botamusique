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
  contain the password/tokens; `.dockerignore` and explicit Dockerfile `COPY`
  inputs exclude secrets and local data from the image build context. The
  latest remediation adds static regression coverage; it did not rerun an
  image build.

## Latest security remediation (unreleased)

- Mumble authorization and web-account ownership use registered `user_id`
  identities (or certificate hashes where applicable), not display names.
  Legacy admin names fail closed unless an explicit `admin_identity` mapping
  already exists; new configuration must use stable `id:`/`cert:` entries.
  Library deletion is admin-only in chat and web routes. A bare
  legacy web-account name is no longer sufficient to migrate ownership through
  `!web` or `!password`: those commands fail closed and leave the old row,
  tokens, and privileges untouched. The web password flow can opt in only after
  verifying the existing credential; other legacy rows need explicit
  administrator migration during a maintenance window.
- Queue/radio/error HTML is escaped at the untrusted interpolation points.
  Repeat and playlist growth are bounded, duplicate-ID removal is index-safe,
  and Mumble text callbacks use a bounded daemon worker pool. Validation
  workers release their lock and drop malformed remote items instead of dying.
- Web tokens are accepted only through POST forms or Bearer headers, never
  query strings. CSRF checks run before authentication and compare scheme,
  host, and effective port. Session cookies set HttpOnly/SameSite and Secure
  for HTTPS deployments. Payload and access-log redaction covers credentials.
- URL bans use canonical URLs and are checked before cached/ready returns,
  during playlist expansion, for radio validation, for secondary streams and
  thumbnails, and immediately before playback. Numeric IPv4 variants are
  normalized, and explicit bans compare resolved hostname aliases when the
  scheme, port, path, and query match; this does not enable private-network
  blocking. Artwork decoding has byte, dimension, and decoded-memory budgets.
  Docker builds copy explicit inputs and exclude environment/key files.
- Radio description JSON is streamed and capped at 64 KiB per endpoint; ICY
  intervals are clamped to 0–1 MiB and metadata to 64 KiB. Malformed radio
  metadata is contained. Mumble blob hashes are length-checked, blob retention
  is capped at 32 entries/4 MiB, malformed audio and unknown-channel ACLs are
  dropped, and unsupported codecs disable output instead of killing the thread.
  User-triggered library rescans are coalesced to one per 30 seconds; startup
  and the explicit admin rescan remain immediate.
- The post-remediation Sunfire depth run
  (`.sunfire/runs/20261224-231734-d59c4f`) completed 75/75 files. Its raw
  report also lists the accepted TLS and opt-in private-SSRF configurations;
  those are not new regressions and remain documented below. A subsequent
  bounded regression test confirmed automatic legacy admin-name claiming;
  that path is now fail-closed too (the submitted Sunfire file could not
  accept a late finding).
- Current validation: `406 passed, 4 skipped` with
  `uv run --no-sync pytest -p no:cacheprovider tests/ -q`;
  `uv run --no-sync ruff check src tests`, `uv run --no-sync ty check`, and
  `node --test tests/test_web_text.mjs` pass. A deterministic bounded fuzz
  check also sent 2,000 in-memory audio payloads through dispatch with no
  escaped exception. Docker image construction was not rerun for this
  remediation; static Dockerfile and `.dockerignore` regression tests pass.

## Known residual risks (accepted)

- SSRF (CWE-918): canonical URL bans and bot-owned redirect checks are
  enforced. Numeric IP forms are normalized and explicit-ban hostname alias
  comparison is best-effort (DNS answers can change), but private-network
  destination blocking is **opt-in** to preserve
  self-hosted streams (`url_block_private_networks = True`, with
  `url_allowed_networks` for trusted CIDRs). yt-dlp and ffmpeg have independent
  network stacks and can follow redirects or re-resolve DNS; a filtering HTTP
  proxy is still required for a hard egress boundary and DNS-rebinding
  protection. Trusted Mumble users remain the threat boundary when the option
  is disabled.
- On POSIX, a leaf renamed over between the delete-open and the unlinkat can
  still be unlinked instead of the validated inode; the post-unlink fstat now
  detects this and raises instead of failing silently. Closing it fully needs
  a delete-by-inode primitive Linux does not offer.
- Local filesystem races in general require write access to the music/tmp
  folders; the bot runs as a single trusted user against those folders.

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
