# Ollama without the GPU files

Plan item E34 of [the efficiency plan](../project/EFFICIENCY-PLAN.md). This is optional. It is for a computer on which
**nothing** uses Ollama with an Nvidia GPU.

Unless you choose the graphics card, Panestria runs its local model on the CPU, with the Ollama files of the computer.
Almost all of them are only for GPUs:

| Ollama 0.7.1, Linux x86-64 | Size |
|---|---|
| `/usr/local/lib/ollama/cuda_v11` and `cuda_v12` | 3,341 MB |
| Everything else, with `/usr/local/bin/ollama` | 37 MB |

## Before you delete them

- **Every program on this computer loses the GPU for Ollama,** not only Panestria. Models then run on the CPU, without
  an error message.
- **Do not do this if Panestria may use the GPU,** now or later (`panestria model graphics-card on`). It
  refuses the card without these files.
- **Finish or cancel open work that pins its model:** local Build plans, repair drafts and research drafts with a
  `model_manifest_file` in their settings. The pinned identity covers these files, so it is no longer valid without
  them. Such work then stops with `model_manifest_mismatch`. A repair draft that stops this way cannot be tried again,
  and a research run uses up its request.

## Delete them

Stop Panestria's server first. Then check the version, and that these are the two folders:

```bash
ollama --version
```

```bash
ls -d /usr/local/lib/ollama/cuda_*
```

```bash
sudo rm -r /usr/local/lib/ollama/cuda_v11 /usr/local/lib/ollama/cuda_v12
```

## Afterwards

1. Start the server again and ask a question. Ask needs nothing else, also with
   [`pin_model_manifest`](../testing/PINNED_LOCAL_MODEL_MANIFEST.md): it reads the identity at every start.
2. If your settings for plans, repairs or research have a `model_manifest_file`, export the identity again. The guides for
   [plans](../testing/LOCAL_BUILD_MODEL_PINS.md) and [research](../testing/LOCAL_RESEARCH_MODEL_PINS.md) have the
   command. It needs a server that runs with `pin_model_manifest`, and the name of a new file, because it never
   overwrites one. Put that name into the settings. Only then start such work again.
3. If you use Ask with your personal profile, [qualify it](../testing/QUALIFIED_PROFILE_SERVICE.md) again.

To get the files back, install version 0.7.1 of Ollama again, and repeat these steps. Panestria is tested with this
version. The usual installer takes the newest one unless you name another. An update of Ollama also brings the folders
back.
