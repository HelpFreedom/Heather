# Heather

<p>
  <a href="https://www.youtube.com/@Black_Triangle"><img src=".github/channels/youtube.svg" alt="YouTube" width="132" height="36"></a>
  <a href="https://t.me/black_triangle_tg"><img src=".github/channels/telegram.svg" alt="Telegram" width="132" height="36"></a>
  <a href="https://max.ru/black_triangle_tg"><img src=".github/channels/max.svg" alt="MAX" width="132" height="36"></a>
  <a href="https://vkvideo.ru/@club236684424"><img src=".github/channels/vk-video-en.svg" alt="VK Video" width="132" height="36"></a>
</p>

[Русский](README.md) · **English** · [150-question interview](docs/PROFILE.en.md)

Heather is a personal AI companion for a Linux desktop, with an Android client. Start a conversation at your desk, attach a file, pause a task and pick it up on your phone. The desktop app manages memory, the task queue and connected tools. The interface is primarily in Russian.

[Models](#which-models-heather-uses) · [Memory](#how-heather-uses-memory) · [Self-learning](#how-self-learning-works) · [First run](#first-run) · [Model setup](#model-setup) · [Modules](#modules) · [Music](#music-player-and-personal-radio) · [Android](#android) · [Privacy](#privacy-and-verification) · [Diagnostics](#diagnostics)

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

## Which models Heather uses

**The verified deployment uses GLM models from Z.ai for conversation and analysis, with E5 and two Qwen3 models for local memory search.** A fresh checkout uses the models available through your own Claude Code login. Text chat can run without a GPU, downloaded model weights, a microphone or an image generation account. You do need access to a chat model.

### Which model answers a message

The core runs `claude -p`. Claude Code acts as a client, maintaining the session, streaming the response and connecting the model to Heather’s tools. The [core configuration](app/heather/config.py) selects a model for each role.

| Role | When it runs | Fresh installation | Z.ai example |
| --- | --- | --- | --- |
| `chat` | Conversation, session summaries, diary entries and text-based study steps | Claude Sonnet · `sonnet` | GLM-5.3 Flash · `glm-5.3-flash[1m]` |
| `deep` | An explicit request for deeper reasoning, such as “подумай как следует” | Claude Opus · `opus` | GLM-5.4 · `glm-5.4[1m]` |
| `nerves` | Assessing events, deciding on follow-ups, running short checks and matching recordings in [personal radio](#music-player-and-personal-radio) | Claude Haiku · `haiku` | GLM-5.3 · `glm-5.3[1m]` |
| `frame` | Visual steps during research and the optional camera-based presence check | Claude Haiku · `haiku` | GLM-5.3 Flash · `glm-5.3-flash[1m]` |

The last column lists identifiers from one configuration. Model availability, image support, context limits and pricing depend on the provider. If you omit `frame`, Heather uses the `nerves` model for that role.

### What runs locally

| Component | What it does | Runtime |
| --- | --- | --- |
| [SQLite FTS5](app/heather/recall.py) and keyword search | Find an earlier message, project name or specific term | Built into basic retrieval |
| [multilingual-e5-small](app/heather/memory_embed.py) | Quickly find semantically related notes and help identify intent | Local INT8 weights, ONNX Runtime on CPU, 384-dimensional vectors |
| [Qwen3-Embedding-4B](app/heather/memory_engine/models.py) | Search a separate deep index, including for questions phrased very differently from the original note | `Q4_K_M` GGUF, `llama-server`, CPU or CUDA |
| [Qwen3-Reranker-0.6B](app/heather/memory_engine/rerank_worker.py) | Compare the question with each shortlisted passage and reorder the results | Local weights, PyTorch and Transformers |
| [Silero VAD and faster-whisper](app/heather/listen_worker.py) | Detect speech and pauses, then transcribe the audio | Voice chat defaults to Whisper `large-v3-turbo`, Russian, CUDA and FP16 |
| [Tesseract](modules/work-watch/screen.py) and [CLIP](app/heather/visual.py) | Read on-screen text in supported modules or estimate how closely an image matches a prompt | Tesseract language data for OCR, a separate local CLIP model for image similarity |

The question and retrieved excerpts may go to the configured cloud model. Local search avoids sending the full note collection to a separate embedding service.

**Optional cloud models.** For speech synthesis, [ElevenLabs](app/heather/voice.py) receives text with model ID `eleven_v4_turbo`. For images, the [Polza.ai module](modules/image-gen/imagegen.py) requests `openai/gpt-image-2.5-flare` by default. Both require separate access. See [voice setup](#microphone-phone-and-voice) and [image series](#one-image-or-a-series).

### What happens to a request

Imagine asking from your phone, “Which take did we keep and why?”

1. **Input.** Android sends the message to the computer. In voice mode the desktop transcribes speech first. Heather flags uncertain transcriptions.
2. **Intent.** The core checks the conversation, task queue and recent corrections to distinguish a question about past work from a request to repeat it. A short “continue” depends on what came before.
3. **Context.** Relevant notes and lessons accompany the question. The model can use the `recall` tool for a more specific search. Retrieved passages are reference material. An old request in chat history does not authorize a new action.
4. **Response and actions.** The model drafts a reply and can call available tools through MCP for files, timers or browser work. The core processes results and asks for permission where required. Progress appears in chat.
5. **Later use.** The reply goes into history. A reported use of a learned technique connects the lesson with that message, so you can review the outcome later on the desktop.

Follow the code through [message intake](app/heather/inbox.py), [context assembly](app/heather/turn_context.py), [model sessions](app/heather/model_session.py), [tools](app/heather/tool_router.py) and [the phone connection](app/heather/phone.py).

<details>
<summary><strong>Conversation, tasks, corrections and pauses</strong></summary>

The [intent parser](app/heather/intent.py) checks wording, including questions, negation and references to the current task. An [E5 hint](app/heather/meaning.py) compares your request with examples. Similarity alone cannot modify the queue. Heather can clarify ambiguous requests in her main reply. Here are Russian commands you can try.

| Message | Expected behavior |
| --- | --- |
| «Как поставить таймер?» | Heather explains how to set a timer. |
| «Напомни через пять минут проверить чай» | With the timers module, Heather can set a five-minute reminder to check your tea. |
| «В очередь — сравни два способа синхронизации» | Explicitly queue a comparison of two synchronization techniques. Enable automatic mode in chat to execute the steps. |
| «Уточнение к поручению №2 — оставь только бесплатные варианты» | Limit task 2 to free options. If paused, the task keeps the correction until you resume it. |
| «Покажи очередь» | Ask for the queue status without adding a task. |

In [automatic mode](app/heather/autorun.py) each step ends with a short report, a next action or a completion flag. The usual interval between steps is 30 seconds. Other work, quiet hours and pauses can extend it. Repeated failures can pause work for clarification. Once the queue and assigned study tasks are exhausted, Heather waits for your next request.

The [pre-tool check](app/heather/guard.py) considers the role, path, operation and launch mode. Sensitive actions can require separate permission. Verify results in the progress log, output file, timer entry or queue.

</details>

## How Heather uses memory

Yesterday you picked the second frame for the cover of “Quiet Orbit”. Today you ask, “Which frame did we choose, and why?” Heather can look up the original discussion even in a new session.

- **In conversation**, Heather uses recent messages, searches for related notes and retrieves preferences you’ve expressed, such as “I prefer a short checklist when reviewing a video.” Your latest instructions take priority.
- **During a long break**, Heather can summarize the day. Events and decisions go into a diary (`heather/diary/`), while open tasks and useful techniques go into notes (`heather/memory/`). Chat history and lesson cards live in a local SQLite database.
- **On the memory map**, open a record to explore its connections to conversations, diary entries and lessons. Keyword search works out of the box. Local E5 and Qwen models can find similar ideas expressed in different words.

[![Memory graph, filters, search and note list](docs/media/memory.jpg)](docs/media/memory.jpg)

### How E5 and Qwen find a passage

Imagine the diary says “we kept the second frame with the lake for the cover” and you ask “which shot became the thumbnail?” The wording barely overlaps. Semantic search can connect the two. If there are two decisions in memory, the project and the stage of editing still matter.

| Stage | How it helps with the cover |
| --- | --- |
| Keyword search | The exact title “Quiet Orbit”, a date or a filename can narrow the search. Text search works without downloaded weights. |
| Fast search with E5 | The model turns the question and passages into numerical vectors. Similar vectors help match “thumbnail” to “cover”. |
| Deep search with Qwen3-Embedding-4B | The model encodes the query independently and searches its own index. This can surface a note that the first search missed. |
| Refinement with Qwen3-Reranker-0.6B | The model reads the question together with each shortlisted passage. A decision about the cover can move above a discussion of the same frame’s color. |
| Preparing the answer | Heather checks applicability, removes redundant passages and passes a limited selection with source information to the answering model. |

These are possible routes. A short conversation often needs only recent context and fast search. Deep search and reranking have independent controls. The `chat` or `deep` model writes the reply.

<details>
<summary><strong>Search modes and model selection</strong></summary>

With adaptive memory search enabled, the `recall` tool accepts four modes.

| Mode | Behavior |
| --- | --- |
| `fast` | Local keyword search and E5 vectors when ready. Voice conversations prioritize this mode. |
| `precise` | Refine the order of existing candidates. Can run Qwen3-Reranker-0.6B when reranking is enabled. |
| `deep` | Search the separate Qwen3-Embedding-4B index. Verified links to neighboring records can also inform retrieval. |
| `auto` | Start fast. Further work depends on the results, request type and configuration. |

The **`deep` model role** determines which model reasons about a reply. The **`recall(depth="deep")` search mode** determines where to look for evidence. You can request detailed reasoning without searching old conversations or retrieve a passage using Qwen and answer with the usual chat model.

The [example configuration](config/memory-engine.example.json) enables `heavy_explicit_only` and disables `recall_auto_deep`. The verified deployment enables automatic deep retrieval for `recall`. If a question refers to the past and fast retrieval is incomplete, it allows up to 2.5 seconds for the additional search. With `rerank_precise_only: true`, reranking is available in `precise` mode. Ordinary chat does not run both Qwen models in sequence for every message. With no settings file, the [built-in default](app/heather/memory_engine/options.py) for `rerank_precise_only` is `false`. In that case, enabling reranking also allows it during explicit deep search.

</details>

<details>
<summary><strong>How Heather selects records, handles corrections and builds links</strong></summary>

- [History](app/heather/store.py) stores messages and identifiers in SQLite. The [journal](app/heather/journal.py) points back to the original statement for explicit preferences. A correction such as “now I prefer…” helps distinguish a new preference from an earlier one. Questions and one-off requests are handled separately.
- The [index](app/heather/memory.py) draws from available chat excerpts, notes, diary entries, lessons and records about methods. E5 and Qwen have separate vectors. When a record changes during indexing, the result for the old version should not replace the new one.
- [Adaptive retrieval](app/heather/memory_engine/search.py) considers word forms, rare terms, dates, software versions and identifiers. Reciprocal Rank Fusion combines positions from multiple result lists. A similarity score alone cannot establish that an answer is correct.
- The default shortlist contains up to 24 candidates. Up to 16 passages can be reranked. Graph expansion can include up to four neighbors when enabled. The final context has a separate size limit.
- The [map](ui/memory.js) distinguishes semantic similarity, shared sources, corrections, conflicts and confirmed uses. A confirmed conflict between two applicable lessons excludes both from normal lesson retrieval. A superseded lesson can still appear in a historical search.
- When transitioning between long sessions, the [handoff process](app/heather/history.py) summarizes goals, constraints, decisions and unfinished work. The session can still change if this step fails. For exact wording, look up the original message.

By default the core schedules a session change after four hours of silence. A large context shortens the wait. At 150,000 tokens ten minutes of silence suffice, at 250,000 two minutes suffice and at 500,000 no wait is required. Adjust thresholds to your model’s context window.

The index and the full history cover different sets of records. When building the current collection, the [memory code](app/heather/memory.py) reads notes including the profile’s `memory/cold` directory, up to 75 recent diary files, 800 lessons, 480 eligible messages and the last 20 method reviews. Message selection depends on source, length and exclusions. These limits apply to the search collection. Older conversations can still remain in the database.

Automatic retrieval for a regular reply searches notes, diary entries and lessons. Recent conversation and preferences are handled separately. A `recall` call can set `where` to `chat`, `diary`, `memory` or `all`. For searches that include chat, the [memory service](app/heather/memory_engine/service.py) also requests up to 24 keyword matches from the database. An exact filename or rare term can therefore surface older messages outside the current index.

The [retrieval tool](app/heather/tool_router.py) requests up to six results by default, with a maximum of 12. After two `precise` or `deep` requests during a reply, subsequent calls use `fast`. Automatic deep retrieval can run once per reply. With `heavy_explicit_only` enabled, automatic task steps use fast retrieval.

Open a record on the map or use the search diagnostics below to understand selection. If an answer is out of date, specify the version, date or project and explain what changed.

</details>

<details>
<summary><strong>How much E5 helped on the test set and how to repeat the measurement</strong></summary>

The project includes a [synthetic dataset](app/heather/memory_engine/dataset.py). Two comparisons of the same variant `B` on `synthetic-v1` gave the following results. Each comparison covered 250 records and 147 queries from the `holdout` split. There are relevant passages for 132 queries. The correct result for the other 15 is an empty list.

| Fast adaptive search | Recall@5 | MRR@5 | Answerable queries missed | False returns on unanswerable queries |
| --- | ---: | ---: | ---: | ---: |
| Without E5 | 77.65% | 0.8068 | 22 of 132 | 0 of 15 |
| With local E5 | 83.71% | 0.8864 | 14 of 132 | 0 of 15 |

**Recall@5** measures the fraction of all relevant passages found within the first five results, averaged across answerable queries. **MRR@5** scores the first correct result. First place earns 1, second place earns ½ and a miss earns 0. E5 reduced complete misses by eight in this comparison. The results cover retrieval on this dataset only. They do not measure generated answer quality, Qwen’s contribution or performance on personal data.

Use the first command for a baseline and the second after installing E5. Adjust the Python path if needed. Both commands use built-in examples and run without the desktop app.

```bash
bin/heather-memory-benchmark --suite core --split holdout --variants B
bin/heather-memory-benchmark --suite core --split holdout --variants B \
  --e5 heather/state/memory-model \
  --python "$HOME/.local/share/heather/speech/.venv/bin/python"
```

Look for `results.B` in the JSON. To compare with Qwen, the [benchmark](bin/heather-memory-benchmark) accepts `--qwen --options config/memory-engine.json`. In the [variant list](app/heather/memory_engine/experiment.py), `C` enables reranking, `D` deep search, `E` both stages, `F` adds graph links and `G` selects a mode automatically. Pass your chosen letters with `--variants`. Allow for system load and check `status`, `fallbacks` and the actual modes in `routes`.

</details>

### How self-learning works

You choose the topic and Heather researches it in the background. In regular mode (without `--dev`), send this Russian command as a standalone chat message to study audio and video synchronization.

> Начни самообучение по теме «Проверка синхронности звука и изображения»

1. **Research.** Heather breaks the topic into questions and checks its findings against sources. A reusable lesson card records the source, technique, example and conditions where it applies. Questions can stay open when evidence is insufficient. The language model’s weights stay unchanged.
2. **Application.** Ask how to check audio sync before publishing a video. Heather can combine a relevant lesson with your preference for checklists. You might get three steps — find the frame where the hands meet in a clap, locate the peak in the audio waveform and compare their positions.
3. **Feedback.** Open the lesson card on the map. When Heather reports using the technique, you can select **«Сработало»** (Worked) or **«Ошибка»** (Error) under **«Последние применения»** (Recent uses). With adaptive search enabled, the map can link a verified lesson to the message where it helped. An error flag prompts Heather to recheck the conditions the next time the lesson comes up.

Send **«Останови самообучение»** to pause research and keep your progress. Run `bin/heather-ctl study` to see the current question. Use `bin/heather-ctl study stats` to see separate counts for lessons retrieved, uses reported and outcomes you confirmed.

Proactive messages and follow-ups share a limit of two per day, resetting at local midnight. Replies, task results, scheduled reminders and timers are independent of that limit.

### What changes over time

| Your action | What Heather retains | What it helps with |
| --- | --- | --- |
| You pick a cover | A message and sometimes a diary entry or decision note | Recover the choice and its rationale by project and date. |
| You ask to always put editing errors first | A preference linked to the conversation | The next video review can follow that format. You can limit a one-off request to the current task. |
| You ask Heather to study synchronization | Questions, sources, test results and lessons | Reuse a technique on a different video under similar conditions. |
| You say the technique failed | Feedback on that specific use | Recheck assumptions such as software versions and frame rates. |

**Heather only pursues study topics you assign.** While idle, she can continue assigned work, summarize conversations and update indexes. By default, two hours of inactivity can trigger a diary pass. It requires new messages and at least three hours since the previous cycle. Summaries and diary entries can consume tokens. Local indexing uses your computer’s resources.

<details>
<summary><strong>How to check research progress and lesson quality</strong></summary>

The chat command starts a study branch in automatic mode. `bin/heather-ctl auto` shows what is running or why it is waiting. Resume a saved branch with `bin/heather-ctl auto on --study`. Standalone background study has its own controls, `bin/heather-ctl study on "Проверка синхронности звука и изображения"` and `bin/heather-ctl study off`. Choose one way to start.

```bash
bin/heather-ctl study
bin/heather-ctl study find синхронность
bin/heather-ctl study stats
```

- The [scheduler](app/heather/study.py) defers steps during active conversations, recording, walk mode, screen lock, quiet hours and just after wake-up. A short pause after chatting depends on the launch mode.
- The `chat` role handles text and `frame` analyzes screenshots. Browser access and optional modules allow comparisons across pages and video materials. Practical tests in the [study console](app/heather/study_console.py) require separate activation. Specify a success criterion when comparing approaches.
- Look for the source, test case and conditions where the technique applies. For a test with a saved result, substitute its identifier in `bin/heather-ctl study result ID`. Unresolved questions stay open. The [store](app/heather/store.py) checks the source, method and practice fields when determining whether a lesson is usable.
- A retrieval means Heather saw the lesson in context. A use means she reported applying it in a reply. You confirm the outcome. If the previous reply reports exactly one use, your next text chat message within 20 minutes can be **«Сработало»** (Worked) or **«Не сработало»** (Didn’t work), without attachments. The [reply parser](app/heather/study_outcomes.py) accepts only unambiguous phrases. For multiple lessons, rate the relevant card on the map. The map rating takes precedence.

</details>

<details>
<summary><strong>Can memory change its own search settings?</strong></summary>

Two independent options under **«Память и расход»** (Memory and usage) extend adaptive search.

- **Memory consolidation** periodically compares records and refines links. External review of public lessons has a separate `consolidation_external_review` setting, disabled in the example.
- **Memory quality measurement** collects numerical metrics and evaluates proposed search settings on [test cases](app/heather/memory_engine/experiment.py). Read the report with `bin/heather-ctl memory stats`. Use `memory approve ID` or `memory reject ID` for a specific proposal, then `memory apply ID` for an approved change. Run each with `bin/heather-ctl`. Applying a profile requires confirmation. `bin/heather-ctl memory rollback` restores the configured search profile and leaves the diary and message history intact.

Assigned study has a separate [lesson review](app/heather/learning.py). It can run with at least three cards, at least a day since the previous review and new evidence or links to check. Heather compares methods, identifies possible duplicates and conflicts, and examines which approaches yielded results. This step uses the `chat` model and shares the study budget. In automatic mode it also depends on quality measurement being enabled and enough observations being available.

[Behavior rules](app/heather/behavior_rules.py) are separate from retrieval parameters. Heather can record an observation as a hint. Changing an active rule requires a direct user instruction, and the code defines the available checks. Use `bin/heather-ctl rules` to inspect current response checks and previous changes. These can help explain why Heather handled similar requests differently over time.

</details>

## First run

Start in a clean Linux user session. Heather expects Wayland with layer-shell support, primarily dwl, and a panel with a system tray. Some sensors depend on the compositor. You need system Python 3.11 or newer, Git and **Claude Code**. Install the CLI, sign in with your own account and check `claude --version`. Your account should support model calls via `claude -p`.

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

## Model setup

Start with text chat, then add semantic search. Qwen, voice chat and image generation have separate dependencies. The repository contains no model weights or credentials. Run these commands from the project root as a regular user after `scripts/prepare.py`. Restart Heather after editing configuration files.

### Chat and provider

The `config/claude-backend.json` file is optional with a standard Claude Code login. To override individual roles, supply their names in that file. Here are the defaults.

```json
{
  "models": {
    "chat": "sonnet",
    "deep": "opus",
    "nerves": "haiku",
    "frame": "haiku"
  }
}
```

<details>
<summary><strong>Connecting GLM through Z.ai and configuring deep-research separately</strong></summary>

You need your own compatible API access. Replace `/path/to/Heather` with the absolute path to your checkout. Pick models available on your plan. The identifiers below, including the `[1m]` suffix, come from a verified configuration. Check whether the model assigned to `frame` can accept images before sending any.

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "https://api.z.ai/api/anthropic"
  },
  "apiKeyHelper": "/path/to/Heather/app/heather/ai_key.py",
  "models": {
    "chat": "glm-5.3-flash[1m]",
    "deep": "glm-5.4[1m]",
    "nerves": "glm-5.3[1m]",
    "frame": "glm-5.3-flash[1m]"
  }
}
```

1. Set `ZAI_AUTH_TOKEN` in your local `config/secrets.env`. The [template](config/secrets.env.example) lists the variable names. Limit access with `chmod 600 config/secrets.env`.
2. Run `python3 -IB app/heather/ai_key.py --check`. The [helper](app/heather/ai_key.py) reports whether the field is populated without calling the API. For a normal request it checks that `claude` launched it.
3. Restart Heather and ask a short, non-sensitive question. If your standard login works and this configuration fails, check the API address, helper path, plan and exact model identifiers. The `models` object assigns roles. Heather passes the remaining fields, including `env` and `apiKeyHelper`, to the client via `--settings`.
4. The installed [deep-research](modules/deep-research/research.py) module has its own `heather/modules/deep-research/config.json`. With an empty `backend` it uses its own settings, defaulting to `opus` and `haiku`. To share access, set `backend` to the absolute path of `config/claude-backend.json`. The module uses `deep` for the main analysis and `nerves` for quick steps.

`bin/heather-ctl usage` reports token counts and session size. The [Z.ai quota check](app/heather/quota.py) requests account limits separately. Budget for background calls including diary entries, event reviews and research you assign.

</details>

### Fast search with E5

The [installer](scripts/install-memory-model.sh) downloads the tokenizer and quantized ONNX model for `intfloat/multilingual-e5-small` at revision `6a0d452`, checks SHA-256 and saves both under `heather/state/memory-model/`. You need `curl`, `sha256sum` and Python with `venv`. The examples use a dedicated environment at the project’s default path. Check package compatibility before installing into an existing environment.

```bash
venv="$HOME/.local/share/heather/speech/.venv"
test -x "$venv/bin/python" || python3 -m venv "$venv"
"$venv/bin/python" -m pip install numpy onnxruntime tokenizers
bash scripts/install-memory-model.sh
```

The [local worker](app/heather/memory_embed.py) prefixes questions with `query: ` and records with `passage: `. It truncates input to 256 tokens, averages the non-padding positions and normalizes the resulting vector. For a custom location, set `HEATHER_MEMORY_MODEL` to the directory containing both files and `HEATHER_MEMORY_PYTHON` to the interpreter path before starting Heather. If the default environment is missing and no path is set, E5 uses the application’s Python interpreter.

### Deep search and reranking with Qwen3

Start with **Embedding** to search indexed records by meaning. Add **Reranker** to refine the order of shortlisted passages. E5 and Qwen use different vector spaces. Allow time to build the separate Qwen index on an existing collection.

<details>
<summary><strong>Installing Qwen3-Embedding-4B and Qwen3-Reranker-0.6B and checking the files</strong></summary>

The example uses the environment from the E5 step and the `hf` client from `huggingface_hub`. Choose a PyTorch build suitable for your platform if you plan to rerank results. The two weight files occupy about 2.50 and 1.19 GB respectively. Allow additional space for libraries, caches and indexes.

- **Embedding** requires a compatible `llama-server` build from llama.cpp. Check `command -v llama-server`. It must support `--embedding`, `--pooling last` and a Unix socket path in `--host`. Heather starts the server on a temporary local socket.
- **Reranker** runs in a separate Python process. Keep `config.json`, `tokenizer.json` and `tokenizer_config.json` from the model directory alongside `model.safetensors`. For each question and passage pair the worker compares the scores for `yes` and `no` and returns a number. It loads the weights locally.

```bash
umask 077
venv="$HOME/.local/share/heather/speech/.venv"
"$venv/bin/python" -m pip install huggingface_hub torch transformers safetensors
"$venv/bin/hf" download Qwen/Qwen3-Embedding-4B-GGUF Qwen3-Embedding-4B-Q4_K_M.gguf \
  --revision b6feb6387e00ec0492c0b1b97b9e6ec22cf26d74 \
  --local-dir heather/state/memory-model
"$venv/bin/hf" download Qwen/Qwen3-Reranker-0.6B \
  --revision c97ad572749d5203e6c46b4ff7e518c223b87219 \
  --local-dir heather/state/memory-model/Qwen3-Reranker-0.6B
sha256sum -c <<'SUMS'
2b0cf8f17b4c723c27303015383c27ec4bf2d8314bb677d05e920dd70bb0f16b  heather/state/memory-model/Qwen3-Embedding-4B-Q4_K_M.gguf
27cd75a405b9c1b46b59abfd88aaa209e6fed2a1972cde9b70e7659537c5e65b  heather/state/memory-model/Qwen3-Reranker-0.6B/model.safetensors
SUMS
```

Continue once both checks pass. The [loader](app/heather/memory_engine/models.py) verifies the checksums of the weight files before use. It requires regular files and rejects symbolic links. A different quantization or revision with the same filename will fail the checksum check. Use Python 3.11 or newer for `hashlib.file_digest`.

Copy the [example configuration](config/memory-engine.example.json), preserving an existing file.

```bash
cp -n config/memory-engine.example.json config/memory-engine.json
```

Check `llama_server` (default `/usr/bin/llama-server`), `embedding_file` and `ranker_folder`. If the reranker uses a separate environment, add a `ranker_python` string with the absolute path to its `bin/python`. The `cpu` backend works without CUDA. For `cuda` you need a compatible driver, llama.cpp build and PyTorch installation.

</details>

**Enable the features in the UI.** In regular mode open **Настройки → Память и расход** (Settings → Memory and usage). All six adaptive search switches start off on a fresh profile. Enable **«Адаптивный поиск памяти»** (Adaptive memory search), then **«Глубокий поиск Qwen»** (Deep Qwen search) and **«Повторное ранжирование»** (Reranking) if you have the second model. Linked records, consolidation and quality measurement have individual switches. Downloading weights leaves these settings unchanged.

<details>
<summary><strong>Performance, resource limits, automatic selection and index size</strong></summary>

These values come from the [example JSON](config/memory-engine.example.json). They are admission thresholds and time budgets. Actual speed depends on the machine, current load and index coverage.

| Settings | Effect |
| --- | --- |
| `dimensions`, `model_context` | Qwen returns 2,560 components. The index uses the first 512, 1,024 or all 2,560 with normalization. The example uses 1,024 dimensions and a 1,024-token local model window. Changing dimensions requires a matching index. |
| `cpu_threads`, `batch`, `max_load` | Two threads and up to four items per batch. A one-minute load average above 0.65 × the number of logical CPUs defers or skips heavy inference. |
| `min_ram_mib`, `min_cpu_start_ram_mib`, `min_vram_mib` | Available RAM must meet the 3,400 MiB threshold, raised to 4,800 MiB when starting on CPU. Starting on CUDA also requires at least 4,300 MiB of free VRAM. |
| `idle_seconds`, `refresh_seconds` | After 60 idle seconds a heavy model can unload. Background refresh uses a 90-second interval. Voice takes priority. At most one of the two Qwen models is active at a time. |
| `fast_seconds`, `exact_seconds`, `deep_seconds`, `background_seconds` | The time budgets for fast, precise, deep and background operations are 1.5, 7, 9 and 35 seconds respectively. |
| `chat_bound`, `recall_bound` | Chat and explicit memory requests have separate limits of 1,400 and 2,600. The code estimates size conservatively from UTF-8 bytes, including metadata. The actual model token count can differ. |

To approximate the verified setup, keep `heavy_explicit_only` and `rerank_precise_only` enabled. Set `recall_auto_deep`, `recall_selection_v2` and `graph_focus_only` to `true` in the example. This allows `recall` to expand incomplete searches about the past, consider paraphrases and numerical constraints, and follow links from a specific record in explicit deep mode. Automatic expansion skips reranking and graph traversal. On a resource-constrained machine, start with the standard example and request deep search manually.

See the [option loader](app/heather/memory_engine/options.py), [mode selection](app/heather/memory_engine/service.py) and [result selection](app/heather/memory_engine/retrieval.py).

</details>

### Microphone, phone and voice

Audio from the microphone or paired phone is processed on the computer. [Silero VAD](app/heather/listen_worker.py) detects speech in 32 ms frames at 16 kHz. After about a second of silence Heather checks whether the utterance is complete. An unfinished sentence can extend the pause to 2.5 seconds. Whisper transcribes speech. [Filters](app/heather/listen_logic.py) screen out noise, mark uncertainty and account for your vocabulary. The conversation receives text.

<details>
<summary><strong>Installing Whisper, running on CPU, managing pauses and enabling speech synthesis</strong></summary>

For the Linux microphone you need `parec` and `pactl` with PulseAudio or a compatible PipeWire server. Use the environment from the E5 step. The final command downloads the model separately. During conversation the recognizer reads local files.

```bash
venv="$HOME/.local/share/heather/speech/.venv"
"$venv/bin/python" -m pip install faster-whisper numpy onnxruntime
"$venv/bin/python" -c 'from faster_whisper.utils import download_model; print(download_model("large-v3-turbo"))'
```

The [listener](app/heather/listen.py) looks for `large-v3-turbo` under `~/.cache/huggingface/hub` by default. For a different layout set `whisper_python` to the interpreter, `hf_hub` to the cache or `model` to a directory containing `model.bin` and the rest of the faster-whisper files in `config/listen.json`. Phone-specific overrides go in the `phone` object.

The default is CUDA with `float16` and a 2,600 MiB free VRAM check. This `config/listen.json` example uses the CPU, which may increase latency.

```json
{
  "device": "cpu",
  "compute_type": "int8"
}
```

- `bin/heather-ctl mode voice` starts voice chat. Use `bin/heather-ctl hold` for a longer pause and repeat the command when you are ready to continue. `bin/heather-ctl send-now` sends the speech collected so far. `bin/heather-ctl hush` interrupts playback. Use `bin/heather-ctl mode text` to return to text.
- [Speech synthesis](app/heather/voice.py) sends the text to be spoken to ElevenLabs with model ID `eleven_v4_turbo`. Set your own `ELEVENLABS_API_KEY` and `ELEVENLABS_VOICE_ID` in `config/secrets.env`. Install `ffmpeg` and `mpv` for audio handling. Empty credentials leave synthesis disabled.
- The separate [ears module](modules/ears/ears.py) analyzes clips from system audio or the microphone. It selects an available model from `large-v3`, `medium`, `small` and `base` based on free video memory. Installing only `large-v3-turbo` leaves that list empty.

</details>

### One image or a series

When [image-gen](modules/image-gen/) is installed, generation sends your prompt and selected references to Polza.ai. The [module defaults](modules/image-gen/imagegen.py) are `openai/gpt-image-2.5-flare` and `1K`. Check model availability, price per result and limits with your provider.

| Request, translated from Russian | Expected result |
| --- | --- |
| “A single collage of three scenes at the lake” | One composition via `generate_image`. |
| “Three separate lake shots, morning, afternoon and evening” | Three independent results. `generate_images` accepts up to eight entries per call. |
| “Try different angles and poses” | A series. For this open-ended request Heather chooses between two and eight images. |
| “More” immediately after a series or “one more” | The first continues the series. The second asks for one new image. |

The [quantity parser](app/heather/drawing.py) counts separate results. [File inspection](app/heather/visual.py) can check size, aspect ratio and nearly uniform frames. With compatible `model.safetensors` weights and processor files in `heather/state/clip-local/`, [local CLIP scoring](app/heather/visual_clip.py) can estimate similarity to the prompt. It needs PyTorch, Transformers and Pillow in the core Python environment. A high similarity score cannot verify details, lettering or object counts. Check which files are ready before retrying a paid generation.

## Modules

[modules/](modules/) contains 14 optional extensions. The installer checks a module, runs its tests, copies it into the local profile and grants the permissions listed in its manifest. Install only trusted code. To try timers, stop the app and run this from the repository root

```bash
bin/heather-module install modules/heather-timers
```

Ordinary timers work while the PC is awake. Waking a Linux PC from sleep requires systemd, RTC support and a separate [installer](scripts/install-wake.sh) and [helper](scripts/heather-wake). Review both first. Installation requires administrator privileges and changes system services. Profile setup leaves these scripts untouched.

Restart Heather and ask for a reminder to check the tea in five minutes. Other extensions use the same installer. Search, image generation, music, screen interaction and hardware controls may require extra programs, accounts or keys. For `image-gen` put your own Polza.ai key in `~/.config/heather/secrets/image-gen.key` with permissions `600`. Generation may incur charges. The `hands` module can control input across the graphical session. Review each `manifest.json` and the code before installing.

<details>
<summary><strong>All 14 modules and browser access</strong></summary>

| Module | What it does |
| --- | --- |
| [heather-timers](modules/heather-timers/) | Timers and reminders. Check the time zone and whether the PC is awake. |
| [ad-calendar](modules/ad-calendar/) | A placement calendar, deadlines and completion records for your channels. |
| [deep-research](modules/deep-research/) | Find and compare sources on assigned topics. Check the module’s own provider settings. |
| [youtube-study](modules/youtube-study/) | Include relevant videos with available subtitles in assigned research. |
| [image-gen](modules/image-gen/) | Paid image generation and editing with reference images. |
| [ears](modules/ears/) | Analyze audio from apps or the microphone. Transcription uses local models. |
| [music-player](modules/music-player/) | [Personal radio, queue, playlists and music preferences](#music-player-and-personal-radio). |
| [work-watch](modules/work-watch/) | Screen captures and OCR with permission. Check what is visible on screen. |
| [point-overlay](modules/point-overlay/) | Highlight a region above Wayland windows. |
| [hands](modules/hands/) | Control windows, keyboard and mouse across the desktop session. |
| [presence-snapshot](modules/presence-snapshot/) | Capture a camera frame on request with user consent. |
| [wallpaper-keeper](modules/wallpaper-keeper/) | Manage desktop wallpaper. |
| [moex-data](modules/moex-data/) | Public Moscow Exchange data and a configurable watchlist. |
| [gearcube-guard](modules/gearcube-guard/) | Monitor a compatible Gearcube device. |

[Firefox integration](app/heather/firefox.py) lives in the core. Heather asks for permission to connect or start the browser and manages her own tabs over a local WebDriver BiDi connection. Some work-site actions use a [separate configuration example](config/browser-work-sites.example.json). Website access and page contents can be sensitive. Start with a public page that needs no login.

</details>

## Music player and personal radio

The [player](modules/music-player/) plays audio on your computer. Ask for a specific recording, queue music for the evening or let personal radio choose the next track. Heather uses your feedback to adjust recommendations to your activity and makes room for conversation while music is playing.

> “I’m editing a video. Play quiet instrumental music for forty minutes. I’ll mark the tracks I like.”

Heather can send the player the tags “work” and “instrumental” through `music_context`, start radio and set a 40-minute sleep timer once playback begins. Context duration and stop time are independent. Click **«Зашло»** (Liked it) below the chat when you enjoy a track. If you just want a change of mood, say “Try a different direction without a dislike.” Radio can reorder upcoming tracks while keeping the current recording eligible for future sessions.

### Install and check the player

Prepare your profile following [First run](#first-run), stop Heather and run the commands from the project root. The player uses `mpv` for playback, `yt-dlp` for search and audio retrieval, and `pactl` and `parec` with PulseAudio or a compatible PipeWire server. The optional `playerctl` utility helps detect another active player through MPRIS.

```bash
command -v mpv yt-dlp pactl parec
bin/heather-module install modules/music-player
python3 -B heather/modules/music-player/tools.py --ui status
```

The first command should print paths to four programs. The final command returns local status as JSON. Expect `"ok": true` and `"playing": false` before starting music. Start Heather in regular mode and ask for a familiar recording by artist and title. Direct requests work without prior likes.

During playback the [player panel](app/heather/music_panel.py) appears below the chat with the title, position and duration. Its buttons let you change tracks, pause playback and rate recordings. Three sliders separately control music volume, Heather’s voice and the background level while she speaks. [Panel commands](modules/music-player/ui.py) run locally without a language model request.

### What to ask for

| Example request, translated from Russian | Player behavior |
| --- | --- |
| “Play some music” | When idle, `music_play` enables radio and requests the next track. Manual requests come first. Initial selection can take time. |
| “Play this recording once” | Heather can pass `loop=false` for a title or YouTube link. A direct request loops by default when radio is off. With radio on, selection continues after one play. |
| “Add this to the queue and show me what’s next” | `music_queue` inserts the item after earlier manual requests and before radio tracks. When stopped, use `music_next` to start the queue. |
| “Go back to the previous track” | `music_prev` can go back through up to 20 tracks. The current track moves to the front of the queue. Going back does not count as a skip. |
| “Save what’s playing and the queue as Editing” | `playlist_save` stores the list. Saving under the same name replaces it. |
| “Make a playlist of 12 quiet tracks for work. Call it Focus” | `music_build_playlist` searches and saves a selection without starting playback. Ask to play Focus so `playlist_play` replaces the queue and starts its first track. |
| “Turn off radio and keep my tracks” | `music_autoplay` with `on=false` removes radio suggestions from the queue. The current track and manual requests remain. |
| “Stop the music” | `music_stop` fades out playback, closes the player, turns off radio and clears the sleep timer. Manual requests stay in the queue. |

<details>
<summary><strong>From a chat request to playback, queues and saved playlists</strong></summary>

1. For a chat request Heather selects one of the module’s 23 [MCP tools](modules/music-player/tools.py). The [player](modules/music-player/player.py) checks for screen recording, voice chat and other active audio streams before starting.
2. For a known ID the player first looks for a local file. For a text request it checks up to three YouTube results through `yt-dlp`. You can specify a YouTube URL or video ID. The player filters out live streams and recordings longer than three hours. If the primary source is unavailable, some requests can fall back to a SoundCloud search with title and duration checks. The player accepts direct links only to YouTube.
3. `mpv` plays the file without opening a window. The player checks that the process responds over a local socket and has an audio stream in PipeWire. It allows up to 18 seconds for startup after the file is available. [The core checks for confirmation](app/heather/outcomes.py) before reporting success.
4. A background process monitors track completion, the queue, volume and the timer. It can prepare the next track while the current one plays. The panel reads `state/now.json`, updated roughly once per second during playback.

The queue holds up to 100 entries. A playlist stores titles and identifiers or queries. Saving it alone does not guarantee that every track is available offline. You can keep up to 50 named lists, inspect them with `playlist_list` and remove one with `playlist_delete`. Automatic playlist building takes a target of 3–40 tracks, defaulting to 15. If the search budget runs out, Heather reports how many tracks qualified.

</details>

<details>
<summary><strong>How radio picks the next track and when it calls an AI model</strong></summary>

The [radio rules](modules/music-player/radio.py) run locally. The player filters out unsuitable recordings and ranks eligible candidates using preferences and recent history.

- **Discovery.** Liked artists and tags provide starting points. The [recommendation module](modules/music-player/recommendations.py) can use MusicBrainz to identify an artist and ListenBrainz to find related artists and recordings by tag. Other candidates come from artist searches, past likes and the local library.
- **Verification.** Single-track radio selects recordings between 2 and 12 minutes long. Filters aim to exclude full albums, compilations, trailers and tutorials. Matching considers title, artist, duration and signs of an alternate version. Recording IDs and normalized titles help detect duplicates across uploads.
- **Variety.** Automatic selection excludes repeats from the last seven days. An artist may appear at most twice in a row and three times in a 12-track window. Standard radio favors discovery every third selection. Direct requests and queue additions have a separate 72-hour repeat check. For an explicit request to repeat that specific track, Heather can use `repeat=true`. The `loop` setting controls looping the current track.
- **Buffer.** Standard radio aims for around 35 minutes of prepared music with a limit of 18 radio tracks. Refill speed depends on connectivity and available candidates. Turning off radio or changing context discards outdated selection results. Simply clearing the queue leaves radio free to refill it if still enabled.

**Extended mode** is enabled by setting `radio_similarity_trial` to `true` in `heather/modules/music-player/state/config.json`. The verified deployment uses this mode. A clean installation without that field uses standard selection. Extended mode uses ListenBrainz Labs and Soundalike for similar recordings and Deezer for metadata, discographies and related artists. It checks for repeating pairs of artists and favors switching to ready files while replenishing the buffer in the background.

When matching a recording to search results is difficult in extended mode and at least four radio tracks are ready, the background process can call the [catalog assistant](app/heather/catalog_match.py). The `nerves` model receives metadata for the target recording and up to four candidates, including titles, durations and artist or channel names. It can select a candidate or decline. The module verifies the metadata again. This call can consume tokens. Set `radio_claude_catalog_matching` to `false` in the same file to disable it.

</details>

<details>
<summary><strong>How the player learns your taste and interprets skips and dislikes</strong></summary>

The player has its own [preference profile](modules/music-player/prefs.py) in `heather/modules/music-player/state/taste.json`. It persists across chat sessions. Calculating music preferences works without E5 or Qwen.

| Action | Effect on recommendations |
| --- | --- |
| **«Зашло»** (Liked it) or `music_like` | A strong positive signal for the current or last track. You can add your own tags and a note. |
| **«Не зашло»** (Didn’t like it) or `music_dislike` | Excludes the recording from radio. Press Next if you also want to switch immediately. Explicitly ask to exclude the entire artist to use `scope="artist"`. |
| “Next” | The fraction heard matters. An early skip has more negative weight. Finishing a track gives a modest positive signal. |
| “Skip without rating” | `music_next` with `reason="neutral"` changes tracks without recording a taste signal. |
| “Try something completely different” | `reason="variety"` reduces the priority of the current direction for the next hour without blocking the artist. |

Rating the same recording again replaces its previous explicit rating. General preference weights start at +3 for a like, −4 for a dislike, +0.5 for a finish and −0.5 for a skip. Contributions halve after 30 days. Radio also scores each listening event separately. For example, pressing Next a quarter of the way through a track scores −1.6, while doing so three quarters through scores 0. Explicit feedback takes priority over an implicit signal for the same play.

**Context helps distinguish activities.** Different music may suit video editing and a quiet evening. Heather can use `music_context` to set temporary tags for 10–720 minutes, defaulting to three hours. Changing tags refreshes the radio buffer while preserving manual requests. The player considers time of day, weekends and the sleep timer. With compatible compositor protocols, the [desktop sensor](modules/music-player/desk.py) adds the active application class and an idle flag after three minutes without input. It does not read window titles, individual keystrokes or conversations.

With at least three signals in similar conditions, the player adds twice the context-specific weight to the general artist and tag weights. Until then, time and activity hints guide selection. Ask Heather what she has learned about your music taste. The `music_taste` summary reports ratings, changes in preferences and the share of repeats.

**Starting with your own ratings.** If the file is missing, the module initializes two sample ratings. For a blank profile, create `heather/modules/music-player/state/taste.json` after installing the module and before first use. Preserve any existing file with your ratings.

```json
{"likes": [], "dislikes": [], "events": []}
```

Request a specific recording by a known artist and mark it if you enjoy it. Radio needs at least one recognized, eligible artist with a like. A compilation channel may not count as an artist.

</details>

<details>
<summary><strong>When music fades, pauses and resumes</strong></summary>

- **Heather reads a reply aloud.** After 0.5 seconds of speech, music fades to 30% of the chosen level. At volume 40 the background drops to 12. It starts returning to 40 after 1.5 seconds of silence. This setting is independent of the main volume.
- **You start a video or call.** The [level check](modules/music-player/audio_levels.py) can measure a 100 ms sample from an output stream in memory. By default, 1.5 seconds of continuous audio from another app triggers a fade and pause. Four quiet seconds allow playback to resume. Short notifications are filtered out. A prolonged automatic pause can end the session after three hours.
- **Voice chat, walk mode or screen recording.** Voice modes pause music by default until the mode ends. When the player detects screen recording, it blocks a new start and pauses existing playback. A manual pause via `music_pause` takes priority. Use the button or ask Heather to resume with `music_resume`.
- **Sleep timer.** During playback `music_sleep` accepts 1–600 minutes. The countdown continues while paused. Set it to `0` to cancel. It controls only music and leaves regular reminders unchanged.

`music_volume` saves the selected level for future sessions. Music volume defaults to 45 and is capped at 80. Ask Heather for the player status to run `music_status`. If playback did not resume, check the pause reason, chat mode, timer and audio stream. `music_duck` reports automatic pause settings. `music_duck_voice` reports speech attenuation and voice chat pause settings. Use `music_voice_mode` to check whether the player detected voice mode.

</details>

<details>
<summary><strong>Local music and history, network activity and troubleshooting</strong></summary>

- In `heather/modules/music-player/state/`, `player.json` holds the queue, `playlists.json` saved lists, `history.json` playback history, `taste.json` feedback, `context.json` temporary tags and `config.json` settings. A separate playback history lives in `heather/tmp/music-player/plays.json`.
- Ready audio files remain in `heather/tmp/music/` and can be reused without a new download. The default `library_max_gb` target is 6 GB. Above the limit, cleanup removes the least recently played files first. It protects the current track, queued files and prepared reserves. A separate rule removes unfinished downloads older than a day.
- External services can receive search queries, artist names, titles, music tags and identifiers. The catalog assistant receives candidate metadata without audio files or your full taste profile. Even while idle, the module may prepare two starter tracks on the first tool request or after playback stops. This can cause network activity without playing audio.
- If radio is waiting, check `radio_buffer` (radio tracks on disk), `radio_ready_seconds` (seconds of prepared queue) and `radio_retry_seconds` (time until the next attempt) in the `--ui status` output. For an empty buffer, check source availability, recognized artists with likes and repeat limits. Status information and logs may contain titles and personal notes.

</details>

## Android

Use JDK 17, Android SDK 34, Python and Pillow. Set `ANDROID_HOME` to the SDK location. From the repository root, run

```bash
(cd android && ./gradlew :app:assembleDebug)
```

Install `android/app/build/outputs/apk/debug/Heather-debug.apk` on Android 10 or later. In regular desktop mode, go to settings and click **«Сопрячь телефон»** (Pair phone). Scan the one-time QR code in the app. Start with both devices on a trusted local network that allows connections between clients. Access can be revoked in settings.

LAN pairing works without the optional [Rust tunnel](tunnel/) for remote access. Check its source with `(cd tunnel && cargo check --locked)`. Gradle picks up a separately built ARM64 executable at `tunnel/target/aarch64-linux-android/release/heather-tunnel` when building the APK.

<details>
<summary><strong>Home network, outgoing messages and remote access</strong></summary>

- **Pairing.** The [computer](app/heather/phone_link.py) issues a single-use code valid for 10 minutes. The QR code carries connection details and the certificate fingerprint. For manual entry compare the fingerprints on both screens. After pairing the phone checks the pinned TLS fingerprint and the PC verifies the device token against its stored hash.
- **On the LAN.** The [client](android/app/src/main/java/io/github/helpfreedom/heather/Link.java) discovers the PC over UDP `8797`. The [server](app/heather/phone.py) accepts the main TLS connection on TCP `8795`. In home-only mode the app waits for Wi-Fi or Ethernet. A matching network name alone cannot guarantee communication between clients.
- **After a disconnect.** The phone’s [outbox](android/app/src/main/java/io/github/helpfreedom/heather/Outbox.java) waits for acknowledgment of each outgoing item. Check delivery status after reconnecting before resending. Drafts and the queue belong to a pairing. Check connectivity before replacing that pairing.
- **Away from home.** The **«Везде»** (Everywhere) mode uses iroh directly or through a relay. On the PC the tunnel forwards to `127.0.0.1:8796`. Build the desktop side with `(cd tunnel && cargo build --release --locked)` and place the executable `tunnel/target/release/heather-tunnel` at `bin/heather-tunnel`. The phone needs an APK built with the ARM64 binary. Keep the LAN ports closed to the public internet.

If the phone cannot reach the PC, check for a regular Heather session, run `bin/heather-ctl phones` and inspect local firewall rules, guest network client isolation and VPN routing. `bin/heather-ctl pair` displays a fresh QR code. If you lose the phone, revoke access in settings or run `bin/heather-ctl revoke ID` with the device identifier from `phones`.

</details>

## Privacy and verification

`scripts/prepare.py` creates missing files and preserves local edits. The main repository ignores `heather/` and local configuration. Regular mode creates a separate Git repository inside `heather/` for memory. Keep it local. Deleted notes may remain in its history. Keep working directories, pairing codes, keys and logs private.

The app sends prompts and retrieved context to your configured model. Voice, image generation and search can use external services. The app runs with your operating system account's privileges. Command checks do not provide full isolation. Choose data, modules and permissions accordingly.

### Where data goes

| Component | On your devices | What can travel over the network |
| --- | --- | --- |
| Chat, profile and memory | `heather/persona.md`, `heather/state/heather.db`, `heather/state/prefs.json`, diary, notes and indexes | The model client receives instructions, relevant profile content, messages, attachments, retrieved records and tool results. |
| E5, Qwen, Whisper, CLIP | Inference runs on the PC after installation. The voice chat worker handles audio in memory. | Installation downloads models and packages. Transcripts and selected passages may be included in the chat model request. |
| Speech and images | Settings, local credentials and output files | ElevenLabs receives text and a voice ID. The generation service receives prompts and selected images. |
| Browser, screen and camera | Permissions and feature state | Sites receive requests. Extracted text and frames can reach the model used for analysis. |
| [Music](#music-player-and-personal-radio) | History, queue, audio files, ratings and tags | Music catalogs and audio sources can receive queries and recording details. When model-assisted matching is enabled, the model can receive candidate titles and durations. |
| Phone | Pairing data, drafts and the queue on the device | The PC receives messages, audio and uploaded files. Further processing depends on the features you enable. |

`bin/heather-ctl new-session` starts a fresh session while preserving history and memory. To delete a time range from the conversation, the [control utility](bin/heather-ctl) offers `forget` with a count preview. Review diary entries, notes, attachments, local Git history, backups and provider policies separately. Share a clean source checkout and use anonymized examples in reports.

## Diagnostics

Run these commands from the repository root with a regular instance running. The last three require adaptive search. They exercise memory retrieval independently of the chat model. “Quiet Orbit” is an example. Empty results are expected for a fresh profile. Substitute a topic already discussed in your test chat.

```bash
bin/heather-ctl status
bin/heather-ctl health
bin/heather-ctl usage
bin/heather-ctl memory status
bin/heather-ctl memory diagnose fast "Тихая орбита обложка"
bin/heather-ctl memory diagnose deep "Какой снимок выбрали для заставки?"
bin/heather-ctl memory compare "Какой снимок выбрали для заставки?"
```

In `memory status` start with `enabled`, `ready` and `features`. Then check `e5_index` and `qwen_index` for the sizes of available indexes. In `diagnose` and `compare`, `route` gives the selected mode, `actual` the mode used, `reason` the decision and `fallback` the reasons for a simpler search. In `metrics` check `e5_used` and `qwen_used`. The IDs in `selected` and `candidates` help explain which records entered the context and which were filtered out.

<details>
<summary><strong>Why a model did not load or a record was missed</strong></summary>

| Symptom | What to check |
| --- | --- |
| No window or reply | Check the desktop session, running Heather process, `claude` on that process’s path and account access. Use `bin/heather-ctl --dev status` for the development instance. |
| `enabled` is false and `search` is `legacy` | Basic search is active. Enable adaptive search for additional modes. |
| `deep_available_locally` or `reranker_available_locally` is false | Check executable, weight and tokenizer paths. A positive status confirms file availability. Checksum verification and startup are separate checks. |
| `loaded_model` is `null` | Normal after idle time. Check `actual` and `metrics` for a specific query. |
| `qwen:empty_index` or `qwen:partial_index` | Allow background indexing time. Check `paused`, `qwen_scope_indexed` and `qwen_scope_total` when present. |
| `weights_checksum` | Compare SHA-256 and revision against the installation steps. Check for interrupted downloads. |
| `cpu_start_ram_budget`, `ram_budget`, `cpu_budget`, `vram_budget` | Free resources or choose a suitable CPU/CUDA backend. Check `warning`. |
| `voice_priority`, `model_preempted`, `heavy_slot_busy` or `timeout` | Retry after the conversation or another heavy operation finishes. Heather retains lighter search options when Qwen is unavailable. |
| No input or speech output | Check `pactl get-default-source`, local Whisper files, chat mode and ElevenLabs credentials individually. |

`bin/heather-ctl memory pause` and `bin/heather-ctl memory resume` control adaptive memory background work. `bin/heather-ctl memory reindex` queues a full rebuild of the deep index when deep search is enabled and the model is available. It preserves source messages. A rebuild can take time.

</details>

Run the core tests without starting the desktop app

```bash
(cd app && python3 -B -m unittest discover -s tests -t . -q)
```
