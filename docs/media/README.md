# AskRex Assistant preview

[Watch the film](https://cdn.jsdelivr.net/gh/Blueibear/AskRex-Assistant@b864a53cde88de035effd2e820a81b159ae6aef0/docs/media/AskRex-Voice-and-Apps.mp4) (44 seconds) | [Download MP4 (10 MB)](https://raw.githubusercontent.com/Blueibear/AskRex-Assistant/b864a53cde88de035effd2e820a81b159ae6aef0/docs/media/AskRex-Voice-and-Apps.mp4) | [English captions](voice-and-apps.vtt) | [Transcript](#transcript) | [Back to AskRex](../../README.md)

## Hands-free voice

“Rex, double this.” When Rex asks how much, you can answer without repeating the wake word. Start the next request with “Rex.” The Windows desktop window can stay closed while Rex Core and the Voice Agent run in the background.

![The cook gives the amount after Rex asks a follow-up question. Rex doubles three quarters of a cup to a cup and a half.](https://raw.githubusercontent.com/Blueibear/AskRex-Assistant/b864a53cde88de035effd2e820a81b159ae6aef0/docs/media/voice.gif)

## Windows app

Prefer to type? Ask a follow-up in the same chat. In [AI settings](https://raw.githubusercontent.com/Blueibear/AskRex-Assistant/b864a53cde88de035effd2e820a81b159ae6aef0/docs/media/settings.png), you can choose a local model and set how Rex responds.

![The cook asks how to measure a cup and a half with a quarter-cup scoop. Rex replies with six level scoops.](https://raw.githubusercontent.com/Blueibear/AskRex-Assistant/b864a53cde88de035effd2e820a81b159ae6aef0/docs/media/chat.gif)

The Home Assistant view lets you check a device’s state after a request.

![The kitchen pendant changes from on to off in the Home Assistant view.](https://raw.githubusercontent.com/Blueibear/AskRex-Assistant/b864a53cde88de035effd2e820a81b159ae6aef0/docs/media/light.gif)

## iPhone companion preview

Check the lights by room and review sensitive requests before deciding whether to approve them. The example below leaves the front door request pending.

<p>
  <a href="https://raw.githubusercontent.com/Blueibear/AskRex-Assistant/b864a53cde88de035effd2e820a81b159ae6aef0/docs/media/mobile-home.png"><img src="https://raw.githubusercontent.com/Blueibear/AskRex-Assistant/b864a53cde88de035effd2e820a81b159ae6aef0/docs/media/mobile-home.png" width="300" alt="Smart Home shows room filters, lights, thermostat and door controls"></a>
  <a href="https://raw.githubusercontent.com/Blueibear/AskRex-Assistant/b864a53cde88de035effd2e820a81b159ae6aef0/docs/media/mobile-approvals.png"><img src="https://raw.githubusercontent.com/Blueibear/AskRex-Assistant/b864a53cde88de035effd2e820a81b159ae6aef0/docs/media/mobile-approvals.png" width="300" alt="A pending request to unlock the front door offers Deny and Approve buttons"></a>
</p>

## Transcript

| Time | Dialogue and action |
| --- | --- |
| 0:00 | **Cook** “Hey Rex, lights on.” The kitchen light clicks on. |
| 0:02 | **Cook** “Rex, double this.” **Rex** “Sure, how much?” |
| 0:05 | **Cook** “Three quarters of a cup.” **Rex** “A cup and a half.” |
| 0:08 | **Cook** “Rex, how many quarter-cup scoops is that?” **Rex** “That's six scoops.” Six scoops land on the beat. |
| 0:15 | **Cook** “Rex, set a timer for twelve minutes.” **Rex** “Timer's on.” |
| 0:18 | The timer runs in time lapse. The Windows chat shows the same recipe conversion. |
| 0:23 | The user changes the reply style from Friendly to Minimal, then discovers a local model with Ollama. |
| 0:30 | The user switches off the office lights in the iPhone preview. |
| 0:34 | The user opens a front door request and reviews the options. |
| 0:38 | The timer rings. **Cook** “Hey Rex, another batch?” **Rex** “Make it a double.” |
| 0:41 | The AskRex logo appears with “Your voice. Your AI. Your hardware.” |

## About the preview

This concept film uses scripted dialogue, edited timing and sample data. The desktop captures use the Electron interface. The iPhone preview uses mobile components rendered on the web. The film illustrates the intended experience. See [current status](../../README.md#current-status) for tested capabilities and release milestones.

The kitchen imagery was AI-generated. Original music and effects accompany synthetic voices from [Kokoro-82M](https://huggingface.co/onnx-community/Kokoro-82M-v1.0-ONNX) (Apache 2.0), using Heart and Sarah for the cook and Michael and Puck for Rex. No household recordings were used.

The visuals use [Inter](https://github.com/rsms/inter/blob/master/LICENSE.txt) by the Inter Project Authors (SIL Open Font License 1.1) and [Material Icons](https://github.com/google/material-design-icons/blob/master/LICENSE) by Google (Apache 2.0). The media files contain rendered visuals and audio. They do not include font files or model weights.
