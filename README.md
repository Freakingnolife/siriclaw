# SiriClaw 🍫🎙️

**Talk to your OpenClaw AI assistant using Siri — anywhere, on your iPhone.**

SiriClaw bridges iOS Siri Shortcuts to your [OpenClaw](https://openclaw.ai) gateway via a lightweight FastAPI server. Unlike HomePod-based solutions, this works globally — not just on your home network.

```
"Hey Siri, ask Markus..." 
    ↓
iOS Shortcut (Speech-to-text via Siri)
    ↓
POST /chat → SiriClaw server (your Mac)
    ↓
OpenClaw Gateway (WebSocket)
    ↓
Your AI agent (with full memory & context)
    ↓
Text-to-speech via Siri
    ↓
iPhone speaks the reply 🔊
```

---

## Requirements

- Mac running [OpenClaw](https://openclaw.ai) gateway
- iPhone with iOS Shortcuts
- Python 3.11+
- A way to expose your Mac publicly (Cloudflare Tunnel, ngrok, etc.)

---

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure environment

```bash
cp .env.example .env
# Edit .env with your values
```

**Variables:**
| Variable | Description |
|---|---|
| `VOICE_SECRET` | Auth token for your iOS Shortcut (make up any secret string) |
| `GATEWAY_URL` | OpenClaw WebSocket URL (default: `ws://127.0.0.1:18789`) |
| `GATEWAY_TOKEN` | Your OpenClaw gateway auth token |
| `PORT` | Port to run on (default: `8877`) |

### 3. Run the server

```bash
python voice_server.py
```

### 4. Expose publicly (optional but recommended)

Use Cloudflare Tunnel for a permanent public URL:

```bash
cloudflared tunnel --url http://localhost:8877
```

Or for a quick test, use [serveo](https://serveo.net):

```bash
ssh -R 80:localhost:8877 serveo.net
```

### 5. Auto-start on Mac boot (optional)

Create a LaunchAgent so the server starts automatically:

```xml
<!-- ~/Library/LaunchAgents/com.siriclaw.plist -->
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.siriclaw</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>/path/to/voice_server.py</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>VOICE_SECRET</key>
        <string>your-secret-here</string>
        <key>GATEWAY_URL</key>
        <string>ws://127.0.0.1:18789</string>
        <key>GATEWAY_TOKEN</key>
        <string>your-token-here</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
</dict>
</plist>
```

Load it:
```bash
launchctl load ~/Library/LaunchAgents/com.siriclaw.plist
```

---

## iOS Shortcut Setup

1. Open **Shortcuts** app on iPhone
2. Create a new shortcut named **"Ask Markus"** (or whatever wake phrase you want)
3. Add these actions:

| Step | Action | Config |
|---|---|---|
| 1 | **Ask for Input** | "What do you want to say?" |
| 2 | **Set Variable** | Name: `userInput`, Value: Ask for Input Result |
| 3 | **Repeat 10 times** | (loop start) |
| 4 | **If** | `userInput` contains "stop" or "bye" → **Exit Repeat** |
| 5 | **Get Contents of URL** | POST to `https://your-server/chat` |
| | | Header: `x-voice-secret: your-secret` |
| | | Body: `{"text": userInput, "session_id": "siri-main"}` |
| 6 | **Get Value from Dictionary** | Key: `reply` |
| 7 | **Speak Text** | (dictionary value), Wait: ON |
| 8 | **Ask for Input** | "What's next?" |
| 9 | **Set Variable** | Name: `userInput`, Value: Ask for Input Result |
| 10 | (end repeat) | |

4. Enable **Allow Running When Locked** in Shortcut privacy settings
5. Say **"Hey Siri, Ask Markus"** 🎉

---

## API Reference

### `POST /chat`

```json
{
  "text": "What's on my task list?",
  "session_id": "siri-main",
  "client": "siri-shortcut"
}
```

Response:
```json
{
  "reply": "You have 3 tasks...",
  "session_id": "siri-main",
  "trace_id": "abc123"
}
```

Headers: `x-voice-secret: your-secret`

### `GET /health`

Returns gateway connectivity status.

---

## Credits

Built by [@marcus_liangzhu](https://github.com/marcusliangzhu) — independently reinvented in one night 💀🍫

Inspired by [ClawPod](https://github.com/algal/clawpod) (HomePod variant).

---

## License

MIT
