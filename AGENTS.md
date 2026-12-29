# AGENTS.md

This file provides guidance to coding agents working in this repository.

If `.agents/local.md` exists, read it for additional machine-local instructions. Keep machine-specific paths and settings in that ignored file, not in tracked documentation.

## Project Overview

Botamusique is a Mumble (VoIP) music bot written in Python 3.14+. It connects to a Mumble server, plays audio (local files, YouTube/SoundCloud URLs via yt-dlp, radio streams), and offers a Flask-based web remote control interface. This is a personal fork of the upstream azlux/botamusique project.

## Wiki maintenance

Keep the [GitHub wiki](https://github.com/algielen/botamusique/wiki) up to date alongside changes to user-facing behavior, commands, configuration, installation, authentication, and security restrictions. The wiki is a separate Git repository: `https://github.com/algielen/botamusique.wiki.git`.

Review the relevant pages against the implementation and update examples, command names, defaults, and upgrade guidance in the same task. When a command is added, check whether existing documented abbreviations become ambiguous. Clearly distinguish unreleased behavior from functionality available in published releases. Keep detailed operational guidance in the wiki and the README focused on getting started.

Use an existing wiki checkout when available; machine-specific checkout locations belong only in local, ignored instructions. Check wiki links, code fences, and diffs after editing. Report changes in both repositories, and do not commit or push wiki changes unless requested.

## Commands

### Python Environment (uv)

This project uses [uv](https://docs.astral.sh/uv/) for dependency management.

```bash
# Install/sync dependencies
uv sync

# Install dev dependencies
uv sync --dev

# Run the bot
uv run botamusique --config configuration.ini

# Run tests
uv run pytest tests/

# Run a specific test
uv run pytest tests/test_crypto.py

```

### End-to-end tests (local only, not in CI)

`tests/e2e/` starts real infrastructure around the working-tree code: a murmur
server in a `wslc` container (ephemeral loopback port), the bot as a subprocess
(`python -m botamusique.main` with `PYTHONPATH=src`, so the working tree is
tested, not a stale installed wheel), and a pymumble client that registers
itself on the server with a generated certificate. Scenarios cover: bot
connect/channel join, chat commands with responses, audio received by a client
(frame count + signal strength, silence after `!stop`), the `!web` token flow
with real HTTP login + REST reads, cross-checks between Mumble-side and web-side
state, and playlist persistence across a bot restart (via the admin `!kill`
command, which runs the clean exit path that saves the playlist).

```bash
BAM_E2E=1 uv run pytest tests/e2e -v
```

Requirements: `wslc` on PATH (the `mumblevoip/mumble-server:latest` image is
pulled on first run). Takes ~40-60 s. Without `BAM_E2E=1` the module skips, so
plain `uv run pytest tests/` and CI are unaffected. Notes encoded in the
harness (`tests/e2e/e2e_harness.py`):

- The pymumble client must call `set_receive_sound(True)` **before** `start()`
  (sound queues are built per user at construction time).
- murmur only accepts self-registration from clients presenting a certificate,
  and the bot's `!web` flow requires a registered identity — the fixture
  generates a cert and self-registers (user_id 1 on a fresh server, which the
  generated config uses as `admin = id:1`).
- The container raises murmur's per-user rate limits (`messageburst`,
  `messagelimit`, `bandwidth`): at murmur's defaults the server silently
  ignores a user's packets for some time once hit, which drops the bot's
  command responses in bursts or right after startup. The defaults apply to
  real deployments too. `E2EUser.warm_up()` additionally probes with `!version`
  until responses flow and leaves a clean message queue.
- After `!stop`, adding a file does not auto-resume playback; tests use
  `!play 1` to start playback deterministically.
- Large bot responses (e.g. `!help`, ~4 KB) can arrive with a multi-second
  delay; tests use short-response commands.

### Web Frontend (Python)

Build assets in one step. No Node.js required.

```bash
uv run --group build scripts/build.py
```

This downloads the two pre-built Bootswatch themes directly to `src/botamusique/static/css/{main,dark}.css`. The HTML templates are rendered server-side at request time (Flask `render_template` with the `tr` Jinja global bound to `tr_web`), so they need no build step. The custom stylesheet, JS modules, and images live directly in `src/botamusique/static/` and are tracked in git — there is no compilation or copy step for them.

The theme download is cached in `tmp/vendor/build_cache.json` (keyed by URL). `uv build --clear` only clears the `dist/` output directory, not this cache; pass `--no-cache` to force a fresh re-download: `uv run --group build scripts/build.py --no-cache`.

**Frontend source layout:**
- `src/botamusique/static/css/{main,dark}.css` — raw Bootswatch themes (flatly/darkly), downloaded by the build; swapped at runtime by the JS theme switcher (`#pagestyle` link)
- `src/botamusique/static/css/custom.css` — custom CSS (uses native CSS nesting), loaded as a constant second `<link>` after the theme so it layers on top; tracked in git, edit in place
- `src/botamusique/web/templates/*.template.html` — Jinja2 template sources, rendered server-side with `{{ tr('key') }}` lookups into `src/botamusique/lang/<lang>.json` (tracked in git)
- `src/botamusique/static/js/` — JS source modules (tracked in git, edit in place)
- `src/botamusique/static/image/` — image assets (tracked in git, edit in place)
- `tmp/vendor/build_cache.json` — URL-based download cache (gitignored)

**Frontend stack:** The web UI is intentionally dependency-light. Bootstrap CSS (Bootswatch themes) is the only external dependency — everything else is vanilla browser APIs:
- `fetch()` + `URLSearchParams` for all server communication
- Native DOM APIs (`querySelector`, `classList`, `addEventListener`)
- Native `<dialog>` elements for modals
- CSS absolute positioning for the volume popover (no Popper.js)
- An SVG sprite (`src/botamusique/static/image/icons.svg`) for all icons (no Font Awesome)
- Bootstrap CSS-only for Toast visibility, dropdown open/close handled in JS

When adding icons, add a `<symbol>` to `src/botamusique/static/image/icons.svg` and reference it with `<svg class="svg-icon"><use href="static/image/icons.svg#icon-NAME"/></svg>`. When adding modals, use native `<dialog>` + `.showModal()` / `.close()` rather than Bootstrap modal markup.

### Running CI workflows locally (act)

The GitHub Actions workflows in `.github/workflows/` can be run locally with [`act`](https://github.com/nektos/act) (requires Docker). An `.actrc` in the repo root maps the GitHub-hosted runner labels (`ubuntu-latest`, `ubuntu-24.04-arm`) to a local container image.

```bash
# Run the PR-check workflow (test + Docker build), amd64 leg only
act pull_request -W .github/workflows/docker-pr-check.yml -j build --matrix platform:linux/amd64

# List jobs without running them
act pull_request -W .github/workflows/docker-pr-check.yml --list
```

Caveats:
- **arm64 leg**: building `linux/arm64` on an amd64 host needs QEMU/binfmt emulation. Drop the `--matrix` flag to run both legs; if arm fails, run `docker run --privileged --rm tonistiigi/binfmt --install arm64` first. `act` cannot reproduce the native `ubuntu-24.04-arm` runner.
- **`docker-image.yml`**: `act` can run its `test` and matrix `build` jobs, but the `merge` job's `docker buildx imagetools create` pushes to a real registry, so it can't be meaningfully validated locally without a throwaway registry.

### Building/running the Docker image without Docker Desktop (wslc)

On Windows, [`wslc`](https://github.com/MicrosoftDocs/wsl/blob/main/WSL/wsl-container.md) (ships built-in with WSL) can build and run this project's `Dockerfile` without Docker Desktop running. It exposes a Docker-CLI-like surface (`wslc build`, `wslc run`, `wslc exec`, `wslc images`, `wslc list -a`, etc.) backed by a WSL-hosted container runtime.

Two scripts at the repo root wrap the equivalent `docker build` / `docker run` invocations:

```powershell
# Build the image (wires GIT_COMMIT from git rev-parse --short HEAD)
./wslc-build.ps1
./wslc-build.ps1 -Tag botamusique:dev

# Run it (mounts configuration.ini, music_folder/, and data/ for persistent DBs; publishes the web port)
./wslc-run.ps1
./wslc-run.ps1 -Detach -WebPort 8080
```

Caveats:
- **No `wslc compose`** yet — `wslc --help` has no `compose` subcommand, so multi-container orchestration still needs Docker Desktop or manual `wslc run` scripting.
- Build log output interleaves both Dockerfile stages' lines under `[python-builder]` / `[stage-1]` prefixes — noisier than BuildKit's grouped output, but carries the same information.

### Code scanning (CodeQL)

`.github/workflows/codeql.yml` runs CodeQL (advanced setup) on PRs/pushes to master and feeds the SARIF to `advanced-security/dismiss-alerts`, so in-code suppression comments are honored automatically. Disable "Default setup" in Settings → Code scanning so the two don't both run. The `CodeQL` PR check fails while any alert is open on the branch.

- **Real alert**: fix it in code. Do not dismiss real findings.
- **False positive**: add a canonical suppression comment — on its own line directly above the flagged sink, bare form `# codeql[py/path-injection]` (no trailing text, not same-line) — and push; `dismiss-alerts` closes the alert on the next run. If it doesn't (e.g. the workflow is disabled), fall back to dismissing via API with a justification:
  ```bash
  gh api -X PATCH "repos/algielen/botamusique/code-scanning/alerts/<n>" \
    -f state=dismissed -f 'dismissed_reason=false positive' -f 'dismissed_comment=<why it is a FP>'
  ```
  Allowed reasons: `false positive`, `won't fix`, `used in tests`, `mitigated`; comment max 280 chars. Verify with `gh pr checks <pr>`.
- **Inspect an alert**: `gh api repos/algielen/botamusique/code-scanning/alerts/<n>` (rule, file, line, message); SARIF of a run: `gh api repos/algielen/botamusique/code-scanning/analyses/<id> -H "Accept: application/sarif+json"`.
- **Local pre-check** instead of waiting for CI: use your agent's local security scanner if it has one (in Mistral Vibe, see the Vibe-specific instructions for the Sunfire workflow); reports under `.sunfire/runs/` are git-ignored. Run a quick scan before a PR and a deeper one after; local scans cannot confirm GitHub alert closure.

## Configuration

Copy `configuration.example.ini` to `configuration.ini` and edit it. `configuration.default.ini` is the fallback for any option not set in `configuration.ini` and serves as the schema reference. Do not change its default values unless explicitly requested; update its comments when needed to keep them aligned with the implementation. The bot validates config keys against `configuration.default.ini` on startup and will refuse to start if unknown keys are found.

## Security notes

Accepted residual risks from the 2026 security remediation (all GitHub CodeQL alerts closed; the full remediation record was removed as obsolete and lives on in git history):

- **SSRF (CWE-918)**: canonical URL bans and bot-owned redirect checks are enforced, but private-network destination blocking is **opt-in** (`url_block_private_networks = True`, with `url_allowed_networks` for trusted CIDRs) to preserve self-hosted streams. yt-dlp and ffmpeg have independent network stacks and can follow redirects or re-resolve DNS; a filtering HTTP proxy is still required for a hard egress boundary and DNS-rebinding protection. Trusted Mumble users remain the threat boundary when the option is disabled.
- **TLS certificate verification is off by default** (`tls_verify = off`, historic behavior, non-breaking); a loud warning is logged at startup. Opt-in via `[server]` options: `tls_verify = on` (system CA store plus optional `tls_ca_bundle`, hostname check with `tls_server_name` override) or `tls_verify = pin` (SHA-256 fingerprint in `tls_pinned_fingerprint`, fails closed on mismatch).
- **POSIX delete race**: a leaf renamed over between the delete-open and the unlinkat can still be unlinked instead of the validated inode; the post-unlink fstat detects this and raises instead of failing silently. Closing it fully needs a delete-by-inode primitive Linux does not offer.
- **Local filesystem races** in general require write access to the music/tmp folders; the bot runs as a single trusted user against those folders.
- **Web worker concurrency** (issue #143 and follow-up): the embedded Waitress server uses a bounded pool of 4 worker threads, preserving the concurrent-request behavior of the previous server (Flask's `app.run()` sets `threaded=True`, i.e. unbounded threads) while bounding it; the races below predate Waitress (the audio loop and the Mumble command thread already touched the playlist concurrently). Hardened since: auth bad-attempt accounting is serialized by a lock (exact counts, single ban entry); the once-per-peer proxy warning is guarded; `cache.free`/`free_and_delete` use atomic `pop`; mode switches go through `set_playlist_mode` (swap mutex spanning web workers and the `!mode` command), copy the old playlist under **its** lock, and **retire** it so a replaced playlist's in-flight validation thread stops before freeing shared cache/library state (`_check_valid` re-checks `retired` under the playlist lock); `remove()` counts duplicates inside the lock; web `post()` read-modify sequences (delete/play/insert-at-current) hold the playlist lock across the sequence. Accepted residual, all benign-or-rare: individual playlist calls are locked but multi-call sequences in the audio loop and Mumble command handlers can still interleave at call boundaries (wrappers are shared between old and new playlists, so effects are wrong-item-at-worst, not corruption); requests already in flight when an IP ban lands still complete; single unlocked reads of `current_index`/`len()` for display can be stale; bot playback flags (`is_pause`, `wait_for_ready`) are plain attributes. Serializing to one worker was rejected: it would let a slow upload or ZIP download block the whole interface, including status polling.

## Architecture

### Startup flow (`src/botamusique/main.py`)

`src/botamusique/main.py` is the entry point. It:
1. Parses CLI args and environment variables (`BAM_*` env vars provide defaults for supported CLI flags).
2. Loads and validates `configuration.ini` against `configuration.default.ini`.
3. Initializes two SQLite databases: a **settings DB** (`settings-<username>.db`) and a **music library DB** (`music.db`).
4. Loads the translation strings for the selected language from `src/botamusique/lang/<lang>.json`.
5. Creates a `MusicCache` and optionally builds the directory cache.
6. Creates the `MumbleBot` instance and registers all bot commands.
7. Optionally starts the web interface (embedded Waitress server) in a daemon thread.
8. Enters `MumbleBot.loop()`, the main audio loop.

### Bot core (`src/botamusique/mumbleBot.py`)

`MumbleBot` owns the pymumble connection and the ffmpeg subprocess. The main loop (`loop()`) reads PCM audio from ffmpeg stdout in 960-sample chunks (stereo: 1920) and feeds it into pymumble's sound output buffer. Volume is adjusted via exponential smoothing; ducking is implemented by listening to incoming sound RMS.

Audio playback lifecycle per item:
1. `validate()` — check the item is playable (file exists, URL reachable, etc.)
2. `prepare()` — download/transcode to a local file if needed
3. `launch_music()` — spawn an ffmpeg process, start reading PCM

### Commands (`src/botamusique/command.py`)

All chat commands are registered via `bot.register_command(command_name, handler_fn)` in `command.register_all_commands()`. Command names come from `configuration.ini` `[commands]` section (resolved via `constants.commands()`), so they are user-configurable. Partial prefix matching is supported unless `no_partial_match=True`.

### Media items (`src/botamusique/media/`)

Each media source is a subclass of `BaseItem` (`src/botamusique/media/item.py`):
- `FileItem` (`src/botamusique/media/file.py`) — local audio files
- `URLItem` (`src/botamusique/media/url.py`) — yt-dlp downloads
- `PlaylistURLItem` (`src/botamusique/media/url_from_playlist.py`) — items expanded from a URL playlist
- `RadioItem` (`src/botamusique/media/radio.py`) — streaming radio URLs

Items go through states: `pending → validated → yes` (or `failed`). `MusicCache` (`src/botamusique/media/cache.py`) is a dict keyed by item ID that also persists metadata to `MusicDatabase`. The cache is the single source of truth for item objects shared between the playlist, the bot loop, and the web interface.

### Playlist modes (`src/botamusique/media/playlist.py`)

`BasePlaylist` is a Python `list` subclass with a `current_index`. Concrete implementations: `OneshotPlaylist`, `RepeatPlaylist`, `RandomPlaylist`, `AutoPlaylist`. Mode can be changed at runtime; `get_playlist()` converts between modes.

### Web interface (`src/botamusique/interface.py`, `src/botamusique/web_auth.py`, `src/botamusique/web_server.py`)

A Flask app served on a daemon thread by an embedded Waitress server (issue #143; replaces the Werkzeug development server, unreleased at the time of writing). `WebInterface` (in `src/botamusique/interface.py`) is instantiated with the `MumbleBot` in `start_web_interface(addr, port, bot)` in `src/botamusique/main.py` and owns the bot reference (`self.bot`), the Flask app/blueprint, and the authenticator — no module-level mutable state. `WebInterface.create_server()` builds the Waitress server via `src/botamusique/web_server.py`: a bounded pool of `WEB_SERVER_THREADS` (4) worker threads, `clear_untrusted_proxy_headers=False` so `ReverseProxied` remains the sole forwarding-header authority, and a request-body limit derived from `max_upload_file_size`. Waitress does not log requests, so `WebAccessLogMiddleware` (same module) reproduces the Werkzeug access-log line on the `werkzeug` logger — original prefixed URI, post-`ReverseProxied` client IP, query-credential redaction via the existing filter. Real-socket characterization tests live in `tests/test_web_server.py`; re-run them when upgrading the pinned Waitress version. Routes are registered in `WebInterface._register_routes()`, wrapped with `self.auth.requires_auth(...)`; the current username is per-request state on `flask.g`, read via `web_auth.current_user()`. Authentication (password/token methods, bad-attempt counting, IP bans) lives in `WebAuthenticator` in `src/botamusique/web_auth.py`. Supports reverse-proxy deployment via `X-Script-Name` / `X-Scheme` / `X-Forwarded-Scheme` / `X-Forwarded-Proto` / `X-Real-IP` headers (`ReverseProxied` middleware). Scheme headers must contain one HTTP/HTTPS token and agree when combined; invalid or conflicting values from trusted proxies are rejected before authentication.

### Translation (`src/botamusique/constants.py`)

`tr_cli(key, **kwargs)` and `tr_web(key, **kwargs)` look up strings in `src/botamusique/lang/<lang>.json`. The JSON has two top-level sections: `"cli"` (bot chat messages) and `"web"` (web interface strings). English (`en_US`) is the fallback.

### pymumble (`src/pymumble_py3/`)

Fork of the pymumble library (https://github.com/azlux/pymumble), now fully integrated in the codebase and should be maintained. Contains the Mumble protocol implementation (protobuf, CELT/Opus audio, crypto). Tests live in `tests/`.

#### Protobuf regeneration

The Mumble protocol is defined in two `.proto` files vendored alongside the library:

- `src/pymumble_py3/Mumble.proto` — main protocol messages (source of truth: `mumble-voip/mumble` → `src/Mumble.proto`)
- `src/pymumble_py3/MumbleUDP.proto` — UDP protocol messages (source of truth: `mumble-voip/mumble` → `src/MumbleUDP.proto`)

`mumble_pb2.py` is generated from `Mumble.proto` and checked in. To regenerate it after updating either the `.proto` files or the `protobuf` dependency:

**Preferred — local `protoc` (use a version matching the `protobuf` runtime):**

```bash
protoc -I src/pymumble_py3 --python_out=src/pymumble_py3 src/pymumble_py3/Mumble.proto
```

**Fallback — `grpcio-tools` (no separate install needed):**

```bash
uv run --with grpcio-tools python -m grpc_tools.protoc \
    -I src/pymumble_py3 \
    --python_out=src/pymumble_py3 \
    src/pymumble_py3/Mumble.proto
```

`grpcio-tools` bundles its own `protoc` which may lag behind the `protobuf` runtime version — harmless, but the local binary produces a cleaner match. Verify with `uv run python -c "import src.pymumble_py3.mumble_pb2"`.

**Type stub — `mumble_pb2.pyi` (checked in, regenerate alongside the `.py`):**

Modern protobuf gencode builds message classes dynamically at import time, so static
checkers (ty) cannot see `mumble_pb2.Version` etc. — the checked-in `mumble_pb2.pyi`
stub declares them. It has no runtime effect (`.pyi` files are never imported).
Regenerate with mypy-protobuf (versions used for the checked-in stub: mypy-protobuf
5.1.0, grpcio-tools 1.86.1):

```bash
uv run --no-sync --with mypy-protobuf --with grpcio-tools python -m grpc_tools.protoc \
    -I src/pymumble_py3 \
    --mypy_out=src/pymumble_py3 \
    src/pymumble_py3/Mumble.proto
# protoc names the output after the .proto file; the checked-in module was renamed
# to lowercase, so rename the stub to match:
mv src/pymumble_py3/Mumble_pb2.pyi src/pymumble_py3/mumble_pb2.pyi
```

The generated stub targets protobuf's own (unshipped-here) stubs and needs two patches
because the installed `protobuf` wheel ships no `.pyi`/`py.typed` and its runtime class
is public `EnumTypeWrapper`, not the private `_EnumTypeWrapper` the generator references:

```bash
cd src/pymumble_py3
# 1. drop the unresolvable enum-wrapper base (keep the metaclass base)
sed -i -E 's/_enum_type_wrapper\._EnumTypeWrapper\[[^]]*\], _builtins\.type\)/_builtins.type)/g' mumble_pb2.pyi
# 2. declare the enum lookup methods the metaclass provides at runtime
sed -i '/DESCRIPTOR: _descriptor\.EnumDescriptor/a\        def Name(self, number: _builtins.int) -> _builtins.str: ...\n        def Value(self, name: _builtins.str) -> _typing.Any: ...' mumble_pb2.pyi
# 3. remove the now-unused import
sed -i '/^from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper$/d' mumble_pb2.pyi
```

Verify with `uv run ty check` (the `mumble_pb2` missing-attribute diagnostics must stay
gone) and `uv run pytest tests/`.

## Key Conventions

- **State ownership**: `MumbleBot` is the central owner of runtime state (`config`, `db`, `music_db`, `cache`, `playlist`, `music_folder`). Runtime dependencies are passed explicitly; the web module is a `WebInterface` instance holding its bot reference, and the command module also maintains some module-level state.
- **Config reading**: `bot.config.get(section, key)` / `bot.config.getboolean(...)`. The settings DB (`bot.db`) overrides config for user-changeable runtime settings (volume, ducking thresholds, etc.).
- **`MusicCache` as item factory**: Construct items via `cache.get_item(type=..., ...)` or `cache.get_cached_wrapper_from_scrap(...)` rather than directly calling item constructors, so the cache stays consistent.
- **Playlist / bot wiring**: `BasePlaylist` is created before `MumbleBot` with `send_channel_msg=None`, then wired after: `playlist.send_channel_msg = bot.send_channel_msg`.
- **Thread safety**: The main audio loop runs on the main thread. Downloads run in daemon threads. The playlist uses `playlist_lock` (RLock) for concurrent access. The web interface is served by the embedded Waitress server in its own daemon thread (WebThread) with a bounded pool of 4 worker threads (`WEB_SERVER_THREADS` in `web_server.py`) and accesses shared state without locking — concurrency between web requests predates Waitress (Flask's `app.run()` is threaded by default); the known races are listed under Security notes.
