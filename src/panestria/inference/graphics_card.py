"""The graphics card of this computer, for the local model. Only Nvidia's first card, and only if the owner says yes.

Looking is not enough: after an update of the driver, a card is listed and still cannot compute until the computer is
restarted. So ``problem`` asks the driver, and ``seen`` only reads the list, which costs less.
"""

from __future__ import annotations

import subprocess

from panestria.contracts.hardware import Accelerator
from panestria.contracts.inference import InferenceUnavailable
from panestria.inference import runtime
from panestria.resources.admission import CARD_GIB


def seen() -> Accelerator | None:
    """The card with its memory at this moment, or None."""
    command = ["nvidia-smi", "--id=0", "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"]
    try:
        answer = subprocess.run(
            command, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=3, check=True,
        )  # fmt: skip
        name, total, free = answer.stdout.strip().rsplit(", ", 2)
        return Accelerator(vendor="nvidia", name=name[:80], total_gib=int(total) / 1024, free_gib=int(free) / 1024)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def can_be_offered() -> Accelerator | None:
    """The card, if the model fits into it and every file is there. The driver is not asked yet."""
    card = seen()
    if card is None or card.total_gib is None or card.total_gib < CARD_GIB:
        return None
    try:
        runtime.card_files()
    except InferenceUnavailable:
        return None
    return card


def problem() -> str | None:
    """Why the model cannot use the card now, as a code. None: it can."""
    try:
        runtime.card_files()
        runtime.require_gpu_driver()
    except InferenceUnavailable as reason:
        return reason.code
    # After an update, a part of the driver can still compute while its memory cannot be read. Then every question would
    # be refused, because nobody knows whether there is room.
    if (card := seen()) is None or card.total_gib is None:
        return "gpu_initialization_unavailable"
    return "gpu_memory_too_small" if card.total_gib < CARD_GIB else None
