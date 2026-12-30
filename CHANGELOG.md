# Changelog

All notable changes to this fork of [azlux/botamusique](https://github.com/azlux/botamusique) are documented here.
The fork point is upstream commit `2760a14` (2024-05-14); the first fork release is 8.0.0.
Versions correspond to the git tags; the current version is aligned with `version` in `pyproject.toml`.

## [v8.15.1] - 2026-12-30

- **Web UI fix:** the music library rendered empty for web users who are not bot admins (e.g. every `auth_method = password` login unless a `config:` admin entry matches). When `delete_allowed` is false, the UI removed all `.library-delete` buttons document-wide — including the trash button inside the hidden `#library-item` template — and the item renderer then crashed on the missing button (`main.mjs`, `addResultItem`), aborting the entire library render. The renderer now tolerates the absent trash button; deletion stays admin-only on the server.

## [v8.15.0] - 2026-12-29

- **Production web server:** the web interface is now served by an embedded [Waitress](https://docs.pylonsproject.org/projects/waitress/) server (pinned) instead of the Werkzeug development server, running in the existing web thread with a bounded pool of 4 worker threads. Proxy-header handling, authentication, CSRF protection, and access-log format/redaction are unchanged; the server also rejects request bodies above `max_upload_file_size` plus 1 MiB of multipart headroom with 413. The only visible differences are the `Server` response header and the startup log line. See [issue #143](https://github.com/algielen/botamusique/issues/143).
- **Concurrency hardening:** auth bad-attempt counting is serialized (exact counts, single ban entry), playlist mode switches copy and retire the old playlist under its lock so a replaced playlist's validation thread cannot free shared cache or library state, and web playlist read-modify sequences hold the playlist lock. Remaining known interleavings are documented in AGENTS.md.
- **Access-log timezone:** the Waitress access-log middleware formatted timestamps in UTC, so web access lines ran one hour behind the rest of the bot log (local time). They now use local time, matching the Werkzeug behavior the middleware reproduces; month names stay locale-independent.
- **Test suites:** web integration tests run the real HTTP stack (auth, CSRF, playlist REST state machine, uploads, downloads), and a local end-to-end suite starts a murmur container, the bot as a subprocess, and a registered pymumble client to cover chat commands, audio reception, the `!web` token flow with real HTTP login, and playlist persistence across a restart. The E2E suite is local-only (`BAM_E2E=1 uv run pytest tests/e2e -v`) and skipped in CI.

## [v8.14.2] - 2026-12-29

- **Web login fix:** submitting the token login form returned 405 Method Not Allowed — the form posts back to the page that rendered it, and those read-only routes were GET-only. They now accept POST (the CSRF gate is unchanged), so submitting the form signs you in and renders the interface; the token still never appears in URLs.
- **Cache path robustness:** download, cache and ZIP paths are built with `os.path.join` instead of string concatenation, so `tmp_folder` no longer needs a trailing separator — a missing one previously sent downloads outside the cache directory (e.g. `.../tmp<id>` next to `tmp/`). Items restored from the library database whose stored cache path lies outside `tmp_folder` — left by an older configuration or by another deployment sharing the database — are treated as not cached and re-downloaded or re-streamed instead of failing at launch with "Download is outside the cache".
- **Playlist item restore:** `PlaylistURLItem.from_dict` now initializes `pipe_mode`; previously a playlist item restored from the library database crashed with `AttributeError` as soon as validation touched the missing attribute.

## [v8.14.1] - 2026-12-26

- **Proxy compatibility:** trusted reverse proxies can now use `X-Forwarded-Proto` and `X-Forwarded-Scheme` alongside legacy `X-Scheme`. Every supplied scheme header must contain one HTTP/HTTPS token and all values must agree; invalid or conflicting values from trusted proxies receive 400 before authentication, while headers from untrusted peers remain ignored. Origin rejection logs now redact hostnames and credentials and include scheme/port/host-match diagnostics.

- **Configuration guidance:** removed reusable weak credential examples and clarified secure listening, HTTPS, proxy trust, secret, token-lifetime, and upload settings. No configuration keys or default values changed.

## [v8.14.0] - 2026-12-25

- **Identity command:** new `!me` and `!id` aliases privately return the requesting user's stable Mumble identity, registration details, certificate hash, account type, and effective admin status. The admin configuration example explains how to obtain the stable ID.
- **Stable identities:** administrator, ban, and web-account ownership checks now use registered Mumble user IDs or certificate hashes instead of display names. Legacy name migration fails closed unless ownership is explicitly established, and library deletion is admin-only.
- **Web and output hardening:** web tokens are accepted only through POST/Bearer authentication, CSRF and cookie protections are enforced, credentials are redacted from logs, and untrusted Mumble HTML values are escaped.
- **Input and resource hardening:** URL bans are canonicalized and checked across playback and redirects; private-network filtering remains opt-in. Radio, artwork, playlist, callback, rescan, and Mumble protocol processing now have explicit bounds and malformed-data containment.
- **Container hardening:** Docker builds copy explicit inputs and exclude environment files, keys, certificates, and local databases from the build context.

## [v8.13.0] - 2026-12-24

- **Live broadcasts:** YouTube and Twitch live streams are detected automatically (via yt-dlp's `live_status`) and played as a continuous direct stream with auto-reconnect at the live edge, a `[LIVE]` badge in chat messages, and notifications for upcoming/ended broadcasts. Live broadcasts are never written to the cache.
- **Opt-in URL streaming:** new `[bot]` option `stream_urls` (default `False`) plays URL media while it downloads instead of waiting for the full download — direct-URL streaming with input seeking and playhead resume. `stream_urls_cache` (default `True`) additionally caches streamed VODs for instant replay, and `audio_bitrate` (default `0`) auto-detects the connected Mumble server's bitrate and selects the first audio quality above it (applies to regular downloads too).
- **Pipe fallback:** when direct-URL streaming fails (e.g. PO-token-protected YouTube formats), playback automatically falls back to piping yt-dlp's output into ffmpeg. YouTube behavior stays yt-dlp's domain — the direct-URL path can break when YouTube changes, and the pipe fallback covers that.
- **Original-language audio** is preferred over auto-dubbed tracks when selecting formats and stream URLs.
- **Windows fix:** absolute download/cache paths are resolved correctly in `solve_filepath`; downloads no longer land inside the source tree.

## [v8.12.0] - 2026-12-12

- **Security:** opt-in TLS certificate verification for the Mumble server connection. New `[server]` options `tls_verify` (`off`/`on`/`pin`), `tls_ca_bundle`, `tls_server_name` and `tls_pinned_fingerprint`. The default stays `off` (unchanged behavior) but now logs a loud warning at startup; `on` verifies the chain against the system store plus `tls_ca_bundle` and checks the hostname, `pin` requires a SHA-256 fingerprint match (self-signed servers). pymumble's `Mumble()` accepts the equivalent `verify_mode`/`server_hostname`/`cafile`/`capath`/`pinned_fingerprint` arguments.
- **Security:** directory enumeration (library scan, folder listing, tmp-cache cleanup) is anchored to pinned directories instead of walking/scanning by pathname, removing directory-replacement and junction redirects during scans.
- **Security:** tmp-cache cleanup deletes through the secured delete path (no `os.walk` + `os.remove` on pathnames) and the size-limit branch now actually brings the cache under the configured limit.
- **Security:** file deletion validates and removes the exact opened inode (POSIX: no-follow open + fstat + unlinkat with replacement detection; Windows: delete-by-handle via `SetFileInformationByHandle`), closing the validate-then-unlink race.
- **Security:** on Windows, ancestor directory pins are retained for the whole ffmpeg playback instead of being released when the media file is opened, so the pathname ffmpeg reopens cannot be redirected mid-playback.
- **Security:** a failed web upload after the file was saved now removes the stored file and rolls back the folder-label registration instead of leaving an orphaned file for the next rescan.
- **Security:** remaining unescaped values in HTML chat messages are now escaped (playlist-item titles/URLs, tag lists, regex errors) — closes the residual chat markup injection.
- **Security:** web interface hardening — unknown `auth_method` fails closed (403) with a startup warning; the access token is accepted via POST form or `Authorization: Bearer` (the token page no longer puts it in the URL); state-changing requests with a cross-origin `Origin`/`Referer` are rejected (CSRF); `X-Script-Name`/`X-Scheme`/`X-Real-IP` are only honored from `trusted_proxies` (new option, default loopback); uploads enforce `max_upload_file_size` server-side (413); web passwords move to PBKDF2-HMAC-SHA256/600k with transparent upgrade of legacy hashes.
- **Security:** radio metadata reads are capped (server-controlled `icy-metaint`), pymumble no longer logs credentials at debug level, and `.dockerignore` keeps secrets/local data out of the image build context.
- **Behavior note:** reverse proxies running on another host must be added to `webinterface trusted_proxies` for the proxy headers to take effect.

## [v8.11.0] - 2026-12-08

- The web interface HTML templates are now rendered server-side per request (Flask `render_template` with the `lang/*.json` resource bundles) instead of being pre-translated into static `web/*.<lang>.html` files at build time; the translate step and the generated files are removed.
- DRM-protected URL error message and complete i18n coverage (#113).

## [v8.10.0] - 2026-12-05

- New `!list` (alias `!ls`) chat command showing available folders and files in two sections with continuous numbering, so `!sl` works on both.
- `!listfile` gains aliases `!lf` and `!lsf`. `!listfolder` is renamed to `!listdir` (aliases `!ld`, `!lsd`); `!listfolder` keeps working as an alias.
- `!listdir` and `!list` populate the `!sl` shortlist: selecting a folder adds all indexed music beneath it, like `!file <folder>`.
- `!listdir` collapses chains where a folder's only content is a single subfolder (e.g. `Marty Robbins` shows as `Marty Robbins/Gunfighter Ballads And Trail Songs  Vols. 1 & 2`), and subfolders are always displayed as `parent/subfolder`.
- New `!next` alias for `!skip`.
- **Behavior change:** the optional `[pattern]` of `!list`, `!listdir`, `!listfile` and `!filematch` is matched as a literal case-sensitive substring by default. To allow regular expressions (e.g. `!listdir ^Jazz`), set `allow_user_regex = True` in the `[bot]` section of `configuration.ini`. User-supplied patterns are limited to 512 characters and matched with a 5-second timeout to prevent denial of service.
- Security hardening: file titles, paths, tags, URLs, usernames and user parameters are HTML-escaped in all bot chat output; the web playlist renders artist/path via text content instead of `innerHTML`; web/API inputs (URLs, indexes, volumes, ranges, actions) are validated with 400 responses instead of unhandled 500s.
- Fix `MumbleBot.myself` property infinite recursion that crashed startup.
- Dependency updates (httpx, idna, opuslib-next, pycryptodome, ty, regex added for match timeouts).

## [v8.9.12] - 2026-11-24

- Dependency updates (certifi 2026.11.20, yt-dlp 2026.11.23, pycryptodome 4.6.0, charset-normalizer, packaging, ty).

## [v8.9.11] - 2026-11-07

- Dependency updates (pycryptodome, pip).

## [v8.9.10] - 2026-11-07

- New `!listfolder` chat command for safe folder discovery in the music library (#102).
- Dependency updates.

## [v8.9.9] - 2026-11-01

- **Security / behavior change:** local media access is restricted to the configured storage roots; path traversal, absolute-path library entries, symlinks, Windows junctions/reparse points and hard links are rejected (#99).
- Secured file handles for library scanning, playback, downloads, ZIP export and deletion; uploads are created exclusively and partial writes are cleaned up.
- Uploads are stored under generated filenames, with separate user-facing display titles and app-managed folder labels.
- `!play`/`!list` commands now search library titles instead of filenames or paths; duplicate titles produce a shortlist. Empty folders are retained after deleting music.
- DOM text-rendering fixes, restricted workflow permissions, explicit TLS 1.2 minimum; dependency refresh.
- Upgrade note: regular files inside the music folder keep their filenames and IDs; linked/absolute-path entries are rejected and the library should be rescanned after upgrading.

## [v8.9.8] - 2026-10-29

- Fix straightforward code-scanning findings; follow-ups documented.
- Add `SECURITY.md` with the security policy.

## [v8.9.7] - 2026-10-29

- Update yt-dlp (2026.10.26) to address a brotli vulnerability.
- Dependency updates (certifi, pycryptodome, CI actions).

## [v8.9.6] - 2026-10-22

- **Security update:** refresh certificate trust after the eMudhra intermediate-key compromise; requires certifi >= 2026.10.19 and a refreshed container OS CA bundle (#92).
- Update yt-dlp to 2026.10.21, Deno to 2.9.8, uv to 0.13.4, bundled pip to 26.2.2.
- Recreate running containers with the rebuilt image to pick up the corrected CA bundle.

## [v8.9.5] - 2026-10-21

- **Security update:** certifi 2026.7.22 to 2026.10.19 addressing GHSA-6q48-6c7w-9gw2 (compromised emSign root CA); update certifi and recreate containers (#91).
- Pillow 12.3.0 to 13.0.0, PyCryptodome 3.24.1 to 4.0.1.

## [v8.9.4] - 2026-10-14

- Upgrade to Python 3.15 (#88).
- Dependency updates (protobuf, urllib3).

## [v8.9.3] - 2026-08-27

- Add included/excluded checkbox icons to the library source filter buttons in the web interface (#81).
- Dependency updates.

## [v8.9.1] - 2026-08-02

- Dependency updates.

## [v8.9.0] - 2026-07-08

- **Security:** web interface authentication tokens upgraded to SHA-256 hashes (#72).
- Dependency updates (yt-dlp, mutagen, opuslib-next, pillow, CI actions).

## [v8.8.4] - 2026-06-12

- Fix CSS overrides in the web interface (#69).

## [v8.8.3] - 2026-06-11

- Publish Docker images to GHCR in addition to Docker Hub; fix manifest annotations.
- Dependency updates (yt-dlp, CI actions).

## [v8.8.2] - 2026-06-05

- Dark-mode body background in the web interface (#60).
- Docker multi-platform (amd64/arm64) support (#62).
- Dependency updates.

## [v8.8.1] - 2026-05-28

- Fix duplicated library pagination in the web interface.
- Dependency updates.

## [v8.8.0] - 2026-05-21

- Update protobuf / Mumble protocol definitions (#59).
- Simplify web interface dependencies (#57).

## [v8.7.5] - 2026-05-19

- Show the bot version in the web interface (#56).
- Type hints across pymumble and the bot; clean imports and other Python 3.14 improvements (#54, #55).
- CI actions updated for Node.js 24 compatibility; dependency updates.

## [v8.7.4] - 2026-05-14

- Dependency upgrades.

## [v8.7.3] - 2026-03-28

- Dependency bumps (tag on the same commit as v8.7.2).

## [v8.7.2] - 2026-03-28

- Fix import map relative paths in the web interface; restore image files lost in the src/ move.

## [v8.7.1] - 2026-03-27

- Fix the Docker container trying to build at runtime and failing.

## [v8.7.0] - 2026-03-27

- **Behavior change:** the bot now checks its permissions in the current channel before playing (#39).
- CI generates release packages (wheel/sdist) attached to GitHub releases (#40).

## [v8.6.1] - 2026-03-26

- Type hints across the codebase (#35); unit test suite added (#38).

## [v8.6.0] - 2026-03-21

- Remove the NPM build step: web assets are pre-built and templates are translated in Python, no Node.js required (#34).

## [v8.5.1] - 2026-03-21

- Fix relative project paths after the v8.5.0 layout reorg (#30); explicit JSON encoding in the translation template (#33).
- Dependency updates.

## [v8.5.0] - 2026-03-02

- Internal refactor: remove global state from `variables.py` via dependency injection; move all Python code under `src/`; typed media item constructors (#26).

## [v8.4.3] - 2026-03-02

- Docker PR check workflow (#25); dependency updates.

## [v8.4.2] - 2026-02-11

- Dependency upgrades.

## [v8.4.1] - 2026-02-07

- Fix web interface build copy paths and update Deno; enable podman builds (#19).
- Dependency updates.

## [v8.4.0] - 2026-01-30

- **Behavior change:** the web interface is reintroduced with an updated build process (Bootstrap 4 to 5, jQuery 3 to 4, Popper 1 to 2, Node 24) (#14).
- Dependency updates.

## [v8.3.4] - 2025-12-04

- Dependency updates (protobuf bump with regenerated `mumble_pb2.py`); Dependabot configuration.

## [v8.3.3] - 2025-11-26

- New `main.py` entry point with environment-variable based argument parsing; no separate entrypoint script (#7).

## [v8.3.2] - 2025-11-16

- Run the Docker container as a non-root user (#6).

## [v8.3.1] - 2025-11-16

- Fix the entrypoint command for uv (#5).

## [v8.3.0] - 2025-11-16

- Switch dependency management to uv (#4); Docker base back to Debian (Alpine was complicated with Deno).

## [v8.2.0] - 2025-11-12

- Add Deno to the image to satisfy new yt-dlp requirements (#3); scheduled builds also publish `latest`.

## [v8.1.0] - 2025-10-28

- Upgrade to Python 3.14 (#2); add a CI release trigger.

## [8.0.0] - 2025-10-27

- First release since the fork.
- **Behavior change:** the web interface and the self-update command/script are removed.
- pymumble is integrated into the repository instead of being an external module (opuslib replaced by opuslib-next).
- Docker image moved to Alpine; Docker image CI build added; default SSL certificates included.
