# Heather

<p>
  <a href="https://www.youtube.com/@Black_Triangle"><img src=".github/channels/youtube.svg" alt="YouTube" width="132" height="36"></a>
  <a href="https://t.me/black_triangle_tg"><img src=".github/channels/telegram.svg" alt="Telegram" width="132" height="36"></a>
  <a href="https://max.ru/black_triangle_tg"><img src=".github/channels/max.svg" alt="MAX" width="132" height="36"></a>
  <a href="https://vkvideo.ru/@club236684424"><img src=".github/channels/vk-video-en.svg" alt="VK Video" width="132" height="36"></a>
</p>

[Русский](README.md) · **English** · [150-question interview](docs/PROFILE.en.md)

Heather is a personal AI companion for a Linux desktop, with an Android client. Start a conversation at your desk, attach a file, pause a task and pick it up on your phone. The desktop app manages memory, the task queue and connected tools. The interface is primarily in Russian.

![Heather alongside the storyboard, choosing a cover frame](docs/media/workspace.jpg)

> These stills come from staged screencasts. The “Quiet Orbit” project, tasks and messages are fictional. A fresh installation starts with a blank history and the bundled portrait.

## A look around

| Quick menu | Task queue |
| --- | --- |
| [![Radial menu](docs/media/menu.jpg)](docs/media/menu.jpg) | [![A paused task and the next item](docs/media/queue.jpg)](docs/media/queue.jpg) |
| Switch modes, open chat or explore the memory map. | Check what comes next, resume an assignment or cancel it. |
| **Image series** | **On a walk** |
| [![A lake at three times of day](docs/media/storyboard.jpg)](docs/media/storyboard.jpg) | [![Voice mode and messages](docs/media/walk.jpg)](docs/media/walk.jpg) |
| Ask for “three separate shots of a lake” or “one collage of three scenes”. Requires the image module. | Continue from a paired phone while the desktop stays on and reachable. |

## How Heather uses memory

Yesterday you picked the second frame for the cover of “Quiet Orbit”. Today you ask, “Which frame did we choose, and why?” Heather can look up the original discussion even in a new session.

- **In conversation**, Heather uses recent messages, searches for related notes and retrieves preferences you’ve expressed, such as “I prefer a short checklist when reviewing a video.” Your latest instructions take priority.
- **During a long break**, Heather can summarize the day. Events and decisions go into a diary (`heather/diary/`), while open tasks and useful techniques go into notes (`heather/memory/`). Chat history and lesson cards live in a local SQLite database.
- **On the memory map**, open a record to explore its connections to conversations, diary entries and lessons. Keyword search works out of the box. An optional local search model can find similar ideas expressed in different words.

[![Memory graph, filters, search and note list](docs/media/memory.jpg)](docs/media/memory.jpg)

### How self-learning works

You choose the topic and Heather researches it in the background. In regular mode (without `--dev`), send this Russian command as a standalone chat message to study audio and video synchronization.

> Начни самообучение по теме «Проверка синхронности звука и изображения»

1. **Research.** Heather breaks the topic into questions and checks its findings against sources. A reusable lesson card records the source, technique, example and conditions where it applies. Questions can stay open when evidence is insufficient. The language model’s weights stay unchanged.
2. **Application.** Ask how to check audio sync before publishing a video. Heather can combine a relevant lesson with your preference for checklists. You might get three steps — find the frame where the hands meet in a clap, locate the peak in the audio waveform and compare their positions.
3. **Feedback.** Open the lesson card on the map. When Heather reports using the technique, you can select **«Сработало»** (Worked) or **«Ошибка»** (Error) under **«Последние применения»** (Recent uses). With adaptive search enabled, the map can link a verified lesson to the message where it helped. An error flag prompts Heather to recheck the conditions the next time the lesson comes up.

Send **«Останови самообучение»** to pause research and keep your progress. Run `bin/heather-ctl study` to see the current question. Use `bin/heather-ctl study stats` to see separate counts for lessons retrieved, uses reported and outcomes you confirmed.

Proactive messages and follow-ups share a daily limit of two. Scheduled reminders and timers are independent of that limit.

## First run

Start in a clean Linux user session. Heather expects Wayland with layer-shell support, primarily dwl, and a panel with a system tray. Some sensors depend on the compositor. You need system Python 3, Git and **Claude Code**. Install the CLI, sign in with your own account and check `claude --version`. Your account should support model calls via `claude -p`.

Example system packages on Arch Linux

