# Working on the Windows desktop build

`CONTRIBUTING.md` names macOS and Linux as the supported development
platforms, and that still holds for the test suite: a handful of tests assume
POSIX (`chmod` mode bits, `$VAR` expansion in the shell, `/`-separated paths)
and fail on native Windows *on a clean checkout*, so always compare against a
baseline before treating a red test as your regression.

What follows is the loop for the one thing that is Windows-specific: the
packaged desktop app in `web/electron/dist/win-unpacked`.

## Why a source edit doesn't show up

The desktop backend is frozen by PyInstaller. `FamiliarStudioBackend.exe`
carries a snapshot of `omnigent/**` taken at build time, so editing the source
tree changes nothing about the running app until that executable is rebuilt.
The same is true of the web UI: the server serves
`omnigent/server/static/web-ui`, which `vite build` writes and PyInstaller then
collects into the executable.

That is a packaging fact, not a "release" one — it applies to a one-character
change as much as to a version bump.

## Fast loop: run from source, skip PyInstaller entirely

When Electron is *not* packaged it does not start a backend of its own; it
connects to a server URL. So run the server straight from the checkout and
point the shell at it. A Python edit then costs a server restart, not a build.

```bash
uv sync --group test   # once; set UV_PROJECT_ENVIRONMENT to pick the venv
```

```bash
uv run --project C:\FamiliarStudio-build --no-sync omnigent server --host 127.0.0.1 --port 16799 --database-uri "sqlite:///C:/Users/user/AppData/Local/Temp/fs-dev.db" --artifact-location "C:\Users\user\AppData\Local\Temp\fs-dev-artifacts" --no-open
```

Use a **separate database and artifact directory** from the installed app, as
above. Both processes opening the same SQLite file is asking for lock
contention and confused session state.

Then either open `http://127.0.0.1:16799` in a browser, or run the Electron
shell and point it at that URL:

```bash
pnpm --filter familiar-studio-desktop-electron run dev
```

For frontend work, `vite` serves the UI with hot reload and proxies the API to
whatever `OMNIGENT_URL` names:

```bash
OMNIGENT_URL=http://127.0.0.1:16799 pnpm --dir web run dev
```

Without hot reload, `pnpm --dir web run build` writes the bundle the server
already serves, so a browser refresh is enough.

## Slow loop: refresh the installed app

Do this when you want the change to live in the app your shortcut opens.
Close Familiar Studio first — the executable is replaced in place.

```bash
pnpm --dir web run build
```

```bash
uv run --project C:\FamiliarStudio-build --with pyinstaller python -m PyInstaller --noconfirm --clean --onedir --name FamiliarStudioBackend --distpath C:\FamiliarStudio-build\web\electron\backend-dist --workpath C:\FamiliarStudio-build\web\electron\backend-build --specpath C:\FamiliarStudio-build\web\electron\backend-build --collect-all omnigent C:\FamiliarStudio-build\scripts\desktop_backend_entry.py
```

Set `UV_PROJECT_ENVIRONMENT` to `...\.venv-win-electron` for that command, so
the build environment stays separate from the test one. Then mirror the result
into the unpacked app:

```bash
robocopy C:\FamiliarStudio-build\web\electron\backend-dist\FamiliarStudioBackend C:\FamiliarStudio-build\web\electron\dist\win-unpacked\resources\backend\FamiliarStudioBackend /MIR
```

`robocopy` exit codes below 8 mean success, not failure.

`pnpm --filter familiar-studio-desktop-electron run build:win` does all of this *and* produces an
NSIS installer. That is the right command for a version you intend to install
and stop rebuilding; it is a slower way to test a one-line change.

### One-shot build script

