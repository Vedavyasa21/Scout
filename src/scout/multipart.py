"""Minimal multipart/form-data encoder shared by voice endpoints.

No third-party HTTP client is needed: Groq transcription and the optional voice
API both upload one WAV file plus a few text fields.
"""

from __future__ import annotations

import uuid


def multipart_body(
    fields: dict[str, str],
    *,
    filename: str,
    file_bytes: bytes,
    file_type: str,
) -> tuple[bytes, str]:
    """Return (encoded body, Content-Type header) for a single-file form post."""
    boundary = f"----scout{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode()
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {file_type}\r\n\r\n"
        ).encode()
        + file_bytes
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"
