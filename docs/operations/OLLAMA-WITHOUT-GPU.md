# Ollama without the GPU files

Plan item E34 of [the efficiency plan](../project/EFFICIENCY-PLAN.md). This is optional. It is for a computer on which
**nothing** uses Ollama with an Nvidia GPU.

Panestria runs its local model on the CPU, with the Ollama files of the computer. Almost all of them are only for GPUs:

| Ollama 0.7.1, Linux x86-64 | Size |
|---|---|
| `/usr/local/lib/ollama/cuda_v11` and `cuda_v12` | 3,187 MB |
| Everything else, with `/usr/local/bin/ollama` | 38 MB |

## Before you delete them

- **Every program on this computer loses the GPU for Ollama,** not only Panestria. Models then run on the CPU, without
  an error message.
- **Do not do this if Panestria may use the GPU,** now or later (`gpu` in a runtime option, or item E3 of the plan).
- **Export the identity of a pinned model again.** It covers these files. Until then, new local Build plans, repair
  drafts and research drafts that pin their model stop with `model_manifest_mismatch`. The guides for
  [plans](../testing/LOCAL_BUILD_MODEL_PINS.md) and [research](../testing/LOCAL_RESEARCH_MODEL_PINS.md) have the
  commands. A repair draft that stops this way cannot be tried again, and a research run uses up its request. So finish
  or cancel open work first. If your Ask settings have [`pin_model_manifest`](../testing/PINNED_LOCAL_MODEL_MANIFEST.md),
  a question that was still waiting cannot be answered afterwards. Ask it again.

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

Start the server again and ask a question. To get the files back, install the same version of Ollama again.

An update of Ollama also brings the folders back. Panestria is tested with version 0.7.1.
