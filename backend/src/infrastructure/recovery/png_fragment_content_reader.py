"""Read an explicitly selected internal PNG hypothesis through source extents."""

from __future__ import annotations

from modules.recovery.entities import ContentReadError, ContentReference


class FragmentContentReferenceReader:
    """Read ordered, source-scoped fragment ranges after provenance checks."""

    MAX_CANDIDATE_BYTES = 2 * 1024 * 1024
    READ_CHUNK_BYTES = 64 * 1024

    def __init__(self, source, source_identity, identity_validator, hypotheses,
                 *, volume_start, volume_end, eligible_ranges):
        if not callable(identity_validator):
            raise ValueError("A source identity validator is required")
        self.source = source
        self.source_identity = str(source_identity)
        self.identity_validator = identity_validator
        self.volume_start = int(volume_start)
        self.volume_end = int(volume_end)
        self.eligible_ranges = tuple(sorted(
            (int(start), int(end)) for start, end in eligible_ranges
        ))
        if (not self.source_identity or self.volume_start < 0
                or self.volume_end <= self.volume_start):
            raise ValueError("Invalid source identity or volume bounds")
        if any(start < self.volume_start or end > self.volume_end or end <= start
               for start, end in self.eligible_ranges):
            raise ValueError("Eligible range escapes volume bounds")
        if any(left[1] > right[0] for left, right in zip(
                self.eligible_ranges, self.eligible_ranges[1:])):
            raise ValueError("Eligible ranges overlap")
        self.hypotheses = {}
        self._hypothesis_order = []
        for index, hypothesis in enumerate(hypotheses):
            if hypothesis.source_identity != self.source_identity:
                raise ValueError("Hypothesis belongs to a different source")
            if (not hypothesis.search_complete
                    or hypothesis.search_classification not in {
                        "unique_structural_hypothesis_in_scope",
                        "unique_referenced_component_in_scope",
                    }):
                raise ValueError("Only a completed unique result can be selected internally")
            reference_id = f"{hypothesis.search_id}:{index}"
            self.hypotheses[reference_id] = hypothesis
            self._hypothesis_order.append((reference_id, hypothesis))

    def reference_for(self, index):
        """Create an opaque source-scoped reference for explicit internal use."""
        if not isinstance(index, int) or isinstance(index, bool):
            raise TypeError("Hypothesis index must be an integer")
        if index < 0 or index >= len(self._hypothesis_order):
            raise ValueError("PNG hypothesis index is out of range")
        reference_id, hypothesis = self._hypothesis_order[index]
        return ContentReference(
            reference_id, self.source_identity, hypothesis.candidate_size_bytes,
            hypothesis.candidate_sha256,
        )

    def iter_chunks(self, reference):
        if reference.source_id != self.source_identity:
            raise ContentReadError("invalid_data", "Content source identity changed")
        hypothesis = self.hypotheses.get(reference.reference_id)
        if hypothesis is None:
            raise ContentReadError("invalid_data", "Fragment reference is unavailable")
        if (reference.size_bytes != hypothesis.candidate_size_bytes
                or reference.size_bytes > self.MAX_CANDIDATE_BYTES
                or reference.sha256 != hypothesis.candidate_sha256):
            raise ContentReadError("invalid_data", "Fragment reference metadata changed")
        ranges = hypothesis.source_ranges
        physical = tuple(sorted(ranges))
        if (not ranges or sum(end - start for start, end in ranges) != reference.size_bytes
                or any(start < self.volume_start or end > self.volume_end or end <= start
                       for start, end in ranges)
                or any(left[1] > right[0] for left, right in zip(physical, physical[1:]))
                or any(not any(low <= start and end <= high
                               for low, high in self.eligible_ranges)
                       for start, end in ranges)):
            raise ContentReadError("invalid_data", "Fragment source extents failed provenance validation")
        for start, end in ranges:
            cursor = start
            while cursor < end:
                self._validate_identity()
                amount = min(self.READ_CHUNK_BYTES, end - cursor)
                try:
                    data = bytes(self.source.read_at(cursor, amount))
                except OSError as exc:
                    raise ContentReadError("io_error", str(exc)) from exc
                if len(data) != amount:
                    raise ContentReadError("incomplete_read", "Short fragment source extent read")
                yield data
                cursor += amount

    def _validate_identity(self):
        try:
            valid = self.identity_validator(self.source_identity)
        except Exception as exc:
            raise ContentReadError("invalid_data", "Storage source identity could not be verified") from exc
        if not valid:
            raise ContentReadError("invalid_data", "Storage source changed since reconstruction")


class PNGFragmentContentReferenceReader(FragmentContentReferenceReader):
    """Compatibility name for PNG reconstruction content references."""
