# HA Desktop setup guide

HA Desktop shows your Home Assistant dashboard in its own window and lets you talk to Home Assistant Assist with a wake word or the on-screen mic button.

## Before you start

- **Assist** must be set up in Home Assistant with speech-to-text and text-to-speech (*Settings → Voice assistants*).
- You need a **microphone** and **speakers**.

## Step 1: Create an access token in Home Assistant

1. Open Home Assistant in your browser.
2. Click your **name** at the bottom of the sidebar, then the **Security** tab.
3. Under **Long-lived access tokens**, click **Create token**.
4. Name it `HA Desktop` and click **OK**.
5. **Copy the token straight away.** Home Assistant only shows it once.

## Step 2: Fill in the HA Desktop setup screen

The setup screen opens the first time you launch HA Desktop.

| Field | What to enter |
|---|---|
| **Home Assistant address** | Filled in automatically: the app searches your local network for Home Assistant when setup opens (or click **Find automatically**). Otherwise type the address you use in your browser, e.g. `http://homeassistant.local:8123` or `http://192.168.1.50:8123` |
| **Dashboard path** | `/` for your default dashboard, or the part of the browser address after the host, e.g. `/lovelace/0` |
| **Access token** | Paste the token from step 1 |
| **Wake word** | Hey Jarvis, Alexa, Hey Mycroft or Hey Rhasspy |
| **Listen for the wake word** | *Only when plugged in* is best for laptops and tablets. On battery, tap the mic button instead |
| **Start with Windows** | Tick to launch automatically when you sign in |

Then click **Save and start**.

## Step 3: Log in to the dashboard

The dashboard asks you to log in to Home Assistant once. Tick **Keep me logged in**.

## Step 4: Try it

Say **"Hey Jarvis, what time is it?"** or tap the blue 🎤 button at the bottom right of the dashboard.

| Mic button colour | Meaning |
|---|---|
| 🔵 Blue | Ready |
| 🔴 Red (pulsing) | Listening |
| 🟠 Orange | Thinking |
| 🟢 Green | Replying |

## Everyday use

- **Closing the window** keeps HA Desktop running in the tray (by the clock). Click the tray icon to bring it back.
- **Right-click the tray icon** for Talk now, wake word settings, Full screen, Reload, Start with Windows, Settings and Quit.

## Troubleshooting

| Problem | Fix |
|---|---|
| Can't reach Home Assistant | Check the address works in a browser on this PC, including `http://` and the port (usually `:8123`). |
| Token rejected | Create a new token and paste it in **Settings** (tray menu). |
| Wake word not working | Check your microphone is the Windows default input, and that you're plugged in (or set *Listen for wake word* to **Always**). |
| No spoken reply | Test your pipeline in Home Assistant under *Settings → Voice assistants*. |
| Log file | `%APPDATA%\HADesktop\ha-desktop.log` |

---

Wake word detection runs on this PC. Audio only goes to your own Home Assistant, and only after the wake word or a tap of the mic button.

*Unofficial community app, not affiliated with Home Assistant, Nabu Casa or the Open Home Foundation. Wake word models: openWakeWord, CC BY-NC-SA 4.0.*
