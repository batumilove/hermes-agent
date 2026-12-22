---
sidebar_position: 2
title: "Installation"
seo_title: "Install Hermes Agent: Official Guide | Nous Research"
description: "Install Hermes Agent with Linux and macOS source installers, macOS desktop bundles, Docker, or Nix"
---

# Installation

Get Hermes Agent up and running in under two minutes!

:::tip[Platform Support]
For the full platform support matrix (which OSes, distribution methods, and
platform-gated features are supported), see **[Platform Support](./platform-support.md)**.
:::

## Quick Install
### Desktop packages on macOS

Use a macOS desktop bundle built by this fork. Upstream website downloads follow
upstream's separate support policy.

- **macOS:** open the DMG, then copy `Hermes Agent.app` to Applications. The ZIP
  artifact carries the signed app used by the automatic updater.

Linux desktop users install from source and run `hermes desktop`.

:::note[Upstream Linux AppImages]
Upstream also builds Linux AppImages on canary and opt-in `--with linux` stable
releases. These are upstream distributions, separate from this fork's supported
source-install route. No upstream download page lists them yet; upstream users
can build one with `scripts/build-bundle.sh` (see the
[desktop build guide](https://github.com/NousResearch/hermes-agent/blob/main/apps/desktop/BUILDING.md)).
A local build uses `hermes-<short-sha>` and does not update itself.

- **Upstream Linux (AppImage, `x86_64` or `arm64`):** make the `.AppImage` executable
  (`chmod +x HermesBundled-*.AppImage`) and run it. Requires **Ubuntu 22.04 /
  Debian 12 (`glibc 2.35`)** or later on `x86_64` (optional CUDA/ROCm local
  inference engines require `glibc 2.38`),
  or **Ubuntu 24.04 / Debian 13 (`glibc 2.39`)** or later on `arm64`. On the
  first launch of each build from its FUSE mount, the AppImage unpacks its
  bundled `agent-payload` into
  `$XDG_DATA_HOME/hermes/bundles/<version>-<commit>-<build time>/`
  (`~/.local/share/hermes/bundles/` when `XDG_DATA_HOME` is unset), so CLI
  symlinks (`~/.local/bin/`) and the background gateway remain usable after the
  AppImage exits. An extracted AppImage makes no copy and runs the payload in
  place (see the note below). A daily canary updates the Linux in-app updater
  feeds only when both AppImages pass its install smoke. A stable release cut
  with `--with linux` moves them only after it publishes, and only when the
  stable sequencer's reconcile finds the receipt recording that both passed;
  otherwise the stable feeds stay where they were.

Upstream AppImages need FUSE (`libfuse2` / FUSE 3) or
`--appimage-extract-and-run`. That extraction is temporary and is removed when
the app quits unless `NO_CLEANUP` is set, so CLI links and the background gateway
stop working then. Older glibc systems, musl distributions and headless servers
use the [source installer](#linux--macos--wsl2).
:::

Bundled packages contain the agent, Python, supported dependencies, and prebuilt
interfaces. First launch does not build that base runtime. Provider access and
optional integrations can still require network access. See
[Bundled desktop updates](./updating.md#bundled-desktop-updates) for package
sizes and expected download versus local install/swap times.

A `Hermes-Setup` bootstrap installer is different: it downloads a source
installation and builds the desktop app. See [Hermes Desktop](../user-guide/desktop.md).

There is no separate remote-only Desktop download. To use Desktop with a Hermes
backend on another machine, install one of the packages above and connect it
from **Settings → Machines**; see
[Connecting to a remote backend](../user-guide/desktop.md#connecting-to-a-remote-backend).

:::note[Desktop bundle requirements and fork architecture support]
Upstream macOS desktop bundles require macOS 13 Ventura or later and ship for
Apple Silicon (`arm64`). In this fork, the `Hermes-Setup.dmg` bootstrap is Apple
Silicon only. Intel Macs use the source installer or a `darwin-x64` desktop
bundle built by this fork. Both architectures are supported.
:::

### Without Hermes Desktop:
For a command-line only install without Hermes Desktop, run:

#### Linux / macOS / WSL2
```bash
curl -fsSL https://raw.githubusercontent.com/batumilove/hermes-agent/main/scripts/install.sh | HERMES_REPO_URL=https://github.com/batumilove/hermes-agent.git bash -s -- --branch main --channel main
```

Native Windows and Android/Termux are unsupported. On Windows, run the Linux
installer inside WSL2. See [Platform Support](./platform-support.md).

If you want to install & run Hermes Desktop after a command-line only install, simply run
```bash
hermes desktop
```

### What the source installer does

The scripts clone the source, bootstrap uv, and delegate dependency preparation
to PM. PM provides pinned Python, Node.js, npm, pnpm, ripgrep, and FFmpeg. The source
installation selects the `all` Python extra, not every optional extra.
PM also installs the browser and computer-use tools by default: a pinned
Chromium (Chrome for Testing) that Hermes launches for local browsing, and
`cua-driver` (the computer-use driver, on macOS and glibc Linux). If a
download fails, the install still completes and prints the command to retry.
The browser driver behind `browser_exec` (browser-harness, the engine of the
Browser Use CLI) is a regular Python dependency, so every install, the Desktop
app included, already has it. Where PM has no Chromium build (musl Linux), Hermes uses a system `chromium` on `PATH` instead.
Other optional tools use their feature-specific installation paths.

The fork command above selects `main` and the `main` update channel.
Use the included `hermes update` command for subsequent source updates
(see [Updating](./updating.md)). The installer also accepts `--channel stable`
for installations following published releases.

To leave the browser tools out, pass `--skip-browser`; for the computer-use driver,
`--skip-computer-use`. Hermes remembers these choices: later installs and
`hermes update` do not add them back. Run `hermes pm install chromium` or
`hermes pm install cua-driver` to install them and undo the choice.

The scripts create a launcher and prepare the data directory. Interactive runs
also invoke setup and gateway configuration. `--non-interactive` skips stages that need input. The optional
`--include-desktop` stage builds the desktop from source.

To decide about the background gateway service up front, pass
`--install-gateway-service` / `-InstallGatewayService` or
`--no-gateway-service` / `-NoGatewayService`; both work with
`--non-interactive`. The first runs
`hermes gateway install --if-missing --start-on-login --no-start-now`: the
gateway is set to start at your next login (or with `hermes gateway start`),
but the installer does not start it. A host with no service manager (a
container, Termux) prints a warning and the install still succeeds. The second
records that you do not want the service and installs nothing.

On a terminal the scripts show one status line per step and write the output
of git, uv and the builds to `logs/install.log` under the Hermes data
directory; a failed step prints its last lines and the log path. CI (`CI` or
`GITHUB_ACTIONS` set), redirected output, `--verbose` or
`HERMES_INSTALL_VERBOSE=1` stream everything instead.

#### Install layout

| Method | Code | CLI entry point | Default user data |
|---|---|---|---|
| POSIX source script | `~/.hermes/hermes-agent/` | `~/.local/bin/hermes` wrapper | `~/.hermes/` |
| Desktop bundle | Inside the installed app package | Packaged launchers | Platform default Hermes data directory |
| Upstream Linux AppImage (reference above) | `agent-payload` unpacked on each build's first FUSE-mounted launch into `$XDG_DATA_HOME/hermes/bundles/<version>-<commit>-<build time>/` (default `~/.local/share/hermes/bundles/`); an extracted AppImage runs it in place | Symlinks in `~/.local/bin/`: `hermes` (stable), `hermes-canary` (canary), `hermes-<short-sha>` (local and other commit builds) | `~/.hermes/` |
| Docker | `/opt/hermes/` | Image entrypoint and `hermes` shim | Mounted `/opt/data/` |

`HERMES_HOME` selects user data. The POSIX script's `--dir` selects its source
checkout independently.
Running the POSIX script as root does not select an automatic FHS layout:
it uses root's home unless you provide an explicit source path.

PM's tool store and per-install Python generations have separate lifetimes.
See [Package management](../reference/package-management.md) for their locations.
Do not remove the data root to repair an application installation.

### After Installation

Reload your shell and start chatting:

```bash
source ~/.bashrc   # or: source ~/.zshrc
hermes             # Start chatting!
```

To reconfigure individual settings later, use the dedicated commands:

```bash
hermes model          # Choose your LLM provider and model
hermes tools          # Configure which tools are enabled
hermes gateway setup  # Set up messaging platforms
hermes config set     # Set individual config values
hermes config get     # Inspect individual config values
hermes setup          # Or run the full setup wizard to configure everything at once
```

:::tip[Fastest path: Nous Portal]
One subscription covers 300+ models plus the [Tool Gateway](../user-guide/features/tool-gateway.mdx) (web search, image generation, TTS, cloud browser). Skip the per-tool key juggling:

```bash
hermes setup --portal
```

That logs you in, sets Nous as your provider, and turns on the Tool Gateway in one command.
:::

:::tip[Already running Hermes on another machine?]
You don't need to rebuild your setup from scratch. Restore a full backup with `hermes import` (see [Exporting Hermes to another machine](../reference/faq.md#exporting-hermes-to-another-machine)), or bring over a single agent with `hermes profile import` (see [Moving a single agent to another machine](../reference/faq.md#moving-a-single-profile-to-another-machine)). Note that an agent export excludes credentials by design, so an export alone is not a full backup — [`hermes backup` vs `hermes profile export`](../reference/faq.md#hermes-backup-vs-hermes-profile-export) explains which to use.
:::

---

## Prerequisites

For the POSIX source script, provide Git, curl, tar, and SHA-256 utilities.
The script always downloads its verified uv pin; a uv already on your PATH is never used.

Current first-party installations run on **Python 3.14**. The broader
`>=3.11,<3.15` range in `pyproject.toml` lets older Python installations
run the updater before PM switches them to 3.14; it does not promise current
runtime support on 3.11–3.13. PM selects the managed tool versions from
`pm/lock.json`; it does not adopt arbitrary system Node versions as the
installed runtime.

The fork currently builds Pillow from a fixed Git revision for
[GHSA-rr9w-vmjp-9cg9](https://osv.dev/vulnerability/GHSA-rr9w-vmjp-9cg9).
For a source install or update, prepare a compiler and the development files
for JPEG, zlib and WebP before running the installer. Pillow can build without
WebP support, but Hermes uses it to process images.

- On Debian or Ubuntu, install `build-essential libjpeg-dev zlib1g-dev libwebp-dev` with APT.
- On macOS, install the Xcode Command Line Tools and use `brew install jpeg-turbo webp`.
  The macOS SDK provides zlib. Keep the libraries installed while using the build.

Other Linux distributions need the corresponding development packages.

Building Electron from source adds Node native-module requirements. These
build prerequisites do not apply to installing a complete desktop package.
Linux Chromium also requires system libraries supplied by the distribution.

On glibc Linux, the managed Node.js links `libatomic.so.1`, which minimal
Debian, Ubuntu and RHEL-family images do not ship. When the library is
missing, the installer and `hermes update` install the distro package
(`libatomic1` on apt and zypper, `libatomic` on dnf/yum and apk, `gcc-libs`
on pacman). They run the package manager directly as root, or as
`sudo -n` otherwise. An interactive run asks for your sudo password once,
before installing dependencies. `--non-interactive` runs never prompt. If
the install cannot run, the error names the exact command for the package
manager it found.

:::tip[Nix users]
Nix is **no longer an explicitly supported install path** (best-effort only). If you already use Nix (on NixOS, macOS, or Linux), there's a dedicated setup path with a Nix flake, declarative NixOS module, and optional container mode. See the **[Nix & NixOS Setup](./nix-setup.md)** guide.
:::

---

## Manual / Developer Installation

For a source checkout, start with the
[PM developer workflow](../reference/package-management.md#developer-workflow).
It covers activation, daily commands, dependency refresh, and current bootstrap limits.
[Development Setup](../developer-guide/contributing.md#development-setup) covers the separate test environment and checks.

---

## Non-Sudo / System Service User Installs

Run the source installer as the intended service user. Its home, tool store,
configuration, and launcher must belong to that user.

1. As an administrator, install the source-build prerequisites and any Linux
   libraries Chromium needs (only if the service will browse locally).
2. As the service user, run the regular installer:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/batumilove/hermes-agent/main/scripts/install.sh | HERMES_REPO_URL=https://github.com/batumilove/hermes-agent.git bash -s -- --branch main --channel main
   ```

3. Add the actual launcher directory to the service user's shell environment:

   ```bash
   export PATH="$HOME/.local/bin:$PATH"
   ```

4. Run `hermes doctor` from that account. Use the installed wrapper, not a
   hardcoded `venv/bin/hermes` path.
5. For a Linux user service that must survive logout, `hermes gateway install` tries non-root `loginctl enable-linger` automatically first. If your system denies non-root lingering, enable it once as an administrator:

   ```bash
   sudo loginctl enable-linger SERVICE_USER
   ```

The current source installer does not run Playwright's `--with-deps` step.
Apart from Node.js's `libatomic` (see Prerequisites), it does not install
system packages. PM manages tool binaries; the administrator supplies system
libraries. A service user without sudo gets the exact `libatomic` command to
ask an administrator to run. See
[Browser automation](../user-guide/features/browser.md) and
[Messaging Gateway](../user-guide/messaging/index.md).

---

## Troubleshooting

| Problem | Solution |
|---------|----------|
| `hermes: command not found` | Reload your shell (`source ~/.bashrc`) or check PATH |
| `API key not set` | Run `hermes model` to configure your provider, or `hermes config set OPENROUTER_API_KEY your_key` |
| Missing config after update | Run `hermes config check` then `hermes config migrate` |

For more diagnostics, run `hermes doctor` — it will tell you exactly what's missing and how to fix it.

### Symlinked home directories and external storage

Hermes supports a symlinked `HERMES_HOME` and symlinked home subdirectories,
including `hooks`, `skills`, `sessions`, and `logs`. During home initialization,
existing directory links are preserved, and permissions on linked directories
(and descendants such as `logs/curator`) are left to their owner.

If a link target is missing, inaccessible, or not a directory, initialization
stops with a storage error naming the path and link target. Hermes does **not**
replace the link or create its missing target: doing so could write data onto
the local disk while an external or NAS volume is unmounted. Check the reported
link, restore the mount or correct its target, and verify access permissions
before retrying. For a deliberately new dotfiles target, create it yourself only
after confirming the intended storage is available.

`hermes doctor` reports these failures as storage problems, not invalid YAML.
Keep your existing `config.yaml`; running `hermes setup` is not the repair for an
unavailable directory. This is a directory-availability check, not a mount monitor:
an existing directory cannot establish that the intended volume is mounted.

## Install method auto-detection

The update owner depends on the running installation, not only its data home.
Source checkouts use the managed Git update path. Desktop bundles, Docker,
and Nix packages retain their package owner's update mechanism.
`hermes doctor` reports installation provenance. See
[Updating & Uninstalling](./updating.md) before changing package-owned files.
