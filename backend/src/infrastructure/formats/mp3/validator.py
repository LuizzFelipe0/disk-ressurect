"""Bounded MPEG Audio Layer III and ID3 structure checks.

This module validates frame boundaries and limited metadata only. It does not
decode audio, verify protected-frame CRC values, or establish historical file
integrity.
"""

from __future__ import annotations

from dataclasses import dataclass


MAX_ID3_TAG_BYTES = 1024 * 1024
MIN_CONSECUTIVE_FRAMES = 3
MPEG1_LAYER3_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
MPEG2_LAYER3_BITRATES = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
BASE_SAMPLE_RATES = (44_100, 48_000, 32_000)


@dataclass(frozen=True, slots=True)
class FrameHeader:
    version: str
    bitrate_kbps: int
    sample_rate: int
    channels: int
    frame_length: int
    side_information_length: int
    crc_present: bool
    samples_per_frame: int


@dataclass(frozen=True, slots=True)
class HeaderResult:
    status: str
    frame: FrameHeader | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class ID3v2Header:
    version: int
    total_size: int
    footer_present: bool


@dataclass(frozen=True, slots=True)
class ID3Result:
    status: str
    tag: ID3v2Header | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class MP3Validation:
    status: str
    frame_count: int = 0
    audio_start: int = 0
    audio_end: int = 0
    trailing_tag: str | None = None
    reason: str = ""


def parse_frame_header(data: bytes | bytearray | memoryview, offset: int = 0) -> HeaderResult:
    """Parse one bounded Layer III header and calculate its complete frame size."""
    if offset < 0 or offset + 4 > len(data):
        return HeaderResult("incomplete", reason="MPEG frame header is truncated")
    word = int.from_bytes(data[offset:offset + 4], "big")
    if word >> 21 != 0x7FF:
        return HeaderResult("invalid", reason="MPEG frame synchronization is absent")

    version_id = (word >> 19) & 0x3
    layer_id = (word >> 17) & 0x3
    bitrate_index = (word >> 12) & 0xF
    sample_rate_index = (word >> 10) & 0x3
    if version_id == 1:
        return HeaderResult("unsupported", reason="Reserved MPEG version")
    if layer_id != 1:
        return HeaderResult("unsupported", reason="Only MPEG Audio Layer III is supported")
    if bitrate_index == 0:
        return HeaderResult("unsupported", reason="Free-format bitrate has no bounded frame length")
    if bitrate_index == 15:
        return HeaderResult("invalid", reason="Reserved bitrate index")
    if sample_rate_index == 3:
        return HeaderResult("invalid", reason="Reserved sampling-rate index")

    version = {3: "1", 2: "2", 0: "2.5"}[version_id]
    divisor = {3: 1, 2: 2, 0: 4}[version_id]
    sample_rate = BASE_SAMPLE_RATES[sample_rate_index] // divisor
    bitrate_table = MPEG1_LAYER3_BITRATES if version_id == 3 else MPEG2_LAYER3_BITRATES
    bitrate = bitrate_table[bitrate_index]
    padding = (word >> 9) & 1
    frame_length = (144 if version_id == 3 else 72) * bitrate * 1000 // sample_rate + padding
    channel_mode = (word >> 6) & 0x3
    channels = 1 if channel_mode == 3 else 2
    crc_present = ((word >> 16) & 1) == 0
    side_information_length = (
        (17 if channels == 1 else 32) if version_id == 3
        else (9 if channels == 1 else 17)
    )
    overhead = 4 + (2 if crc_present else 0) + side_information_length
    if frame_length < overhead:
        return HeaderResult("invalid", reason="Calculated frame cannot contain Layer III side information")
    return HeaderResult("valid", FrameHeader(
        version, bitrate, sample_rate, channels, frame_length,
        side_information_length, crc_present, 1152 if version_id == 3 else 576,
    ))


