"""Revalidate compact source-range JPEG references before extraction."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

from infrastructure.formats.jpeg.entropy import validate_baseline_jpeg
from infrastructure.formats.jpeg.validator import valid_jpeg
from infrastructure.recovery.fragment_content_reference_reader import (
    FragmentContentReferenceReader,
)
from modules.recovery.entities import ContentReadError


class JPEGFragmentContentReferenceReader:
    """Resolve JPEG extents, verify their digest and re-run strict validation."""

    MAX_CANDIDATE_BYTES = 2 * 1024 * 1024
    READ_CHUNK_BYTES = 64 * 1024

    def __init__(self, source, source_identity, identity_validator, evidence, *,
                 volume_start, volume_end, eligible_ranges):
        if not isinstance(evidence, dict):
            raise ValueError("JPEG reconstruction evidence is unavailable")
        strategy = evidence.get("strategy")
        if strategy not in {"jpeg_fragment_reconstruction", "jpeg_exif_thumbnail"}:
            raise ValueError("JPEG content reference has an unsupported strategy")
        if evidence.get("searchComplete") is not True:
            raise ValueError("JPEG content reference search is incomplete")
        classification = evidence.get("searchClassification")
        if classification not in {
            "unique_structural_hypothesis_in_scope",
            "unique_referenced_component_in_scope",
        }:
            raise ValueError("JPEG content reference is ambiguous or inconclusive")
        source_ranges = tuple(
            (int(start), int(end)) for start, end in evidence.get("sourceRanges", ())
        )
        hypothesis = SimpleNamespace(
            source_identity=str(source_identity),
            search_complete=True,
            search_classification=classification,
            search_id=str(evidence.get("searchId", "")),
            candidate_size_bytes=sum(end - start for start, end in source_ranges),
            candidate_sha256=str(evidence.get("candidateSha256", "")),
            source_ranges=source_ranges,
        )
        self.range_reader = FragmentContentReferenceReader(
            source,
            source_identity,
            identity_validator,
            (hypothesis,),
            volume_start=volume_start,
            volume_end=volume_end,
            eligible_ranges=eligible_ranges,
        )
        self.reference = self.range_reader.reference_for(0)

    def iter_chunks(self, reference):
        if (reference.source_id != self.reference.source_id
                or reference.reference_id != self.reference.reference_id
                or reference.size_bytes != self.reference.size_bytes
                or reference.sha256 != self.reference.sha256
                or reference.size_bytes <= 0
                or reference.size_bytes > self.MAX_CANDIDATE_BYTES):
            raise ContentReadError("invalid_data", "JPEG content reference metadata changed")
        candidate = bytearray()
        for chunk in self.range_reader.iter_chunks(self.reference):
            if len(candidate) + len(chunk) > self.MAX_CANDIDATE_BYTES:
                raise ContentReadError("invalid_data", "JPEG candidate exceeds the extraction limit")
            candidate.extend(chunk)
        content = bytes(candidate)
        if (len(content) != reference.size_bytes
                or hashlib.sha256(content).hexdigest() != reference.sha256):
            raise ContentReadError("content_mismatch", "JPEG source bytes changed since catalog publication")
        if not valid_jpeg(content):
            raise ContentReadError("invalid_data", "JPEG marker validation failed during extraction")
        validation = validate_baseline_jpeg(content)
        if validation.status != "valid":
            raise ContentReadError(
                "invalid_data",
                f"JPEG entropy validation failed during extraction: {validation.status}:{validation.reason}",
            )
        for offset in range(0, len(content), self.READ_CHUNK_BYTES):
            yield content[offset:offset + self.READ_CHUNK_BYTES]
