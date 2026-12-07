from infrastructure.filesystems.ntfs.readers.file_content_reader import (
    FileContentError,
    NTFSFileContentReader,
)
from infrastructure.recovery.jpeg_fragment_content_reader import JPEGFragmentContentReferenceReader
from infrastructure.recovery.png_fragment_content_reader import PNGFragmentContentReferenceReader
from modules.recovery.entities import ContentReadError
from types import SimpleNamespace


class NTFSContentReferenceReader:
    """Resolve an opaque candidate handle and stream NTFS data on demand."""

    def __init__(self, reader_factory, reference_store, identity_validator=None):
        self.reader_factory = reader_factory
        self.reference_store = reference_store
        self.identity_validator = identity_validator

    def iter_chunks(self, reference):
        source, volume, file_node = self.reference_store.resolve(reference.reference_id)
        if source.source_id != reference.source_id:
            raise ValueError("Content source identity no longer matches the candidate")
        disk = self.reader_factory(source)
        try:
            validate_source = getattr(disk, "validate_source", None)
            if validate_source is not None and validate_source() != reference.source_id:
                raise ValueError("Storage source changed since the catalog was built")
            record = file_node.record
            raw_ranges = tuple(getattr(record, "raw_source_ranges", ()) or ())
            if raw_ranges:
                volume_start = int(volume.partition_offset)
                volume_end = volume_start + int(volume.partition_size)
                if (len(raw_ranges) != 1 or len(raw_ranges[0]) != 2):
                    raise ContentReadError(
                        "invalid_content_reference",
                        "Carved source reference must contain one contiguous range",
                    )
                start, end = (int(value) for value in raw_ranges[0])
                if (start < volume_start or end <= start or end > volume_end
                        or end - start != int(reference.size_bytes)):
                    raise ContentReadError(
                        "data_run_out_of_volume",
                        "Carved source range is outside the selected volume or has an invalid size",
                    )
                chunk_size = NTFSFileContentReader.READ_CHUNK_SIZE
                cursor = start
                while cursor < end:
                    request_size = min(chunk_size, end - cursor)
                    chunk = disk.read_at(cursor, request_size)
                    if len(chunk) != request_size:
                        raise ContentReadError(
                            "incomplete_read",
                            f"Read {len(chunk)} of {request_size} bytes at disk offset {cursor}",
                        )
                    yield chunk
                    cursor += request_size
                return
            if record.fragment_source_ranges:
                evidence = record.fragment_reconstruction_evidence or {}
                validator = self.identity_validator
                if validator is None:
                    validator = lambda source_id: (
                        source_id == reference.source_id
                        and (validate_source is None or validate_source() == source_id)
                    )
                if evidence.get("strategy") in {
                    "jpeg_fragment_reconstruction", "jpeg_exif_thumbnail",
                }:
                    fragment_reader = JPEGFragmentContentReferenceReader(
                        disk, reference.source_id, validator, evidence,
                        volume_start=int(volume.partition_offset),
                        volume_end=int(volume.partition_offset) + int(volume.partition_size),
                        eligible_ranges=record.fragment_eligible_ranges,
                    )
                    yield from fragment_reader.iter_chunks(fragment_reader.reference)
                else:
                    classification = evidence.get("searchClassification")
                    if (classification is None
                            and evidence.get("hypothesisStatus") == "unique_hypothesis_in_scope"
                            and evidence.get("searchStopReason") == "search_exhausted"):
                        classification = "unique_structural_hypothesis_in_scope"
                    hypothesis = SimpleNamespace(
                        source_identity=reference.source_id,
                        search_complete=(evidence.get("searchComplete") is True),
                        search_classification=classification,
                        search_id=record.fragment_search_id,
                        candidate_size_bytes=reference.size_bytes,
                        candidate_sha256=reference.sha256,
                        source_ranges=record.fragment_source_ranges,
                    )
                    fragment_reader = PNGFragmentContentReferenceReader(
                        disk,
                        reference.source_id,
                        validator,
                        (hypothesis,),
                        volume_start=int(volume.partition_offset),
                        volume_end=int(volume.partition_offset) + int(volume.partition_size),
                        eligible_ranges=record.fragment_eligible_ranges,
                    )
                    yield from fragment_reader.iter_chunks(fragment_reader.reference_for(0))
                return
            content_reader = NTFSFileContentReader(
                disk,
                volume.partition_offset,
                volume.cluster_size,
                volume_size_bytes=volume.partition_size,
            )
            try:
                yield from content_reader.iter_chunks(file_node)
            except FileContentError as exc:
                raise ContentReadError(exc.status, exc.reason) from exc
        finally:
            disk.close()