def parse_id3v2_header(data: bytes | bytearray | memoryview, *, max_tag_bytes=MAX_ID3_TAG_BYTES) -> ID3Result:
    """Read an ID3v2.2/2.3/2.4 header without allocating its declared payload."""
    if len(data) < 3:
        return ID3Result("incomplete", reason="ID3 identifier is truncated")
    if data[:3] != b"ID3":
        return ID3Result("absent", reason="No leading ID3v2 tag")
    if len(data) < 10:
        return ID3Result("incomplete", reason="ID3v2 header is truncated")
    version, revision, flags = data[3], data[4], data[5]
    if version not in (2, 3, 4) or revision != 0:
        return ID3Result("unsupported", reason="Unsupported ID3v2 version")
    allowed_flags = {2: 0xC0, 3: 0xE0, 4: 0xF0}[version]
    if flags & ~allowed_flags:
        return ID3Result("invalid", reason="Reserved ID3v2 header flags are set")
    size_bytes = data[6:10]
    if any(value & 0x80 for value in size_bytes):
        return ID3Result("invalid", reason="ID3v2 size is not a synchsafe integer")
    body_size = sum(value << (7 * (3 - index)) for index, value in enumerate(size_bytes))
    footer_present = version == 4 and bool(flags & 0x10)
    total_size = 10 + body_size + (10 if footer_present else 0)
    if body_size > max_tag_bytes or total_size > max_tag_bytes + 20:
        return ID3Result("unsupported", reason="ID3v2 tag exceeds the configured size limit")
    return ID3Result("valid", ID3v2Header(version, total_size, footer_present))


def valid_id3v2_footer(data: bytes | bytearray | memoryview, tag_start: int,
                       tag: ID3v2Header) -> bool:
    if not tag.footer_present:
        return True
    footer_start = tag_start + tag.total_size - 10
    return (
        footer_start >= 0 and footer_start + 10 <= len(data)
        and data[footer_start:footer_start + 3] == b"3DI"
        and data[footer_start + 3] == tag.version
        and data[footer_start + 4] == 0
        and data[footer_start + 5] == data[tag_start + 5]
        and data[footer_start + 6:footer_start + 10]
        == data[tag_start + 6:tag_start + 10]
    )


def frame_main_data_begin(data: bytes | bytearray | memoryview, frame_offset: int,
                          frame: FrameHeader) -> int | None:
    side_start = frame_offset + 4 + (2 if frame.crc_present else 0)
    side_end = side_start + frame.side_information_length
    frame_end = frame_offset + frame.frame_length
    if side_end > frame_end or frame_end > len(data):
        return None
    if frame.version == "1":
        return (data[side_start] << 1) | (data[side_start + 1] >> 7)
    return data[side_start]