`scripts/desktop_release_build.ps1` encodes the slow loop above plus the
failure each step has already caused once: it refuses to run while the app
listens on 16767 (the robocopy mirror dies with EBUSY otherwise), regenerates
`omnigent/_build_info.py` with the build venv's python *before* building (a
stale stamp once shipped inside a fresh build), verifies the frozen
artifact's stamp against HEAD, and prints a BUILD-LEDGER row skeleton.
pnpm resolves through corepack when no shim is on PATH. Run it from
PowerShell with the native PATH:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\desktop_release_build.ps1
```

`-IncludeInstaller` switches to the electron-builder NSIS path. The script
never launches the app; the launch-token `/v1/info` smoke stays manual.

### Checking the rebuild actually took

`--collect-all omnigent` copies the package source into
`backend-dist/FamiliarStudioBackend/_internal/omnigent/`, so the fastest
confirmation that a build picked up an edit is to grep that copy for a string
your change introduced.

## Launch the packaged app from the shortcut only

The packaged backend inherits the environment of whatever launched the app.
From the shortcut it gets Explorer's snapshot; from an agent shell (a coding
agent's bash or PowerShell) it gets *that shell's* environment, and harness
auth quietly diverges: on 2026-09-04 a backend started this way ran codex
turns that hit `api.openai.com` with no bearer token (401), while the same
build launched from the shortcut worked minutes earlier. Restart the app via
the shortcut, or hand the restart to the user; never restart it from an
agent session.

## Where the approval prompts actually come from

Not the policy layer. `blast_radius` asks about a deliberately short list — `gh
pr merge` / `release` / `repo delete`, and infra `apply` / `deploy` / `destroy`
— plus a floor for `sudo` and commands it cannot parse. Pushes are gated only
when `gate_pushes` is true, and the orchestrator bundles set it false. The
server config carries no `policies:` block at all, so a built-in agent is not
policy-gated in the first place.

The prompts come from the harness CLIs themselves, and each is configured
separately:

- `claude-native` — `permission_mode: auto` in the sub-agent spec; its tool
  calls are gated by Omnigent's policy hook instead.
- `codex-native` — `yolo: true`, which the server turns into
  `--dangerously-bypass-approvals-and-sandbox`. Also hook-gated.
- `kiro-native` — asks for **every** read, including each `grep`, and nothing
  in the sub-agent spec can change that: a spec cannot pass CLI arguments to a
  native harness. Configure Kiro itself instead — an agent definition in
  `~/.kiro/agents/<name>.json` whose `allowedTools` lists the read-side tools
  (`read`, `grep`, `glob`, …), made default with
  `kiro-cli settings chat.defaultAgent <name>`. `write` and `shell` stay out of
  `allowedTools`, so the dangerous half still asks.
- `antigravity-native` — asks on purpose: its in-terminal approvals are
  mirrored into the web UI as cards.
- `grok` — talks ACP with fixed arguments, so its `--always-approve` never
  reaches it.

Kiro's approval mirror (`omnigent/kiro_native_permissions.py`) surfaces one
prompt at a time: while an earlier request is pending, later ones are skipped
rather than queued. Worth knowing before concluding that a request "vanished".

## Harnesses that cannot run here

Windows has no tmux, so the terminal-backed harnesses (`claude-native`,
`codex-native`, `opencode-native`, and the rest of the `*-native` family)
cannot run on a Windows host at all — `omnigent.inner.terminal` drives a
private tmux server for multiplexing, persistence, scrollback and control-mode
streaming, none of which ConPTY supplies. Readiness reports them as
`unsupported-platform` and the picker greys them out; see
`native_terminals_supported()` in `omnigent/_platform.py`.

The SDK-backed harnesses (`claude-sdk`, `openai-agents`, `codex`, …) run fine.
To use a native one, give the server a Linux host.

## Running the server under WSL (native harnesses)

The cheapest way to get a Linux host is not to register one — it is to run the
**server itself** inside WSL. Its own in-process host is then Linux, so every
harness is available, native ones included.

```bash
pwsh -File scripts\wsl-server.ps1
```

The server runs in the foreground of that window: keep it open while you work,
or stop it deliberately with `-Stop`.

To make the server adopt changes you just committed:

```bash
pwsh -File scripts\wsl-server.ps1 -Stop; pwsh -File scripts\wsl-server.ps1 -Update
```

`-Update` pulls whatever branch the working tree is on into the server
checkout. Without it the checkout stays where it is — which is the point of
having a separate one, but it also means a commit you just made is not running
until you ask for it. The web bundle is refreshed on every start regardless,
because a stale bundle fails silently: the server comes up fine and serves the
previous frontend, so a rebuilt UI looks like it did nothing.

Only the packaged app needs PyInstaller. Nothing in this loop does.

Then point the app at it — **Server → New Window on Different Server…**, or
**Change Server…** — and enter `http://127.0.0.1:16777`. Note that the packaged
Windows app always *launches* on its own bundled backend (it passes that URL
explicitly, which outranks the saved server), so this is a per-launch step —
and the bundled backend keeps running beside the one you actually use.

