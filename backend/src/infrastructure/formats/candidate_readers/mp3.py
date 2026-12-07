"""Bounded contiguous MPEG Audio Layer III candidate reader."""

from infrastructure.formats.contracts import CandidateReadContext, CandidateReadResult
from infrastructure.formats.mp3.validator import (
    MIN_CONSECUTIVE_FRAMES,
    FrameHeader,
    frame_main_data_begin,
    parse_frame_header,
    parse_id3v2_header,
    valid_id3v2_footer,
    xing_frame_count,
)


MAX_MP3_FRAMES = 100_000


def read_mp3(context: CandidateReadContext, offset: int, range_end: int,
             byte_budget: int) -> CandidateReadResult:
    """Read only complete, consistent frames and at most one recognized ID3v1 tail."""
    content = bytearray()
    bytes_read = 0
    cursor = offset
    previous: FrameHeader | None = None
    prior_main_data_bytes = 0
    frame_count = 0
    declared_frame_count = None
    started_at = context.monotonic()

    def fetch(position: int, size: int) -> tuple[bytes | None, str | None]:
        nonlocal bytes_read
        if context.monotonic() - started_at >= context.max_candidate_seconds:
            return None, "time_budget"
        if size < 0:
            return None, None
        if position + size > range_end:
            return None, "range_end"
        if len(content) + size > context.max_file_bytes:
            return None, "file_size"
        if bytes_read + size > byte_budget:
            return None, "candidate_budget"
        data = bytes(context.read_at(position, size))
        if len(data) != size:
            raise OSError(
                f"Short MP3 candidate read at {position:#x}: received {len(data)} of {size} bytes"
            )
        content.extend(data)
        bytes_read += size
        return data, None

    def completed_candidate(end: int | None = None, stop_reason: str | None = None):
        if frame_count < MIN_CONSECUTIVE_FRAMES:
            return None, bytes_read, stop_reason
        return bytes(content if end is None else content[:end]), bytes_read, stop_reason

    first, stop = fetch(offset, 4)
    if first is None:
        return None, bytes_read, stop

    if first[:3] == b"ID3":
        _, stop = fetch(offset + 4, 6)
        if stop:
            return None, bytes_read, stop if stop != "range_end" else None
        tag_result = parse_id3v2_header(content)
        if tag_result.status != "valid":
            return None, bytes_read, None
        tag = tag_result.tag
        assert tag is not None
        remaining = tag.total_size - len(content)
        if remaining < 0:
            return None, bytes_read, None
        _, stop = fetch(offset + len(content), remaining)
        if stop:
            return None, bytes_read, stop if stop != "range_end" else None
        if tag.footer_present and not valid_id3v2_footer(content, 0, tag):
            return None, bytes_read, None
        cursor = offset + tag.total_size
    else:
        header_result = parse_frame_header(first)
        if header_result.status != "valid":
            return None, bytes_read, None

    while frame_count < MAX_MP3_FRAMES:
        if context.monotonic() - started_at >= context.max_candidate_seconds:
            return None, bytes_read, "time_budget"
        relative_cursor = cursor - offset
        if relative_cursor + 4 <= len(content):
            prefix = bytes(content[relative_cursor:relative_cursor + 4])
        else:
            prefix, stop = fetch(cursor, 4)
            if prefix is None:
                if stop == "candidate_budget":
                    return None, bytes_read, stop
                if stop == "time_budget":
                    return None, bytes_read, stop
                if stop == "file_size":
                    return None, bytes_read, stop
                return completed_candidate(cursor - offset)

        if prefix[:3] == b"TAG":
            if frame_count < MIN_CONSECUTIVE_FRAMES:
                return None, bytes_read, None
            _, stop = fetch(cursor + 4, 124)
            if stop:
                return completed_candidate(cursor - offset, stop)
            return completed_candidate()

        if prefix[:3] == b"ID3":
            if frame_count < MIN_CONSECUTIVE_FRAMES:
                return None, bytes_read, None
            _, stop = fetch(cursor + 4, 6)
            if stop:
                return completed_candidate(cursor - offset, stop)
            tag_result = parse_id3v2_header(content[cursor - offset:])
            if tag_result.status != "valid":
                return completed_candidate(cursor - offset)
            tag = tag_result.tag
            assert tag is not None
            if tag.version != 4 or not tag.footer_present:
                return completed_candidate(cursor - offset)
            remaining = tag.total_size - 10
            _, stop = fetch(cursor + 10, remaining)
            if stop:
                return completed_candidate(cursor - offset, stop)
            if tag.footer_present and not valid_id3v2_footer(content, cursor - offset, tag):
                return completed_candidate(cursor - offset)
            return completed_candidate()

        header_result = parse_frame_header(content, relative_cursor)
        if header_result.status != "valid":
            return completed_candidate(relative_cursor)
        frame = header_result.frame
        assert frame is not None
        if previous is not None and (
            frame.version, frame.sample_rate, frame.channels
        ) != (previous.version, previous.sample_rate, previous.channels):
            return completed_candidate(relative_cursor)

        remaining = frame.frame_length - 4
        _, stop = fetch(cursor + 4, remaining)
        if stop:
            if stop == "range_end" and frame_count >= MIN_CONSECUTIVE_FRAMES:
                return completed_candidate(relative_cursor)
            return None, bytes_read, stop if stop != "range_end" else None

        main_data_begin = frame_main_data_begin(content, relative_cursor, frame)
        if main_data_begin is None or main_data_begin > prior_main_data_bytes:
            return completed_candidate(relative_cursor)
        if frame_count == 0 and main_data_begin != 0:
            return None, bytes_read, None

        if frame_count == 0:
            declared_frame_count = xing_frame_count(
                content, relative_cursor, frame,
                max_frames=min(MAX_MP3_FRAMES, context.max_file_bytes // 24),
            )
        reservoir_limit = 511 if frame.version == "1" else 255
        prior_main_data_bytes = min(
            reservoir_limit, prior_main_data_bytes + frame.frame_length - 4
            - (2 if frame.crc_present else 0) - frame.side_information_length,
        )
        previous = frame
        frame_count += 1
        cursor += frame.frame_length
        if declared_frame_count is not None and frame_count >= declared_frame_count:
            return completed_candidate()

    return None, bytes_read, "frame_count"
