class NTFSContentReferenceStore:
    """Keep compact NTFS content locations behind opaque candidate references."""

    def __init__(self):
        self._references = {}
        self._pending_references = None

    def begin_catalog(self):
        if self._pending_references is not None:
            raise RuntimeError("A catalog content-reference transaction is already active")
        self._pending_references = {}

    def commit_catalog(self):
        if self._pending_references is None:
            raise RuntimeError("No catalog content-reference transaction is active")
        self._references = self._pending_references
        self._pending_references = None

    def abort_catalog(self):
        self._pending_references = None

    def register(self, reference_id, source, volume, file_node):
        record = getattr(file_node, "record", None)
        if record is not None:
            file_node = _CompactContentNode(record)
        target = self._pending_references
        if target is None:
            target = self._references
        target[str(reference_id)] = (source, volume, file_node)

    def resolve(self, reference_id):
        try:
            return self._references[str(reference_id)]
        except KeyError as exc:
            raise ValueError("Content reference is no longer available in this session") from exc


class _CompactContentRecord:
    """Retain only the fields needed to read a candidate during extraction."""

    __slots__ = (
        "file_size", "data_is_complete", "resident_data", "data_runs",
        "data_attribute_flags", "data_unsupported_reason",
        "is_metadata_consistent", "data_extent_resolution",
        "data_extent_count", "data_extent_resolution_reason",
        "raw_source_ranges", "raw_candidate_range_end",
        "fragment_source_ranges", "fragment_eligible_ranges",
        "fragment_search_id", "fragment_reconstruction_evidence",
    )

    def __init__(self, record):
        self.file_size = int(getattr(record, "file_size", 0))
        self.data_is_complete = bool(getattr(record, "data_is_complete", True))
        self.raw_source_ranges = tuple(
            tuple(int(value) for value in item)
            for item in (getattr(record, "raw_source_ranges", ()) or ())
        )
        self.raw_candidate_range_end = getattr(record, "raw_candidate_range_end", None)
        resident_data = getattr(record, "resident_data", None)
        if self.raw_source_ranges:
            resident_data = None
        self.resident_data = None if resident_data is None else bytes(resident_data)
        self.data_runs = tuple(tuple(run) for run in (getattr(record, "data_runs", ()) or ()))
        self.data_attribute_flags = int(getattr(record, "data_attribute_flags", 0))
        self.data_unsupported_reason = getattr(record, "data_unsupported_reason", None)
        self.is_metadata_consistent = getattr(record, "is_metadata_consistent", None)
        self.data_extent_resolution = getattr(record, "data_extent_resolution", None)
        self.data_extent_count = getattr(record, "data_extent_count", None)
        self.data_extent_resolution_reason = getattr(record, "data_extent_resolution_reason", None)
        self.fragment_source_ranges = tuple(
            tuple(int(value) for value in item)
            for item in (getattr(record, "fragment_source_ranges", ()) or ())
        )
        self.fragment_eligible_ranges = tuple(
            tuple(int(value) for value in item)
            for item in (getattr(record, "fragment_eligible_ranges", ()) or ())
        )
        self.fragment_search_id = str(getattr(record, "fragment_search_id", "") or "")
        evidence = getattr(record, "fragment_reconstruction_evidence", None)
        self.fragment_reconstruction_evidence = dict(evidence) if isinstance(evidence, dict) else None


class _CompactContentNode:
    __slots__ = ("record",)

    def __init__(self, record):
        self.record = _CompactContentRecord(record)
