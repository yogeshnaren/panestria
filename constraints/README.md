# Runtime constraints

`runtime.txt` pins every runtime dependency of the `panestria` wheel, with the
SHA-256 of each published file. It is generated from `uv.lock` and never edited:

```bash
uv export --frozen --no-dev --no-emit-project --no-emit-workspace --format requirements-txt -o constraints/runtime.txt
```

CI's quality job regenerates it and fails when it differs, then runs `pip-audit`
over it. An install uses it with `--require-hashes --no-deps` before installing
the wheel with `--no-deps`, so nothing outside the lock is resolved; see
[install from a wheel](../docs/operations/RUNBOOK-AND-RELEASE.md#install-from-a-wheel).
Regenerate it in the same pull request as any `uv.lock` change.

It leaves out the extra `openai` (the OpenAI SDK and two packages that only the SDK
needs). No command or server uses it, only `src/panestria/inference/sdk_provider.py`.
To use that module from an installation, export its packages into another file and
install that one instead of `runtime.txt`, in the same way:

```bash
uv export --frozen --no-dev --extra openai --no-emit-project --no-emit-workspace --format requirements-txt -o /tmp/runtime-openai.txt
```
