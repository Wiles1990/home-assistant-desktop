# HA Desktop

**A Home Assistant dashboard app for Windows, with a built-in voice assistant.**

HA Desktop opens your Home Assistant dashboard in its own window, sits in the system tray, and lets you talk to Home Assistant Assist hands-free with a wake word ("Hey Jarvis" by default) or with a tap of the on-screen mic button.

> Unofficial community app. Not affiliated with or endorsed by Home Assistant, Nabu Casa or the Open Home Foundation.

---

## Features

- **Dashboard window**: any Home Assistant dashboard in a clean app window (Edge WebView2), with full screen and kiosk-style use.
- **Wake word**: "Hey Jarvis", "Alexa", "Hey Mycroft" or "Hey Rhasspy", detected locally on your PC (openWakeWord). Audio is only sent to Home Assistant after the wake word.
- **Battery-aware**: by default the wake word only listens while the PC is **plugged in**. On battery it pauses to save power, and you tap the 🎤 button instead. You can change this to *Always* or *Never*.
- **Mic button**: a floating button on the dashboard that changes colour while it works (red = listening, orange = thinking, green = replying), with a speech bubble showing what it heard and the answer.
- **Uses your Assist pipeline**: the same speech-to-text, conversation agent and text-to-speech voice you've set up in Home Assistant. Follow-up questions keep the conversation context.
- **Battery sharing**: on laptops and tablets, HA Desktop publishes the PC's battery to Home Assistant as `sensor.<pc-name>_battery` and `binary_sensor.<pc-name>_charging` (updated every minute, or straight away when it changes). Dashboards shown inside HA Desktop can also read it from `window.hadBattery` (`level`, `charging`, `name`), to show the battery of the screen the dashboard is on. Turn it off from the tray.
- **Listening look**: when the assistant hears you, a **Jarvis HUD** (or your own picture), an Alexa-style **light bar** or a coloured **glass edge** glows on screen, on top of every app or only over the dashboard window. It reacts to your voice, shows what you said and the reply, and has its own colour, size and position settings.
- **Tray icon**: Talk now, wake word on/off, full screen, reload, start with Windows, share battery, settings.
- **Secure token storage**: your access token is kept in Windows Credential Manager, not in a plain file.

## Requirements

- Windows 10 or 11 (64-bit)
- Home Assistant with **Assist** set up (*Settings → Voice assistants*). Speech-to-text and text-to-speech must be configured, e.g. Home Assistant Cloud, or the Whisper and Piper add-ons.
- A microphone and speakers
- Microsoft Edge WebView2 Runtime (already included in Windows 11 and up-to-date Windows 10)

## Install

1. Download **HA-Desktop-Setup-x.y.z.exe** from the [latest release](../../releases/latest) and run it.
2. Windows SmartScreen may say *"Windows protected your PC"* because the app isn't code-signed. Click **More info → Run anyway**.
3. Pick whether to start HA Desktop with Windows, then click **Install**.

## Set up (first run)

### 1. Create a Home Assistant access token

1. Open Home Assistant in your browser.
2. Click your **name** at the bottom of the sidebar, then open the **Security** tab.
3. Scroll to **Long-lived access tokens** and click **Create token**.
4. Name it `HA Desktop` and click **OK**.
5. **Copy the token now.** Home Assistant only shows it once.

### 2. Fill in the setup screen

| Field | What to enter |
|---|---|
| **Home Assistant address** | Filled in automatically: the app searches your local network for Home Assistant when setup opens (or click **Find automatically**). Otherwise type the address you use in your browser, e.g. `http://homeassistant.local:8123` or `http://192.168.1.50:8123`. Use `https://…` if you use Nabu Casa or your own domain. |
| **Dashboard path** | Which dashboard to show. `/` is your default dashboard; others look like `/lovelace/0` or `/dashboard-kitchen/home`. Copy it from the browser address bar after the address. |
| **Access token** | Paste the token from step 1. |
| **Wake word** | Hey Jarvis, Alexa, Hey Mycroft or Hey Rhasspy. |
| **Listen for the wake word** | *Only when plugged in* (recommended for laptops and tablets), *Always*, or *Never* (button only). |
| **Start with Windows** | Tick to open HA Desktop automatically when you sign in. |
| **When the assistant is listening** | Pick **Jarvis HUD**, **Light bar**, **Glass edge** or **Nothing**, then the colour (tick *Blend in neighbouring colours* for a multicolour glow), size, light bar top/bottom, an optional picture for the middle of the Jarvis HUD, whether to darken the screen behind it, whether it shows **on top of everything** or **only inside the dashboard window**, and whether to show what you said and the reply. Click **Preview** to try it. |

