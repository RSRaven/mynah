---
title: Models
description: Pick a speech model, or add your own model file.
sidebar:
  order: 2
---

Pick a model in **Settings → Models** (or the tray model menu). Each row has its size and
**Download**, **Use** and **Remove** buttons. Models live in the shared Hugging Face cache.

| Model | Size | Notes |
|---|---|---|
| `parakeet-tdt-0.6b-v3` (default) | ~0.7 GB | fast, punctuated, GPU or CPU; 25 European languages |
| `large-v3` | ~3.1 GB | best Whisper accuracy; needs ~7 GB VRAM |
| `large-v3-turbo` | ~1.6 GB | fast, near-large accuracy |
| `large-v3-turbo-q5_0` | ~0.6 GB | quantized turbo, low VRAM |
| `medium` | ~1.5 GB | low-VRAM fallback |
| `small` | ~0.5 GB | CPU / minimal |

## Parakeet (default)

New installs use Parakeet. An existing config keeps its saved model.

- It runs on [transcribe.cpp](https://github.com/handy-computer/transcribe.cpp). Mynah downloads
  its small engine pack the first time you use it.
- It uses the **Backend** setting: Vulkan on a PC GPU, Metal on a Mac, CPU otherwise.
- It finds the language itself and cannot pin one. **I'm speaking** is grey while it is active.
  Pick a Whisper model to pin a language.
- Multilingual dictation works with it.

## Your own model file

**Settings → Models → Add a model file…**

- A `.bin` file runs on whisper.cpp. A `.gguf` file runs on transcribe.cpp.
- Mynah does not copy the file. It saves the path in `custom_files` under `[model]`.
- **Forget** only removes it from the list. Mynah never deletes your file.
- A moved or deleted file shows **file not found**.
- A file that fails to load shows the error. Mynah keeps the model you had before.
