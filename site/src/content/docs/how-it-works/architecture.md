---
title: Architecture & pipeline
description: One loop, one runtime — hotkey to text, entirely on your machine.
sidebar:
  order: 1
---

```
[hotkey / wake word] → record mic → Parakeet or Whisper (resident on GPU) → insert text at cursor
```

Mynah records 16 kHz mono audio while the hotkey is held (or after the wake word), runs it
through a resident model, and pastes the result at your cursor. Parakeet runs on
**transcribe.cpp** in its own worker process; the Whisper models run on **whisper.cpp**. The model stays
loaded between dictations for low latency.

The same `whisper.dll` also powers the in-process **language detector** and the **voice-activity
splitter** used for multilingual mode and the wake word — there's no second runtime.

## What's used

- **Engines:** `transcribe.cpp` for Parakeet (GGUF), `whisper.cpp` for the Whisper models
  (GGML). The tiny language check, the VAD and the wake word always use whisper.cpp.
- **GPU backend:** **Vulkan** on any PC GPU (NVIDIA / AMD / Intel), **Metal** on Apple Silicon.
  **CPU** is the universal fallback. See [GPU backends](/mynah/how-it-works/why-whisper-cpp-and-vulkan/).
- **Model:** `parakeet-tdt-0.6b-v3` by default (selectable, see [Models](/mynah/using-mynah/models/)).
  Stays resident in VRAM.
- **Insertion:** clipboard paste by default (restores your previous clipboard), or simulated
  typing.

Read on for [why whisper.cpp + Vulkan](/mynah/how-it-works/why-whisper-cpp-and-vulkan/),
[how the wake word works](/mynah/how-it-works/wake-word/), and the [privacy model](/mynah/how-it-works/privacy/).