Click **Save and start**.

### 3. Log in to the dashboard

The dashboard asks you to log in to Home Assistant once, like a new browser would. Tick **Keep me logged in**. It's remembered after that.

### 4. Try it

Say **"Hey Jarvis, what time is it?"**, or tap the 🎤 button and ask. You hear a short rising beep when it starts listening and the reply in your Assist voice.

## Everyday use

- **Close the window** → HA Desktop keeps running in the tray (by the clock). Click the tray icon to bring it back.
- **Right-click the tray icon** for:
  - **Talk now**: same as tapping the mic button
  - **Listen for wake word**: Only when plugged in / Always / Never
  - **Wake word**: choose which phrase to use
  - **When listening, show**: Jarvis HUD / Light bar / Glass edge / Nothing, **Preview**, and **More options…** (colour, size and the rest)
  - **Full screen**, **Reload**, **Start with Windows**
  - **Share battery with Home Assistant** (only on PCs with a battery)
  - **Settings**: change the address, dashboard, token or wake word (leave the token blank to keep the current one)
  - **Quit**

## Troubleshooting

| Problem | Fix |
|---|---|
| "Couldn't reach Home Assistant" | Check the address works in your browser on the same PC. Include `http://` and the port (usually `:8123`), or click **Find automatically** in Settings. If Home Assistant's IP address changes, HA Desktop finds it again by itself at start-up. |
| "Home Assistant rejected that token" | Create a new long-lived token and paste it in **Settings**. |
| Wake word doesn't trigger | Check the right microphone is the Windows default (*Settings → System → Sound → Input*). Speak clearly from within a couple of metres. If you're on battery and the mode is *Only when plugged in*, plug in or tap the mic. |
| It hears me but nothing happens / no voice reply | In Home Assistant, check *Settings → Voice assistants* has a working pipeline with speech-to-text and text-to-speech, and try it there first. |
| "Didn't catch that" | Assist couldn't make out any words. Try again a little closer to the mic. |
| Dashboard is blank | Install the [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/). |
| Logs | `%APPDATA%\HADesktop\ha-desktop.log` |

## Privacy

- Wake word detection runs entirely on your PC. No audio leaves it until the wake word is heard or you tap the mic.
- Audio is sent only to **your** Home Assistant server, which handles it with your Assist pipeline.
- On PCs with a battery, the battery level and charging state are sent to **your** Home Assistant (turn off in the tray). These entities are recreated by the app within a minute after Home Assistant restarts.
- Settings live in `%APPDATA%\HADesktop`. The access token is in Windows Credential Manager under "HA Desktop".

## Uninstall

Use *Settings → Apps → Installed apps → HA Desktop → Uninstall*. To also remove your settings, delete `%APPDATA%\HADesktop` and the "HA Desktop" entry in Credential Manager. Revoke the token in Home Assistant (*Profile → Security*).

## Build from source

Requires Python 3.12+ (64-bit) and [Inno Setup 6](https://jrsoftware.org/isinfo.php). From the repository folder, run:

```powershell
.\build.ps1
```

It creates a virtual environment in `%LOCALAPPDATA%\HADesktop\venv` (a short path, because ONNX Runtime fails to load from very long Windows paths), builds the app with PyInstaller, renders the HTML docs and writes the installer to `Output\`.

To run from source without building, use `& $env:LOCALAPPDATA\HADesktop\venv\Scripts\python.exe app.py`.

## Credits and licences

- HA Desktop: MIT licence (see `LICENSE`).
- Wake word detection by [openWakeWord](https://github.com/dscripka/openWakeWord) (Apache 2.0). The pre-trained wake word models are downloaded from the openWakeWord project on first use and are licensed **CC BY-NC-SA 4.0** (non-commercial use).
- Built with [pywebview](https://pywebview.flowrl.com/), [ONNX Runtime](https://onnxruntime.ai/), [sounddevice](https://python-sounddevice.readthedocs.io/), [miniaudio](https://github.com/irmen/pyminiaudio), [pystray](https://github.com/moses-palmer/pystray) and [websockets](https://websockets.readthedocs.io/).
- "Home Assistant" is a trademark of the Open Home Foundation. This project is not affiliated with it.
