# SPDX-License-Identifier: Apache-2.0
"""RFC 9562 UUIDv7 generator for time-ordered run identifiers."""

import os
import time
import uuid


def uuid7(timestamp_ms: int | None = None) -> str:
    """Return a time-ordered RFC 9562 UUIDv7 string."""
    if timestamp_ms is None:
        timestamp_ms = time.time_ns() // 1_000_000
    rand_bytes = os.urandom(10)
    rand_a = int.from_bytes(rand_bytes[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(rand_bytes[2:], "big") & 0x3FFFFFFFFFFFFFFF
    value = (
        ((timestamp_ms & 0xFFFFFFFFFFFF) << 80)
        | (0x7 << 76)
        | (rand_a << 64)
        | (0b10 << 62)
        | rand_b
    )
    return str(uuid.UUID(int=value))
