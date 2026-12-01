---
title: Install (Windows)
description: Download and run Mynah on Windows — installer or portable zip.
sidebar:
  order: 1
---

On **macOS (Apple Silicon)?** See [Install (macOS)](/mynah/get-started/install-macos/) instead.

Grab the latest build from the [**Releases**](https://github.com/RSRaven/mynah/releases) page:

- **`Mynah-Setup-X.Y.Z.exe`** — installer (per-user, no admin prompt). Creates Start-menu and
  desktop shortcuts and an optional "run at login".
- **`Mynah-X.Y.Z-portable.zip`** — unzip and run `Mynah.exe`, no install.

:::caution[SmartScreen]
The app is unsigned, so Windows SmartScreen may warn on first run — click **More info → Run
anyway**.
:::

## First run

The first launch opens a short setup screen: Mynah detects your hardware, then downloads the
speech model with a progress bar. The GPU engine (Vulkan, plus a CPU fallback) ships inside the
app, and so does the transcribe.cpp engine for the default model, Parakeet. So only the model
is fetched. After that Mynah lives in the tray and starts quietly.

The tray icon colour reflects state: **blue** idle · **red** recording · **amber** transcribing
· **purple** loading.

Next: [activation modes](/mynah/using-mynah/activation/) · [configuration](/mynah/using-mynah/configuration/).