```bash
sudo pacman -S --needed python python-gobject python-pywayland python-pillow \
  python-cairo python-websockets gtk3 webkit2gtk-4.1 gtk-layer-shell \
  mpv ffmpeg grim slurp wf-recorder pipewire jq git openssl qrencode bubblewrap
```

Clone the project and prepare a profile as a regular user

```bash
git clone https://github.com/HelpFreedom/Heather.git
cd Heather
python3 -IB scripts/prepare.py
bin/heather-dev
```

Keep the process running. In a second terminal, open the window from the repository root

```bash
bin/heather-ctl --dev status
bin/heather-ctl --dev open
```

Development mode uses a separate state database and skips phone connections and regular memory updates. It can still call models and use real tools. Stop it with Ctrl+C. For a regular session, run this from the repository root

```bash
(cd app && python3 -B -m heather)
```

Open the chat from the tray or with `bin/heather-ctl open`. Check the application with `bin/heather-ctl health`. A regular launch may contact a model immediately. If another copy is running, use a separate Linux user to avoid sharing sockets and settings.

## Make it yours

Try the [AI-assisted interview](docs/PROFILE.en.md). Its 150 questions cover communication style, assistance, boundaries, voice and memory. Copy the included instructions to your chosen agent. It asks one question at a time, accepts skips, offers sample replies and asks you to approve the profile. You can pause between sessions. The app does not start this interview automatically.

- **Personality** lives in `heather/persona.md`. Edit it manually if you prefer. Set it up before your regular launch or start a fresh session with `bin/heather-ctl new-session`.
- **Portrait** for the desktop lives in `heather/self/portrait.jpg`. Android builds its icon from `assets/avatar.jpg`.
- **Speech output** uses your own `ELEVENLABS_API_KEY` and `ELEVENLABS_VOICE_ID` in `config/secrets.env`. Recognition requires a separate Python environment with faster-whisper, NumPy and ONNX Runtime, plus the `parec` utility. The default interpreter is `~/.local/share/heather/speech/.venv/bin/python`. See [listen_logic.py](app/heather/listen_logic.py) for settings.
- **Models** can be selected in an optional `config/claude-backend.json`. For example, `{"models":{"chat":"sonnet","deep":"opus","nerves":"haiku","frame":"haiku"}}`. Choose names supported by your provider.

## Modules

[modules/](modules/) contains 14 optional extensions. The installer checks a module, runs its tests, copies it into the local profile and grants the permissions listed in its manifest. Install only trusted code. To try timers, stop the app and run this from the repository root

```bash
bin/heather-module install modules/heather-timers
```

Ordinary timers work while the PC is awake. Waking a Linux PC from sleep requires systemd, RTC support and a separate [installer](scripts/install-wake.sh) and [helper](scripts/heather-wake). Review both first. Installation requires administrator privileges and changes system services. Profile setup leaves these scripts untouched.

Restart Heather and ask for a reminder to check the tea in five minutes. Other extensions use the same installer. Search, image generation, music, screen interaction and hardware controls may require extra programs, accounts or keys. For `image-gen` put your own Polza.ai key in `~/.config/heather/secrets/image-gen.key` with permissions `600`. Generation may incur charges. The `hands` module can control input across the graphical session. Review each `manifest.json` and the code before installing.

## Android

Use JDK 17, Android SDK 34, Python and Pillow. Set `ANDROID_HOME` to the SDK location. From the repository root, run

```bash
(cd android && ./gradlew :app:assembleDebug)
```

Install `android/app/build/outputs/apk/debug/Heather-debug.apk` on Android 10 or later. In regular desktop mode, go to settings and click **«Сопрячь телефон»** (Pair phone). Scan the one-time QR code in the app. Start with both devices on a trusted local network that allows connections between clients. Access can be revoked in settings.

LAN pairing works without the optional [Rust tunnel](tunnel/) for remote access. Check its source with `(cd tunnel && cargo check --locked)`. Gradle picks up a separately built ARM64 executable at `tunnel/target/aarch64-linux-android/release/heather-tunnel` when building the APK.

## Privacy and verification

`scripts/prepare.py` creates missing files and preserves local edits. The main repository ignores `heather/` and local configuration. Regular mode creates a separate Git repository inside `heather/` for memory. Keep it local. Deleted notes may remain in its history. Keep working directories, pairing codes, keys and logs private.

The app sends prompts and retrieved context to your configured model. Voice, image generation and search can use external services. The app runs with your operating system account's privileges. Command checks do not provide full isolation. Choose data, modules and permissions accordingly.

Run the core tests without starting the desktop app

```bash
(cd app && python3 -B -m unittest discover -s tests -t . -q)
```
