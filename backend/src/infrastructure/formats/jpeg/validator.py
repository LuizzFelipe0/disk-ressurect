"""Structural JPEG marker and header validation."""

from __future__ import annotations

JPEG_FRAME_MARKERS = {
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
}


def jpeg_header_status(data: bytes) -> bool | None:
    """Return ``None`` for incomplete headers, ``False`` if invalid, else true."""
    if len(data) < 2:
        return None
    if data[:2] != b"\xff\xd8":
        return False

    position = 2
    has_frame = False
    while position < len(data):
        if data[position] != 0xFF:
            return False
        while position < len(data) and data[position] == 0xFF:
            position += 1
        if position >= len(data):
            return None

        marker = data[position]
        position += 1
        if marker in (0xD8, 0x00, 0xD9):
            return False
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            continue
        if position + 2 > len(data):
            return None

        segment_length = int.from_bytes(data[position:position + 2], "big")
        if segment_length < 2:
            return False
        segment_end = position + segment_length
        if segment_end > len(data):
            return None

        if marker in JPEG_FRAME_MARKERS:
            if segment_length < 8:
                return False
            height = int.from_bytes(data[position + 3:position + 5], "big")
            width = int.from_bytes(data[position + 5:position + 7], "big")
            components = data[position + 7]
            if (height == 0 or width == 0 or components == 0
                    or segment_length != 8 + 3 * components):
                return False
            has_frame = True

        if marker == 0xDA:
            components = data[position + 2] if segment_length >= 3 else 0
            if (components == 0 or segment_length != 6 + 2 * components
                    or not has_frame):
                return False
            return True
        position = segment_end
    return None


def valid_jpeg(data: bytes) -> bool:
    """Validate JPEG marker lengths, at least one frame/scan, and EOI."""
    if len(data) < 12 or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return False
    position = 2
    has_frame = False
    has_scan = False
    length = len(data)
    while position < length:
        if data[position] != 0xFF:
            return False
        while position < length and data[position] == 0xFF:
            position += 1
        if position >= length:
            return False
        marker = data[position]
        position += 1
        if marker == 0xD9:
            return has_frame and has_scan and position == length
        if marker in (0xD8, 0x00):
            return False
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            continue
        if position + 2 > length:
            return False
        segment_length = int.from_bytes(data[position:position + 2], "big")
        if segment_length < 2 or position + segment_length > length:
            return False
        segment_end = position + segment_length
        if marker in JPEG_FRAME_MARKERS:
            if segment_length < 8:
                return False
            height = int.from_bytes(data[position + 3:position + 5], "big")
            width = int.from_bytes(data[position + 5:position + 7], "big")
            components = data[position + 7]
            if (height == 0 or width == 0 or components == 0
                    or segment_length != 8 + 3 * components):
                return False
            has_frame = True
        if marker == 0xDA:
            components = data[position + 2] if segment_length >= 3 else 0
            if components == 0 or segment_length != 6 + 2 * components:
                return False
            has_scan = True
            position = segment_end
            while position < length:
                if data[position] != 0xFF:
                    position += 1
                    continue
                marker_start = position
                while position < length and data[position] == 0xFF:
                    position += 1
                if position >= length:
                    return False
                entropy_marker = data[position]
                if entropy_marker == 0x00 or 0xD0 <= entropy_marker <= 0xD7:
                    position += 1
                    continue
                position = marker_start
                break
            continue
        position = segment_end
    return False
