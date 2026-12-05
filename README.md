# AskRex Assistant

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/primary-horizontal.png">
    <source media="(prefers-color-scheme: light)" srcset="gui/src/renderer/src/assets/brand-wordmark-light.png">
    <img src="gui/src/renderer/src/assets/brand-wordmark-light.png" alt="AskRex Assistant" width="480">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/Blueibear/AskRex-Assistant/actions/workflows/ci.yml"><img src="https://github.com/Blueibear/AskRex-Assistant/actions/workflows/ci.yml/badge.svg?branch=master" alt="Continuous integration status"></a>
  <a href="INSTALL.md"><img src="https://img.shields.io/badge/python-3.11-blue" alt="Python 3.11"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-green" alt="MIT license"></a>
</p>

**A local-first desktop assistant for chatting, talking, and getting things done with tools you control.**

Use a local model with LM Studio or Ollama, or configure an optional cloud provider. AskRex combines text chat, Hold to Talk, and a Python CLI with permissions and verification for actions such as controlling Home Assistant. Windows is the primary desktop target.

## Table of Contents

- [Getting Started](#getting-started)
- [Features](#features)
- [Current Status](#current-status)
- [Capabilities & Status](#capabilities--status)
- [Requirements](#requirements)
- [Roadmap](#roadmap)
- [Development](#development)
- [Contributing](#contributing)
- [License](#license)

## Getting Started

For a first look from source, start with **text chat**. You need Python 3.11 and a configured model. The developer desktop also needs Node.js and npm. See the [installation guide](INSTALL.md) for OS-specific setup, voice and GPU dependencies, and Windows packaging.

1. **Clone** the repository.

   ```text
   git clone https://github.com/Blueibear/AskRex-Assistant.git
   cd AskRex-Assistant
   ```

2. **Install** the source runtime using PowerShell on Windows (`.\install.ps1`) or Bash on macOS/Linux (`bash install.sh`). The [installation guide](INSTALL.md) explains the available profiles.
3. **Configure a model.** With LM Studio, load a model and start the local server (default `http://localhost:1234/v1`). With Ollama, start its server and select an installed model. Choose the matching provider in AskRex.
4. **Verify** your setup and try text chat with the virtual environment active.

   ```text
   python -m rex doctor
   python -m rex
   ```

5. **Run the Electron developer desktop** from the repository root on Windows.

   ```powershell
   cd gui
   npm.cmd ci
   npm.cmd run dev
   ```

See the [Windows quickstart](README.windows.md) and [CLI quick reference](docs/QUICK_REFERENCE.md) for more paths.

> **Windows voice runtime**: The packaged Voice profile uses a managed runtime with a validated CPU audio/ML stack. Do not modify that runtime in place.
>
> **Advanced / Developer Install**: See the [advanced installation guide](docs/advanced-install.md) for source voice workflows, GPU/CUDA dependencies, and other developer installation paths.

## Features

- **Local chat.** Use a model on your computer for everyday questions. Try asking AskRex to summarize a short piece of text after connecting your model.
- **Hands-on voice.** Use Hold to Talk for a voice turn. Speech recognition, speech synthesis, and model inference can run locally when their dependencies are configured. Wake-word operation is beta.
- **Tools and automations.** Connect Home Assistant and start with a read-only request, such as checking whether a light is on. Sensitive actions require confirmation. Action results distinguish verified outcomes from attempts that could not be verified.
- **Personal workflows.** Explore timers, reminders, and memory from the supported interfaces. Email, calendar, and other integrations have different levels of support. Check the [integration status](INTEGRATIONS_STATUS.md) before configuring them.

## Current Status

AskRex is in active development. This repository contains the Python core, the Electron desktop interface, and the backend for a companion iPhone app.

| Area | What to expect |
| --- | --- |
| Windows desktop | Electron is the main user interface. Review builds use a managed Python runtime. A signed public installer and physical audio acceptance remain release gates. |
| Text and voice | Source workflows support text chat and Hold to Talk. Microphone and speaker behavior depends on the machine and audio configuration. |
| Providers and integrations | Local and optional cloud providers are configurable. Cloud and service integrations need their own credentials and live validation. See [supported and experimental integrations](INTEGRATIONS_STATUS.md). |
| iPhone companion | The gateway and companion are in development. Signed builds, pairing on a physical iPhone, and end-to-end device testing remain open. |

Electron is the current primary GUI. The `rex-gui` entry point is a developer-only Flask/API service. The legacy Tkinter launcher is archived; neither is the supported desktop experience. The [surface inventory](SURFACE-CLASSIFICATION.md) lists supported, developer-only, and legacy entry points. [Security and reporting](SECURITY.md) covers credential handling and private vulnerability disclosure.

## Capabilities & Status

This is the high-level release/status view. Surface classifications mirror [SURFACE-CLASSIFICATION.md](SURFACE-CLASSIFICATION.md); integration evidence states mirror [INTEGRATIONS_STATUS.md](INTEGRATIONS_STATUS.md). The complete UI inventory is [docs/UI_SURFACES.md](docs/UI_SURFACES.md), and the backend-to-Electron capability parity and migration inventory is [docs/CAPABILITY-PARITY.md](docs/CAPABILITY-PARITY.md). Lower-level compatibility wrappers remain enumerated only in the detailed surface inventory.

| Capability / surface | Release status | Current contract | Details |
|---|---|---|---|
| Electron desktop GUI | `shippable` | Primary packaged end-user interface | [UI surfaces](docs/UI_SURFACES.md) |
| Background Rex runtime (Windows) | implemented, packaged-artifact tested | Electron-independent Core + signed-in-user Voice Agent supervisor; ONLOGON startup and GUI-close survival are automated, while physical wake/mic/reboot acceptance remains US-130 | [Running](RUNNING.md#background-rex-runtime-windows-packaged) |
| CLI (`rex`) | `shippable` | Canonical text/command interface | [Architecture / CLI](docs/ARCHITECTURE.md#cli-command-tree) |
| Source voice loop / wake word | `developer-only` / beta wake word | Source runner is advanced/developer-only; packaged Electron Hold-to-Talk is the supported end-user voice path | [Voice pipeline](docs/voice_pipeline.md) |
| Flask/API (`rex-gui`) | `developer-only` | Local API plus incomplete experimental browser dashboard; not required by Electron | [UI surfaces](docs/UI_SURFACES.md) |
| Config CLI (`rex-config`) | `developer-only` | Operator/developer configuration utility | [Configuration](docs/configuration.md) |
| TTS API (`rex-speak-api`) | `developer-only` | Optional standalone authenticated TTS service | [API reference](docs/api.md) |
| Windows agent (`rex-agent`) | `developer-only` | Optional permission-gated remote computer-control service | [Computer control](docs/computers.md) |
| OpenClaw tool server / gateway | `experimental` | Off by default; health check can prove gateway reachability, not authentication or tool capability | [OpenClaw status](docs/openclaw-migration-status.md) |
| Mobile API backend | `developer-only` backend; mobile pre-release | Authenticated companion backend; physical-device/LAN release validation remains outstanding | [Mobile API setup](docs/mobile/MOBILE_API_SETUP_WINDOWS.md) |
| Docker image | `developer-only` | Developer/operator smoke and service path, not an end-user artifact | [Docker](docs/docker.md) |
| Home Assistant | Supported, credential-gated | Reads require live auth; writes use policy/confirmation and independent verification evidence | [Home Assistant](docs/home_assistant.md) |
| Timers & alarms | Locally verified; broader acceptance tracked separately | First-class per-user concurrent timers and persistent one-shot/recurring alarms; restart recovery, snooze, pause/resume, DST-aware recurrence, canonical verified mutations, explicit output targets, and resolved-route explanation are implemented. | [Timer/alarm design](docs/superpowers/specs/2026-08-15-timers-alarms-media-routing.md) |
| Media / audio targets | Locally verified; broader acceptance tracked separately | Canonical per-user targets cover Home Assistant media players, cached LAN speakers, rooms, request-origin preference, and persistent groups. HA playback supports verified play/pause/resume/stop/next/previous/volume/mute controls where state is readable. Persistent groups are addressable/configurable but advertise no direct playback controls until a verified group adapter exists. Apple Music is metadata/adapter contract only; physical-provider production verification remains outstanding. | [Media routing design](docs/superpowers/specs/2026-08-15-timers-alarms-media-routing.md) |
| Per-user output routing | Locally verified; broader acceptance tracked separately | Electron Settings and the authenticated mobile settings backend share user-scoped spoken/timer/alarm/media defaults, conditional day/time rules, quiet hours, target volume, explicit fail/ask/named fallbacks, media-account selection, request-origin media preference, privacy-safe route auditing, speaker-group management, and supported test playback. Routing policy never grants target or cross-user media authority. | [Output routing design](docs/superpowers/specs/2026-08-15-timers-alarms-media-routing.md#us-122-output-routing-policies-and-settings-ui) |
| Situational context / privacy / proactivity | Locally verified; broader acceptance tracked separately | Canonical per-user source policy, upload context/scope, opt-in location assistance, recipient-specific location sharing, bounded conversational references, and high-signal proactive opportunity evaluation are implemented. Electron Context & Privacy Settings and authenticated mobile settings use the same owner-bound service; admin/device/OpenClaw/self-maintenance status cannot widen another user's grants. | [Context/privacy design](docs/superpowers/specs/2026-08-16-situational-context-media-privacy-design.md) |
| Email | Partial | IMAP/SMTP paths exist; GUI sending remains draft-only | [Email](docs/email.md) |
| Calendar | Partial / read-only | ICS reads exist; provider writes/OAuth remain unavailable | [Calendar](docs/calendar.md) |
| SMS / Phone | Experimental | Twilio-backed capability; live delivery/calling remains externally verified | [Messaging](docs/messaging.md) |
| Legacy Tkinter / Shopping PWA | `archived` | Retained only under `archived/`; neither is a supported release surface | [UI surfaces](docs/UI_SURFACES.md) |

No surface is currently classified `removed`; historical/low-level entries remain in the canonical surface inventory.

Home Assistant result wording mirrors the verification evidence. `attempted_unverified` uses **"I tried..."**, `completed` uses **"I asked HA to..."** without claiming state proof, `verified` alone may use **"Confirmed..."**, and a definite dispatch failure uses **"That failed because..."**. See [docs/home_assistant.md](docs/home_assistant.md) for the status and evidence contract.

## Requirements

- Python 3.11 for source development; Node.js and npm for the developer desktop.
- A configured local or optional cloud model provider.
- A working microphone and speakers for voice features. See [installation requirements](INSTALL.md) for the supported setup.

## Roadmap

The first goal is a dependable personal pilot on Windows. These are development priorities. Features move toward release as their automated and hands-on checks pass.

| Milestone | What we are working toward |
| --- | --- |
| Reliable personal pilot | Repeatable setup and startup, local text chat, Hold to Talk, clear diagnostics, and real microphone and speaker testing. |
| Everyday tools | Dependable timers and reminders, live Home Assistant verification, and clearer status for optional integrations. |
| Smarter local workflows | Better context budgeting and memory retrieval, reusable verified procedures, and bounded multi-step actions with approvals. |
| Desktop and iPhone readiness | A signed Windows installer, a signed iPhone build, physical pairing and scoped permissions, and tested updates. |
| Extensibility | Governed tools and agents, optional Model Context Protocol (MCP) integrations, and clearer evidence for what succeeded. |

Read the [full build roadmap](docs/planning/source-of-truth/REX_Unified_Build_Spec_UPDATED.md#23-recommended-build-roadmap) for dependencies and longer-term work.

## Development

See [Contributing](#contributing) and the [surface inventory](SURFACE-CLASSIFICATION.md) before working on a runtime or integration. The following reference guides keep technical detail outside the main setup flow.

## Configuration

See [environment variables](docs/environment-variables.md) for configuration and credentials.

## Usage

See the [usage guide](docs/usage.md) for text, voice, and supported workflows.

## Docker

See the [Docker guide](docs/docker.md) for container-based developer workflows.

## Memory

See [memory and user profiles](docs/memory.md) for storage and voice profile details.

## Troubleshooting

See the [troubleshooting guide](docs/troubleshooting.md) for setup, audio, and GPU issues.

## Contributing

Trying AskRex on a different machine, fixing a confusing setup step, and adding a small regression test are all valuable contributions.

- [Find a good first issue](https://github.com/Blueibear/AskRex-Assistant/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22) or read the [contributing guide](CONTRIBUTING.md).
- [Report a bug or suggest a feature](https://github.com/Blueibear/AskRex-Assistant/issues/new/choose). Include your OS, revision, model provider, and the smallest steps that reproduce the problem. Redact keys, personal data, and private conversations.
- [Report security issues privately](SECURITY.md). If you want to follow development, star the repository or watch for releases.

## License

AskRex Assistant is available under the [MIT license](LICENSE). You can also [support the project](https://www.buymeacoffee.com/Blueibear).
