"""The speaker volume, set exactly through Windows Core Audio. No dependency.

The volume keys can only step and toggle, so "unmute" could mute and "50 percent"
was impossible.
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

_ENUMERATOR = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
_IENUMERATOR = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
_IENDPOINT_VOLUME = "{5CDF2C82-841E-4546-9722-0CF74078229A}"
_ALL_CONTEXTS = 23
# Positions in the COM method tables (mmdeviceapi.h, endpointvolume.h).
_RELEASE = 2
_ACTIVATE = 3
_GET_DEFAULT_ENDPOINT = 4
_SET_LEVEL, _GET_LEVEL, _SET_MUTE, _GET_MUTE = 7, 9, 14, 15


def _guid(text: str) -> Any:
    value = (ctypes.c_byte * 16)()
    ctypes.OleDLL("ole32").CLSIDFromString(ctypes.c_wchar_p(text), value)
    return ctypes.cast(value, ctypes.c_void_p)


def _method(pointer: ctypes.c_void_p, index: int, *types: Any) -> Callable[..., int]:
    """One COM method; a failed call raises OSError."""
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *types)
    return lambda *args: prototype(table[index])(pointer, *args)


@contextmanager
def _speakers() -> Iterator[ctypes.c_void_p]:
    """The volume control of the default speakers."""
    ole32 = ctypes.WinDLL("ole32")
    started = ole32.CoInitializeEx(None, 0) >= 0  # negative: this thread already uses COM
    held: list[ctypes.c_void_p] = []
    out = ctypes.POINTER(ctypes.c_void_p)
    try:
        for _ in range(3):
            held.append(ctypes.c_void_p())
        enumerator, device, volume = held
        ctypes.OleDLL("ole32").CoCreateInstance(
            _guid(_ENUMERATOR), None, _ALL_CONTEXTS, _guid(_IENUMERATOR), ctypes.byref(enumerator)
        )
        _method(enumerator, _GET_DEFAULT_ENDPOINT, ctypes.c_int, ctypes.c_int, out)(
            0, 1, ctypes.byref(device)
        )
        _method(device, _ACTIVATE, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, out)(
            _guid(_IENDPOINT_VOLUME), _ALL_CONTEXTS, None, ctypes.byref(volume)
        )
        yield volume
    finally:
        for pointer in reversed(held):
            if pointer:
                table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
                ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table.contents[_RELEASE])(
                    pointer
                )
        if started:
            ole32.CoUninitialize()


def read() -> tuple[int, bool]:
    """(percent, muted)"""
    level, muted = ctypes.c_float(), ctypes.c_int()
    with _speakers() as volume:
        _method(volume, _GET_LEVEL, ctypes.POINTER(ctypes.c_float))(ctypes.byref(level))
        _method(volume, _GET_MUTE, ctypes.POINTER(ctypes.c_int))(ctypes.byref(muted))
    return round(level.value * 100), bool(muted.value)


def set_level(percent: int) -> None:
    with _speakers() as volume:
        _method(volume, _SET_LEVEL, ctypes.c_float, ctypes.c_void_p)(percent / 100, None)


def set_muted(muted: bool) -> None:
    with _speakers() as volume:
        _method(volume, _SET_MUTE, ctypes.c_int, ctypes.c_void_p)(int(muted), None)
