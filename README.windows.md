# AskRex Assistant Windows Quickstart

Try a local model in **Chat** on Windows 10 or 11, then add voice when you're ready. This guide runs the Electron desktop app from source. A signed public Windows installer is still pending.

## Prerequisites

- Git, Python 3.11 with the `py` launcher, and Node.js with npm. The desktop tests use Node.js 24.
- One running local server with a chat model. Choose [LM Studio](https://lmstudio.ai/) or [Ollama](https://ollama.com/).
- For voice, a microphone, speakers, FFmpeg on `PATH` and space for speech models. An NVIDIA GPU is optional.

## Install

Open PowerShell in a folder where you want a fresh checkout. If you already have a checkout, start at the repository root and skip the first two commands.

```powershell
git clone https://github.com/Blueibear/AskRex-Assistant.git
Set-Location AskRex-Assistant

py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools wheel
python -m pip install .

if (!(Test-Path .\config\rex_config.json)) {
    Copy-Item .\config\rex_config.example.json .\config\rex_config.json
}
if (!(Test-Path .\.env)) {
    Copy-Item .\.env.example .\.env
}
```

**Ollama only.** Install the Python client in this same environment. The Ollama server and its models are separate.

```powershell
python -m pip install "ollama>=0.4.0"
```

## Configure

Before opening AskRex, start the local server and make a chat model available. Leave the server running.

| Provider | Check before launch |
| --- | --- |
| LM Studio | Check the server address, usually `http://127.0.0.1:1234/v1`, and the exact model ID. |
| Ollama | Run `ollama list` to identify an installed chat model. The default local server is `http://localhost:11434`. |

## Run

Run these commands from the repository root. Keep PowerShell open while the desktop app is running.

```powershell
Set-Location gui
npm.cmd ci
npm.cmd run dev
```

## First reply

1. Create your local account if the setup wizard opens. On the **AI** step, choose **LM Studio (OpenAI-compatible)** or **Ollama (custom URL)**. For LM Studio, enter the server address, click **Discover LM Studio Models** and select your loaded model.
2. For a text test, choose **pyttsx3 (offline system voice)** and leave **Enable background voice** off. Pick a listed wake word such as **Hey Jarvis** and enter a room name when prompted. Select **Do this later** for Home Assistant, then **Continue without voice** on the verification screen. Open the dashboard and defer optional extensions.
3. In **Settings > AI**, confirm your provider and model using the table below. If you already completed setup, start here.
4. Open **Chat** and ask **What is 7 plus 5?** Look for a reply of **12**. To confirm which server handled the request, check its local activity log. Speech input and output are separate tests.

| Provider | Settings > AI |
| --- | --- |
| LM Studio | Select **OpenAI**, fill in **OpenAI-compatible Base URL (LM Studio)** with the local server address, then **Discover LM Studio Models** and select your model. A blank URL selects the OpenAI service. |
| Ollama | Select **Ollama (local)**, confirm **Ollama Base URL**, click **Discover Models** and choose the installed tag shown by `ollama list`. |

If the list is empty, verify the server address and loaded model. For diagnostics, open a second PowerShell window at the repository root and run `.\.venv\Scripts\python.exe -m rex doctor`. See [troubleshooting](docs/troubleshooting.md) if the app still cannot connect.

## Add voice

Stop the desktop development process before changing dependencies. From the repository root with `.venv` active, choose **one** profile.

**CPU**

```powershell
python -m pip install -r requirements-cpu.txt
```

**NVIDIA with a CUDA 13.2-compatible driver**

```powershell
python -m pip install -r requirements-gpu.txt
python -c "import torch; print(torch.__version__, torch.cuda.is_available())"
```

Check `ffmpeg -version` and `python -m rex doctor`. Restart the desktop app from `gui` with `npm.cmd run dev`, select your microphone and speakers, then open **Voice** and try **Hold to Talk** with the same question. Listen for the reply. [Wake-word mode](docs/usage.md#voice-mode) is a separate beta feature. A custom "Rex" wake phrase requires a compatible model or embedding.

## Developer tools

Run each example from the repository root with `.venv` active. For a new PowerShell session, run `.\.venv\Scripts\Activate.ps1` first.

| Task | Command |
| --- | --- |
| Inspect configuration | `rex-config show` |
| Check dependencies and settings | `python -m rex doctor` |
| Text chat in PowerShell | `python -m rex` |
| Source voice loop with manual activation | `python rex_loop.py` |
| Experimental Flask API and dashboard | `rex-gui` |

Electron runs independently of the Flask dashboard. The old Tkinter launchers are archived.

### Build and preview Electron

```powershell
Set-Location gui
npm.cmd run typecheck
npm.cmd run build
npm.cmd run preview
```

### Optional services

The TTS API reads `REX_SPEAK_API_KEY` and listens on `http://127.0.0.1:5005` by default. It accepts `X-API-Key` or `Authorization: Bearer <key>`. Start it with `rex-speak-api` after configuring the key.

The [experimental OpenClaw tool server](docs/openclaw-migration-status.md) is off by default. It requires explicit configuration and `REX_TOOL_API_KEY`. The `rex-tool-server` command uses `http://127.0.0.1:18790` by default.

## Notes

- Use `config\rex_config.json` for runtime settings and the credential vault or a private `.env` for secrets. Keep API keys, personal data and transcripts out of issue reports.
- Review the [runtime data locations](RUNNING.md#runtime-data-locations) before moving or upgrading an existing installation.
- `simpleaudio` is optional on Windows because it has known build issues. `speexdsp_ns` is optional.
- Web search requires credentials for Brave or SerpAPI. DuckDuckGo fallback behavior depends on the plugin path.

## Tests

```powershell
python -m pip install -e ".[dev,test]"
pytest

Set-Location gui
npm.cmd run typecheck
npm.cmd run build
```
