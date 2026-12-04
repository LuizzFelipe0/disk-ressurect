"""Bounded classic-xref PDF validation."""

from __future__ import annotations

import re

def valid_pdf(data: bytes) -> bool:
    """Accept PDFs with a bounded classic xref table and required trailer refs."""
    if not data.startswith(b"%PDF-") or not re.search(rb"%PDF-[0-9]\.[0-9]", data[:16]):
        return False
    eof = data.rfind(b"%%EOF")
    if eof < 0:
        return False
    startxref = list(re.finditer(rb"startxref\s+(\d+)\s*$", data[:eof]))
    if not startxref:
        return False
    xref_offset = int(startxref[-1].group(1))
    if xref_offset < 0 or xref_offset >= eof:
        return False
    return valid_classic_xref(data[xref_offset:eof], xref_offset)


def valid_classic_xref(data: bytes, xref_offset: int) -> bool:
    """Validate classic xref subsections and the trailer's required references.

    Xref streams are conservatively rejected because validating their
    compressed entry table requires a separate bounded decoder.
    """
    lines = data.splitlines()
    if not lines or lines[0].strip() != b"xref":
        return False

    index = 1
    maximum_object_number = 0
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if not line:
            continue
        if line == b"trailer":
            dictionary_lines = []
            while index < len(lines):
                dictionary_lines.append(lines[index])
                index += 1
                if b">>" in lines[index - 1]:
                    break
            dictionary = b"\n".join(dictionary_lines)
            size_match = re.search(rb"/Size\s+(\d+)\b", dictionary)
            root_match = re.search(rb"/Root\s+(\d+)\s+(\d+)\s+R\b", dictionary)
            if (not size_match or not root_match or b"<<" not in dictionary
                    or b">>" not in dictionary):
                return False
            size = int(size_match.group(1))
            root_number, root_generation = map(int, root_match.groups())
            return (size > maximum_object_number and 0 < root_number < size
                    and root_generation <= 65535)

        subsection = re.fullmatch(rb"(\d+)\s+(\d+)", line)
        if not subsection:
            return False
        first, count = map(int, subsection.groups())
        if count <= 0 or first + count > 10_000_000:
            return False
        maximum_object_number = max(maximum_object_number, first + count - 1)
        for _ in range(count):
            if index >= len(lines):
                return False
            entry = re.fullmatch(rb"\s*(\d{10})\s+(\d{5})\s+([nf])\s*", lines[index])
            index += 1
            if not entry:
                return False
            offset, generation = int(entry.group(1)), int(entry.group(2))
            if generation > 65535 or (entry.group(3) == b"n" and offset >= xref_offset):
                return False
    return False
