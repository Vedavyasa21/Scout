"""Scout Custom Code Feature Hook.

This file is automatically detected and loaded by Scout whenever the assistant is enabled.
You can write your custom code feature here to extend Scout's behavior.

Available Hooks:
1. on_enable():
   Called immediately when `enable` is executed (via `scout enable`, `enable.bat`, or typing `enable`).
   Use this to initialize custom models, connect hardware devices, send webhooks, etc.

2. custom_wake_detector(pcm: bytes) -> bool:
   Called continuously on speech audio buffers (16kHz, 16-bit mono PCM).
   Return True if your custom condition or custom wake phrase is matched to summon Scout immediately.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("scout.custom_feature")


def on_enable() -> None:
    """Executed whenever Scout is enabled.

    Put any custom startup logic here (e.g., lighting effects, hardware cues,
    custom logging, loading machine learning weights, etc.).
    """
    logger.info("Custom code feature enabled!")
    # Example: You can write any custom code here


# Uncomment to add your own detector. Scout's built-in offline wake phrases keep
# working next to it; leaving a stub that always returns False only wastes a
# second microphone stream.
#
# def custom_wake_detector(pcm: bytes) -> bool:
#     """pcm: 16 kHz, 16-bit mono audio of one speech burst. Return True to wake Scout."""
#     return False


def register() -> None:
    """Optional general registration entry point called on import."""
    pass
