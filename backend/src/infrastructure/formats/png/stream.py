"""Bounded structural validation for a PNG stream exposed through ``read_at``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable
import zlib

from infrastructure.formats.png.validator import png_decoded_size
from infrastructure.formats.registry import PNG_SIGNATURE



@dataclass(frozen=True)
class PNGCandidateReadResult:
    """Result of bounded PNG parsing; structure does not prove original identity."""

    data: bytes | None
    bytes_read: int
    stop_reason: str | None = None


class PNGStreamValidator:
    """Read and structurally validate one logical PNG stream through a callback."""

    def __init__(self, read_at: Callable[[int, int], bytes], *,
                 max_file_bytes: int, max_decoded_png_bytes: int):
        self.read_at = read_at
        self.max_file_bytes = int(max_file_bytes)
        self.max_decoded_png_bytes = int(max_decoded_png_bytes)

    def read_candidate(self, offset: int, range_end: int, byte_budget: int):
        content = bytearray()
        cursor = int(offset)
        range_end = int(range_end)
        byte_budget = int(byte_budget)
        bytes_read = 0
        limit_reason = None

        def read_exact(size):
            nonlocal cursor, bytes_read, limit_reason
            if (size < 0 or len(content) + size > self.max_file_bytes
                    or bytes_read + size > byte_budget or cursor + size > range_end):
                if size >= 0 and bytes_read + size > byte_budget:
                    limit_reason = "candidate_budget"
                elif size >= 0 and len(content) + size > self.max_file_bytes:
                    limit_reason = "file_size"
                return None
            data = bytes(self.read_at(cursor, size))
            if len(data) != size:
                raise OSError(
                    f"Short PNG candidate read at {cursor:#x}: {len(data)} of {size} bytes"
                )
            content.extend(data)
            cursor += size
            bytes_read += size
            return data

        signature = read_exact(8)
        if signature != PNG_SIGNATURE:
            return PNGCandidateReadResult(None, bytes_read, limit_reason)
        seen_ihdr = seen_idat = seen_iend = False
        seen_plte = False
        idat_ended = False
        png_decompressor = None
        expected_decoded_size = None
        decoded_size = 0
        while not seen_iend:
            header = read_exact(8)
            if header is None:
                return PNGCandidateReadResult(None, bytes_read, limit_reason)
            length = int.from_bytes(header[:4], "big")
            chunk_type = header[4:]
            if length > self.max_file_bytes:
                return PNGCandidateReadResult(None, bytes_read, "file_size")
            if (len(chunk_type) != 4 or not all(
                    65 <= value <= 90 or 97 <= value <= 122 for value in chunk_type)
                    or not 65 <= chunk_type[2] <= 90):
                return PNGCandidateReadResult(None, bytes_read, limit_reason)
            if not seen_ihdr:
                if chunk_type != b"IHDR" or length != 13:
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
            elif chunk_type == b"IHDR":
                return PNGCandidateReadResult(None, bytes_read, limit_reason)
            if chunk_type == b"PLTE":
                if (seen_plte or seen_idat or length == 0 or length > 768 or length % 3
                        or (seen_ihdr and color_type == 3
                            and length // 3 > (1 << bit_depth))):
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
                seen_plte = True
            if chunk_type == b"IDAT":
                if not seen_ihdr or (color_type == 3 and not seen_plte):
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
                if idat_ended:
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
                seen_idat = True
            elif seen_idat and chunk_type != b"IEND":
                idat_ended = True
            if chunk_type[:1].isupper() and chunk_type not in (
                    b"IHDR", b"PLTE", b"IDAT", b"IEND"):
                return PNGCandidateReadResult(None, bytes_read, limit_reason)
            payload_and_crc = read_exact(length + 4)
            if payload_and_crc is None:
                return PNGCandidateReadResult(None, bytes_read, limit_reason)
            payload, expected_crc_bytes = payload_and_crc[:-4], payload_and_crc[-4:]
            expected_crc = int.from_bytes(expected_crc_bytes, "big")
            actual_crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
            if actual_crc != expected_crc:
                return PNGCandidateReadResult(None, bytes_read, limit_reason)
            if chunk_type == b"IHDR":
                width = int.from_bytes(payload[:4], "big")
                height = int.from_bytes(payload[4:8], "big")
                bit_depth, color_type, compression, filtering, interlace = payload[8:13]
                legal_depths = {
                    0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8),
                    4: (8, 16), 6: (8, 16),
                }
                if (width == 0 or height == 0 or color_type not in legal_depths
                        or bit_depth not in legal_depths[color_type]
                        or compression != 0 or filtering != 0 or interlace not in (0, 1)):
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
                if color_type in (0, 4) and seen_plte:
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
                expected_decoded_size = png_decoded_size(
                    width, height, bit_depth, color_type, interlace,
                )
                if expected_decoded_size > self.max_decoded_png_bytes:
                    return PNGCandidateReadResult(None, bytes_read, "decoded_data")
                png_decompressor = zlib.decompressobj()
                seen_ihdr = True
            elif chunk_type == b"IDAT":
                try:
                    decoded = png_decompressor.decompress(
                        payload, expected_decoded_size - decoded_size + 1,
                    )
                except zlib.error:
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
                decoded_size += len(decoded)
                if (decoded_size > expected_decoded_size
                        or png_decompressor.unconsumed_tail or png_decompressor.unused_data):
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
            elif chunk_type == b"IEND":
                if length != 0 or not seen_idat:
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
                try:
                    decoded_size += len(png_decompressor.flush(
                        expected_decoded_size - decoded_size + 1,
                    ))
                except zlib.error:
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
                if (decoded_size != expected_decoded_size or not png_decompressor.eof
                        or png_decompressor.unused_data or png_decompressor.unconsumed_tail):
                    return PNGCandidateReadResult(None, bytes_read, limit_reason)
                seen_iend = True
        return PNGCandidateReadResult(bytes(content), bytes_read, limit_reason)