## One backend, one shortcut

```bash
pwsh -File scriptsamiliar-studio.ps1
```

Brings the WSL server up if it is not listening, then opens the shell on it.
The shell runs **unpackaged**, which is the whole trick: `main.js` spawns a
bundled backend only under `app.isPackaged`, so unpackaged there is no second
backend to ignore. `app.setName("Familiar Studio")` runs before any userData
lookup, so it reads the same `settings.json` — and therefore the same saved
server — as the packaged app.

What you give up: auto-update and the electron-builder app identity. What you
keep: the same UI, settings and window behaviour.

Two traps this encodes, both of which produce a window that looks broken rather
than an error:

- Launch the **real** `node_modules/electron/dist/electron.exe`, not the
  `.bin/electron.cmd` shim. Under pnpm the shim resolves into the
  content-addressed store where this project's copy of the 230MB binary is not
  unpacked; it concludes Electron is missing and tries to download it at
  launch, and the app opens titled "Error".
- Wait for the server to answer before opening the shell. Otherwise the window
  lands on the setup page and reads as "the server never came up".

Why this works, and why the details are not arbitrary:

- **WSL2 forwards Windows localhost into the distro**, so `127.0.0.1:16777` on
  Windows reaches the server. The *opposite* direction does not work under the
  default NAT networking — a host process inside WSL cannot reach a server bound
  to Windows' loopback — which is what makes "register a WSL host against the
  Windows server" the expensive option: it needs `networkingMode=mirrored` in
  `.wslconfig` and a `wsl --shutdown`.
- **The server binds loopback inside the distro.** A `0.0.0.0` bind is reachable
  from the distro's network, and the server notices: it switches itself into
  accounts mode and demands an admin account before it will serve. Loopback
  keeps it single-user and unexposed, and the port forward still works.
- **Port 16777, not 16767.** The packaged app always starts its own bundled
  backend on 16767 and cannot be told not to, so the two coexist rather than
  fight over a port.
- **A separate database.** The WSL server keeps its own
  `~/.familiar-studio/chat.db`, so its session list starts empty. That is the
  honest arrangement: sessions carry workspace paths, and a Linux host cannot
  use `C:\...` ones.

The one-time `uv sync` the script runs installs into `~/.venvs/fs-server` —
inside the Linux filesystem, not under `/mnt/c`, where thousands of small
writes over the 9P bridge are slow.

The venv is what actually isolates the server, and it is easy to get wrong:
`uv sync` installs the project **editable**, so the venv — not the working
directory — decides which tree the server executes. A venv synced against the
working tree keeps running the working tree no matter where you `cd` before
starting the server. Sync from inside the server checkout, and confirm it with

```bash
~/.venvs/fs-server/bin/python -c "import omnigent, os; print(os.path.dirname(omnigent.__file__))"
```

The web bundle is a build artifact and gitignored, so a fresh clone has none;
the script copies the one built in the working tree. Only the Python side needs
true isolation — a broken SPA cannot take the backend down with it, while a
broken import can.

Native harnesses also need their CLI authenticated **inside the distro**
(`claude` / `codex` keep their credentials under `~` there, not on the Windows
side).
