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
  <a href="INSTALL.md"><img src="https://img.shields.io/badge/Python-3.11-blue" alt="Python 3.11"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-green" alt="MIT license"></a>
</p>

**A local-first desktop assistant for chatting, talking, and getting things done with tools you control.**

Use a local model with LM Studio or Ollama, or configure an optional cloud provider. AskRex combines text chat, Hold to Talk, and a Python CLI with permissions and verification for actions such as controlling Home Assistant. Windows is the primary desktop target.

[Quick start](#quick-start) | [Project status](#current-status) | [Roadmap](#roadmap) | [Contributing](#contributing)

## What you can do with AskRex

- **Local chat.** Use a model on your computer for everyday questions. Try asking AskRex to summarize a short piece of text after connecting your model.
- **Hands-on voice.** Use Hold to Talk for a voice turn. Speech recognition, speech synthesis, and model inference can run locally when their dependencies are configured. Wake-word operation is beta.
- **Tools and automations.** Connect Home Assistant and start with a read-only request, such as checking whether a light is on. Sensitive actions require confirmation. Action results distinguish verified outcomes from attempts that could not be verified.
- **Personal workflows.** Explore timers, reminders, and memory from the supported interfaces. Email, calendar, and other integrations have different levels of support. Check the [integration status](INTEGRATIONS_STATUS.md) before configuring them.

## Current status

AskRex is in active development. This repository contains the Python core, the Electron desktop interface, and the backend for a companion iPhone app.

| Area | What to expect |
| --- | --- |
| Windows desktop | Electron is the main user interface. Review builds use a managed Python runtime. A signed public installer and physical audio acceptance remain release gates. |
| Text and voice | Source workflows support text chat and Hold to Talk. Microphone and speaker behavior depends on the machine and audio configuration. |
| Providers and integrations | Local and optional cloud providers are configurable. Cloud and service integrations need their own credentials and live validation. See [supported and experimental integrations](INTEGRATIONS_STATUS.md). |
| iPhone companion | The gateway and companion are in development. Signed builds, pairing on a physical iPhone, and end-to-end device testing remain open. |

The [surface inventory](SURFACE-CLASSIFICATION.md) lists supported, developer-only, and legacy entry points. [Security and reporting](SECURITY.md) covers credential handling and private vulnerability disclosure.

## Quick start

For a first look from source, start with **text chat**. You need Python 3.11 and a configured model. The developer desktop also needs Node.js and npm. See the [installation guide](INSTALL.md) for OS-specific setup, voice and GPU dependencies, and Windows packaging.

1. [Clone the repository and install into a Python 3.11 virtual environment](INSTALL.md#source--developer-quick-start).
2. Choose a model provider in the desktop app or your local configuration. If you use LM Studio, load a model and start its local OpenAI-compatible server. If you use Ollama, start its server and make an installed model available.
3. With the virtual environment active, run a setup check and try a short text prompt.

   ```text
   python -m rex doctor
   python -m rex
   ```

4. To try the developer desktop on Windows, run these commands from the repository root.

   ```powershell
   cd gui
   npm.cmd install
   npm.cmd run dev
   ```

See the [Windows quickstart](README.windows.md), [CLI quick reference](docs/QUICK_REFERENCE.md), and [advanced installation guide](docs/advanced-install.md) for more paths.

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

## Contributing

Trying AskRex on a different machine, fixing a confusing setup step, and adding a small regression test are all valuable contributions.

- [Find a good first issue](https://github.com/Blueibear/AskRex-Assistant/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22) or read the [contributing guide](CONTRIBUTING.md).
- [Report a bug or suggest a feature](https://github.com/Blueibear/AskRex-Assistant/issues/new/choose). Include your OS, revision, model provider, and the smallest steps that reproduce the problem. Redact keys, personal data, and private conversations.
- [Report security issues privately](SECURITY.md). If you want to follow development, star the repository or watch for releases.

## License

AskRex Assistant is available under the [MIT license](LICENSE). You can also [support the project](https://www.buymeacoffee.com/Blueibear).
