# AskRex Assistant Installation Guide

**Trying AskRex on Windows?** Follow the [Windows quickstart](README.windows.md) to get a local reply in Chat before adding voice. The current desktop setup for public testing uses source code. A signed public Windows installer is still pending.

## Install Audiences

**Packaged Windows app.** The unsigned review build includes Python 3.11, the AskRex wheel, bridge scripts, Whisper and Torch for CPU, and FFmpeg. It runs independently of system Python, Node.js, a source checkout or a nearby `.venv`.

When background voice is enabled and the signed-in identity is resolved, the packaged app registers one per-user ONLOGON Task Scheduler entry with absolute paths to the managed `pythonw.exe` and runtime root. Its supervisor runs independently of Electron and can stay active after the window closes. The uninstaller requests a bounded shutdown and removes the startup task before deleting the runtime. Automated checks cover task creation and removal, supervisor lifecycle, and survival after GUI exit. Physical microphone, wake-word and clean reboot/sign-in testing remain release requirements under US-130.

**Developers and operators.** Use a Python 3.11 virtual environment. The `pip install .` command provides the following components.

- The `rex` Python package library
- All six console scripts (`rex`, `rex-gui`, `rex-config`, `rex-speak-api`, `rex-agent`, `rex-tool-server`)
- The IPC bridge scripts (`bridge/rex_*.py`) that Electron launches at runtime, installed to `{sys.prefix}/bridge/`
- The config example (`config/rex_config.example.json`) installed to `{sys.prefix}/config/`