def validate_mp3_bytes(data: bytes | bytearray | memoryview, *,
                       min_frames=MIN_CONSECUTIVE_FRAMES,
                       allow_truncated_after_min_frames=False) -> MP3Validation:
    """Validate a bounded complete frame prefix and recognized leading/trailing tags.

    `valid` means a sequence of complete, consistent Layer III frames was
    observed. It does not establish decoded playability or original identity.
    """
    if min_frames < 1:
        raise ValueError("At least one complete frame is required")
    cursor = 0
    if data[:3] == b"ID3":
        tag_result = parse_id3v2_header(data)
        if tag_result.status != "valid":
            return MP3Validation(tag_result.status, reason=tag_result.reason)
        tag = tag_result.tag
        assert tag is not None
        if tag.total_size > len(data):
            return MP3Validation("incomplete", reason="ID3v2 tag extends beyond the available bytes")
        if tag.footer_present and not valid_id3v2_footer(data, 0, tag):
            return MP3Validation("invalid", reason="ID3v2 footer does not match its header")
        cursor = tag.total_size
    audio_start = cursor
    previous: FrameHeader | None = None
    prior_main_data_bytes = 0
    frame_count = 0
    while cursor < len(data):
        if data[cursor:cursor + 3] == b"ID3" and frame_count >= min_frames:
            tag_result = parse_id3v2_header(data[cursor:])
            if tag_result.status == "valid" and tag_result.tag is not None:
                tag = tag_result.tag
                if (tag.version == 4 and tag.footer_present
                        and cursor + tag.total_size == len(data)
                        and valid_id3v2_footer(data, cursor, tag)):
                    return MP3Validation("valid", frame_count, audio_start, cursor, "ID3v2.4")
            return MP3Validation("invalid", frame_count, audio_start, cursor,
                                 reason="Trailing ID3v2 data lacks a bounded v2.4 footer")
        if data[cursor:cursor + 3] == b"TAG":
            if frame_count < min_frames:
                return MP3Validation("invalid", frame_count, audio_start, cursor,
                                     reason="ID3v1 tag is not preceded by enough audio frames")
            if len(data) - cursor != 128:
                return MP3Validation("invalid", frame_count, audio_start, cursor,
                                     reason="ID3v1 tag is truncated or has trailing bytes")
            return MP3Validation("valid", frame_count, audio_start, cursor, "ID3v1")
        header_result = parse_frame_header(data, cursor)
        if header_result.status != "valid":
            return MP3Validation(
                "incomplete" if header_result.status == "incomplete" else "invalid",
                frame_count, audio_start, cursor,
                reason=header_result.reason or "Audio sequence contains a non-frame boundary",
            )
        frame = header_result.frame
        assert frame is not None
        frame_end = cursor + frame.frame_length
        if frame_end > len(data):
            if allow_truncated_after_min_frames and frame_count >= min_frames:
                return MP3Validation("valid", frame_count, audio_start, cursor,
                                     reason="Bounded prefix contains complete frames")
            return MP3Validation("incomplete", frame_count, audio_start, cursor,
                                 reason="Final MPEG frame is truncated")
        if previous is not None and (
            frame.version, frame.sample_rate, frame.channels
        ) != (previous.version, previous.sample_rate, previous.channels):
            return MP3Validation("invalid", frame_count, audio_start, cursor,
                                 reason="MPEG frame configuration changed")
        main_data_begin = frame_main_data_begin(data, cursor, frame)
        if main_data_begin is None:
            return MP3Validation("invalid", frame_count, audio_start, cursor,
                                 reason="Layer III side information exceeds the frame")
        if main_data_begin > prior_main_data_bytes:
            return MP3Validation("invalid", frame_count, audio_start, cursor,
                                 reason="Layer III bit reservoir references bytes before this sequence")
        if frame_count == 0 and main_data_begin != 0:
            return MP3Validation("invalid", frame_count, audio_start, cursor,
                                 reason="First Layer III frame depends on unavailable earlier audio")
        reservoir_limit = 511 if frame.version == "1" else 255
        prior_main_data_bytes = min(
            reservoir_limit, prior_main_data_bytes + frame.frame_length - 4
            - (2 if frame.crc_present else 0) - frame.side_information_length,
        )
        previous = frame
        frame_count += 1
        cursor = frame_end
    if frame_count < min_frames:
        return MP3Validation("invalid", frame_count, audio_start, cursor,
                             reason="Too few consecutive complete Layer III frames")
    return MP3Validation("valid", frame_count, audio_start, cursor)


def xing_frame_count(data: bytes | bytearray | memoryview, frame_offset: int,
                     frame: FrameHeader, *, max_frames: int) -> int | None:
    """Return a bounded Xing/Info frame count when its field is present."""
    side_start = frame_offset + 4 + (2 if frame.crc_present else 0)
    marker_offset = side_start + frame.side_information_length
    if marker_offset + 8 > len(data) or data[marker_offset:marker_offset + 4] not in (b"Xing", b"Info"):
        return None
    flags = int.from_bytes(data[marker_offset + 4:marker_offset + 8], "big")
    if not flags & 1 or marker_offset + 12 > len(data):
        return None
    count = int.from_bytes(data[marker_offset + 8:marker_offset + 12], "big")
    if count < MIN_CONSECUTIVE_FRAMES or count > max_frames:
        return None
    return count