Use this path for CLI text chat, the TTS API, direct Python access or a desktop development build (`npm run dev`). Voice needs additional dependencies. Building the [Windows installer](#electron-gui-setup) is a separate step.

## System Requirements

| Component | Requirement |
|---|---|
| OS | Windows 10/11, macOS, or Linux |
| Python | Python 3.11 (`>=3.11,<3.12`) for source installs, bundled in the packaged app |
| Node.js/npm | For desktop development and builds. CI uses Node.js 24. |
| Disk | Several GB if installing ML/TTS models |
| Audio | Microphone and speakers for voice mode |
| FFmpeg | Required for parts of the audio/TTS stack |
| GPU | Optional NVIDIA CUDA path via the GPU requirements files |

Python 3.12, 3.13, and 3.14 are not supported by the validated ML/TTS dependency path and are rejected by the app.

## Source / Developer Quick Start

**Windows PowerShell**

Use the [Windows source install](README.windows.md#install) and continue through [your first reply](README.windows.md#first-reply) for LM Studio or Ollama. The guide includes the virtual environment, local model setup and Electron commands.

**macOS and Linux**

From a fresh shell, clone the repository and run Electron in development mode. For Ollama, also install the [Python client](#install-options) before launching the desktop app.

```bash
git clone https://github.com/Blueibear/AskRex-Assistant.git
cd AskRex-Assistant

python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip setuptools wheel
pip install .

cp -n config/rex_config.example.json config/rex_config.json
cp -n .env.example .env

cd gui
npm ci
npm run dev
```

To check the Python install separately, run the following from the repository root with `.venv` active.

```bash
python -m rex doctor
```

## Advanced / Developer: CLI and Python Direct Mode

For developers who want the CLI or direct Python access without the Electron app:

Windows PowerShell:

```powershell
python -m rex doctor
python -m rex
```

macOS / Linux:

```bash
python -m rex doctor
python -m rex
```

This starts the interactive CLI text chat. Activate the `.venv` first (see Quick Start steps above).

## Platform Install Scripts

For a full source install, the scripts below install `.[full]`, create `.env` if missing and run `rex doctor`. Check your [configuration files](#configuration-files) afterward. Install FFmpeg separately for voice.

| OS | Script | Purpose |
|---|---|---|
| Windows | `.\install.ps1` | Reuses an active Python 3.11 environment or sets up `.venv` via `py -3.11`. If the existing `.venv` uses a different Python version, the script deletes and recreates that environment. |
| macOS/Linux | `REX_PYTHON=python3.11 bash install.sh` | Creates or refreshes `.venv` with the selected interpreter. |

Additional variants in `scripts/install/` include the following.

- `install_full.sh` for a full installation
- `install_lean.sh` for a minimal deployment
- `setup.sh` for system dependencies such as FFmpeg and eSpeak NG
- `install.py` for interactive Python setup

## Install Options

**Base install**

```bash
pip install .
```

The base includes the OpenAI-compatible client used by LM Studio, Flask, configuration and security dependencies, and lightweight text-to-speech backends. Install a speech profile below for local speech recognition.

**Ollama client**

For an Ollama server, add the Python client to the base installation. Both `requirements-cpu.txt` and the `full` extra already include it. The server and chat model run separately.

```bash
python -m pip install "ollama>=0.4.0"
```

**CPU ML/audio stack**

```bash
pip install -r requirements-cpu.txt
```

**CUDA 13.2 stack for a compatible NVIDIA driver**

```bash
pip install -r requirements-gpu.txt
```

**Editable development install**

```bash
pip install -e ".[dev,test]"
```

**Full extra from package metadata**

```bash
pip install -e ".[full]"
```

Use the split requirements files for GPU installs because CUDA PyTorch wheels require the PyTorch extra index URL, which cannot be expressed reliably as a normal optional extra.

## Configuration Files

Create any missing files from the checked-in examples. These commands preserve existing configuration.

```bash
cp -n config/rex_config.example.json config/rex_config.json
cp -n .env.example .env
```

**Windows PowerShell**

```powershell
if (!(Test-Path .\config\rex_config.json)) {
    Copy-Item .\config\rex_config.example.json .\config\rex_config.json
}
if (!(Test-Path .\.env)) {
    Copy-Item .\.env.example .\.env
}
```

Choose the appropriate location for each setting.

- `config/rex_config.json` holds non-secret runtime settings for audio, wake words, models, profiles, integrations, UI flags and tools.
- `.env` holds private API keys, tokens and shared service keys for source workflows. The desktop app can store credentials in the credential vault.
- `profiles/*.json` sets profile capabilities and runtime overrides.

### Existing runtime data

AskRex now separates shared state under `data/household/` from private state
under `data/users/<user-id>/`. Before upgrading an existing installation,
preview the migration plan:

```bash
python scripts/migrate_runtime_data.py --user <user-id>
```

After reviewing every source and destination, apply it with `--apply`. The tool
creates adjacent backups, retains the original files, is safe to rerun, and
refuses to overwrite conflicting targets.

Useful commands:

```bash
rex-config show
rex-config migrate-legacy-env --dry-run
rex-config migrate-legacy-env
```

## Startup Modes

The [surface classifications](SURFACE-CLASSIFICATION.md) describe each interface. The installer category identifies the intended distribution format. The current Windows review build remains unsigned.

| Mode | Command | Notes |
|---|---|---|
| **Electron desktop app** | Run `npm.cmd run dev` from `gui` on Windows for development | **Shippable installer; source command is development-only** |
| Text chat (CLI) | `rex` or `python -m rex` | Default interactive CLI for developers and advanced users |
| Diagnostics | `rex doctor` | Environment and dependency checks |
| Voice loop | `python rex_loop.py` | **Developer-only** - defaults to Hold-to-Talk; `--mode wake-word` is beta opt-in |
| Flask API/dashboard | `rex-gui` | Experimental developer dashboard, independent of Electron |
| TTS API | `rex-speak-api` | Requires `REX_SPEAK_API_KEY` and uses port 5005 by default |
| OpenClaw tool server | `rex-tool-server` | **Experimental** - off by default; requires explicit gateway configuration and `REX_TOOL_API_KEY` for the Rex tool-server surface |
| Windows computer agent | `rex-agent` | Optional remote PC control for advanced users |

The Tkinter launchers are archived under `archived/tkinter_gui/` and are not supported runtime paths.

Override the Python web dashboard port:

```bash
REX_GUI_PORT=9000 rex-gui
```

PowerShell:

```powershell
$env:REX_GUI_PORT=9000; rex-gui
```

## Electron GUI Setup

Start from the repository root with `.venv` active. Install the packages in the lockfile before the first launch or after a dependency change.

```powershell
Set-Location gui
npm.cmd ci
npm.cmd run dev
```

To build and preview, run the following from `gui`.

```powershell
npm.cmd run typecheck
npm.cmd run build
npm.cmd run preview
```

Build the Windows Voice installer with `npm.cmd run dist`. `predist` first constructs the managed Python 3.11 runtime, installs the AskRex wheel and pinned Voice dependencies, then builds Electron. The produced installer is currently unsigned. `scripts/verify_electron_package_contents.py` and `scripts/test_installed_electron_artifact.ps1` are the artifact-level validation paths.

For Electron-only verification harnesses, build first so `gui/dist-electron/main/index.js` matches the TypeScript sources.

## Platform Notes

Linux:

```bash
sudo apt-get update
sudo apt-get install -y ffmpeg libsndfile1 libasound2-dev portaudio19-dev python3-dev python3-venv
```

macOS:

```bash
brew install ffmpeg portaudio python@3.11
```

Windows:

- Install Python 3.11 and use `py -3.11`.
- Install FFmpeg and ensure `ffmpeg.exe` is on `PATH`.
- Native Windows is supported; WSL2 is also usable for CLI/server flows.
- `simpleaudio` is optional and disabled on Windows because it has known build issues.

## Running Tests

```bash
pip install -e ".[dev,test]"
pytest
pytest -m "not slow and not audio and not gpu"
pytest --cov=rex --cov-report=html
```

Electron checks:

```powershell
cd gui
npm.cmd run typecheck
npm.cmd run build
```

## Troubleshooting

If `python -m rex ...` rejects your interpreter, confirm the active Python:

```bash
python --version
```

On Windows, use the interpreter from the repository virtual environment to avoid accidentally testing a different Python installation.

```powershell
.\.venv\Scripts\python.exe -m rex doctor
```

Run diagnostics:

```bash
python -m rex doctor
```

Common fixes:

- Missing FFmpeg: install FFmpeg and reopen the terminal so `PATH` updates.
- Missing ML dependencies: install `requirements-cpu.txt` or the matching GPU requirements file.
- OpenAI/OpenRouter/Ollama/model failures: check `config/rex_config.json` model settings and the credential-vault status shown in Settings.
- TTS API startup failure: set `REX_SPEAK_API_KEY`.
- Tool server 401s: set `REX_TOOL_API_KEY`.

## Uninstall

For the packaged Windows app, uninstall **AskRex** from Windows Installed Apps. The artifact harness verifies uninstall removes the application files. User data is retained intentionally; delete it separately only after confirming it is no longer needed.

For a developer/operator wheel install:

```bash
pip uninstall askrex-assistant
```

Repository virtual environments and runtime-data directories are separate from the wheel uninstall. Remove only explicit paths you have reviewed and backed up; memories, profiles, transcripts, and logs may contain private user data.
