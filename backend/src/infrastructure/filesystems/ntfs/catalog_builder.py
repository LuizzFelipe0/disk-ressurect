import os
import copy
import hashlib
import json
import uuid
from dataclasses import dataclass, replace

from infrastructure.filesystems.ntfs.catalog_png import (
    finish_png_window,
    reconstruct_png_payload_fragments,
    reconstruct_png_window,
)
from infrastructure.disk.factory import disk_reader_factory
from modules.catalog.entities import (
    PngRecoveryProgress,
    RecoveryCatalog,
    RecoveryCatalogSnapshot,
)
from modules.disk.service import DiskReaderFactory
from infrastructure.filesystems.ntfs.discovery.orphan_mft_carver import GhostMFTCarver
from infrastructure.carving.content_carver import CarvedContent, RawContentCarver
from modules.deep_scan.entities import CarvedCandidateReference


from infrastructure.filesystems.ntfs.allocation.cluster_allocation import ClusterAllocationEvidence
from infrastructure.filesystems.ntfs.artifacts.models import has_path_component
from infrastructure.filesystems.ntfs.readers.file_content_reader import NTFSFileContentReader
from infrastructure.filesystems.ntfs.discovery.tree_builder import FileNode, TreeBuilder
from infrastructure.filesystems.ntfs.artifacts.recycle_bin import RecycleBinRecoveryHelper
from infrastructure.filesystems.ntfs.artifacts.usn_journal import UsnJournalEvidenceScanner
from infrastructure.filesystems.ntfs.artifacts.usn_mft_correlator import UsnMftCorrelator
from infrastructure.filesystems.ntfs.artifacts.logfile import NTFSLogFileEvidenceScanner
from infrastructure.formats.signature import FileSignatureValidator
from modules.catalog.entities import CatalogNode
from modules.recovery.entities import (
    ContentReference,
    RecoveryCandidate,
    RecoveryEvidence,
    stable_candidate_id,
)
from modules.storage.entities import StorageSource
from infrastructure.filesystems.ntfs.readers.content_reference_store import NTFSContentReferenceStore


@dataclass(frozen=True)
class CarvedContentRecord:
    """NTFS catalog adapter record for bounded raw carving results."""

    index: int
    offset: int
    name: str
    resident_data: bytes | None
    cluster_allocation_status: str = "free"
    sequence_number: int = 0
    is_valid: bool = True
    is_allocated: bool = True
    is_dir: bool = False
    file_size: int = 0
    data_is_complete: bool = True
    data_runs: tuple = ()
    raw_source_ranges: tuple[tuple[int, int], ...] = ()
    raw_candidate_range_end: int | None = None
    raw_content_sha256: str | None = None
    raw_data: bytes = b""
    fragment_source_ranges: tuple[tuple[int, int], ...] = ()
    fragment_eligible_ranges: tuple[tuple[int, int], ...] = ()
    fragment_search_id: str = ""
    historical_integrity_unknown: bool = False
    catalog_content_validation: str = "format_structure_match"
    catalog_content_validation_reason: str = (
        "Contiguous file structure and format markers passed validation"
    )
    fragment_reconstruction_evidence: dict | None = None

    def __post_init__(self):
        if self.resident_data is not None:
            content = bytes(self.resident_data)
            object.__setattr__(self, "resident_data", content)
            object.__setattr__(self, "file_size", len(content))
        else:
            object.__setattr__(self, "file_size", max(0, int(self.file_size)))
        object.__setattr__(
            self, "fragment_source_ranges",
            tuple((int(start), int(end)) for start, end in self.fragment_source_ranges),
        )
        object.__setattr__(
            self, "fragment_eligible_ranges",
            tuple((int(start), int(end)) for start, end in self.fragment_eligible_ranges),
        )
        object.__setattr__(
            self, "raw_source_ranges",
            tuple((int(start), int(end)) for start, end in self.raw_source_ranges),
        )
        if self.raw_candidate_range_end is not None:
            range_end = int(self.raw_candidate_range_end)
            if range_end < int(self.offset) + int(self.file_size):
                raise ValueError("Carved candidate exceeds its authorized source range")
            object.__setattr__(self, "raw_candidate_range_end", range_end)
        if self.raw_content_sha256 is not None:
            digest = str(self.raw_content_sha256)
            if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
                raise ValueError("Carved source digest must be lowercase SHA-256")
            object.__setattr__(self, "raw_content_sha256", digest)


class CatalogBuilder:
    LOW_CONFIDENCE_MAX_SCAN_BYTES = 128 * 1024 * 1024
    LOW_CONFIDENCE_MAX_CANDIDATE_READ_BYTES = 48 * 1024 * 1024
    LOW_CONFIDENCE_MAX_CANDIDATE_READ_BYTES_PER_FORMAT = 16 * 1024 * 1024
    LOW_CONFIDENCE_MAX_FILE_BYTES = 16 * 1024 * 1024
    LOW_CONFIDENCE_MAX_TOTAL_FILE_BYTES = 32 * 1024 * 1024
    LOW_CONFIDENCE_MAX_FILES = 64
    JPEG_ADVANCED_MAX_SIGNATURES = 4
    JPEG_ADVANCED_MAX_WORK_UNITS = 256
    JPEG_ADVANCED_MAX_SOURCE_BYTES = 32 * 1024 * 1024
    JPEG_ADVANCED_MAX_READ_OPERATIONS = 4096
    JPEG_ADVANCED_MAX_CANDIDATE_BYTES = 2 * 1024 * 1024
    JPEG_ADVANCED_MAX_SECONDS = 8.0
    JPEG_ADVANCED_MAX_RETAINED_BYTES = 16 * 1024 * 1024

    def __init__(self, disk_factory: DiskReaderFactory | None = None,
                 source_resolver=None, content_reference_store=None, source_factory=None):
        self.disk_factory = disk_factory if disk_factory is not None else disk_reader_factory()
        self.source_resolver = source_resolver
        self.source_factory = source_factory
        self.content_reference_store = (
            content_reference_store if content_reference_store is not None
            else NTFSContentReferenceStore()
        )

    @staticmethod
    def carving_checkpoint_profile():
        """Expose the carver semantics used to invalidate session checkpoints."""
        return {
            "signatureProfile": RawContentCarver._scan_profile(),
            "maxFileBytes": RawContentCarver.DEFAULT_MAX_FILE_BYTES,
            "maxDecodedPngBytes": RawContentCarver.DEFAULT_MAX_DECODED_PNG_BYTES,
        }

    def raw_candidate_state(self, snapshot):
        """Build a transient resume manifest from the committed catalog."""
        references = []
        retained_data = {}
        locations = {}
        for node in snapshot.catalog.nodes.values():
            candidate = node.candidate
            path = str(node.full_path).replace("\\", "/").casefold()
            if (candidate is None or "content_carving" not in candidate.discovery_methods
                    or not str(node.name).startswith("Carved_")
                    or "lost_files_deepscan/" not in path):
                continue
            stem, extension = os.path.splitext(node.name)
            encoded_offset = stem.removeprefix("Carved_")
            if (not encoded_offset
                    or any(character not in "0123456789abcdefABCDEF"
                           for character in encoded_offset)):
                raise ValueError("Committed carved candidate has an invalid offset identity")
            content = candidate.content_reference
            if content is None or content.sha256 is None:
                raise ValueError("Committed carved candidate has no integrity reference")
            offset = int(encoded_offset, 16)
            _, _, retained_node = self.content_reference_store.resolve(content.reference_id)
            record = getattr(retained_node, "record", None)
            data = getattr(record, "resident_data", None)
            raw_ranges = tuple(getattr(record, "raw_source_ranges", ()) or ())
            source_backed = raw_ranges == ((offset, offset + content.size_bytes),)
            if not source_backed and (
                data is None or len(data) != content.size_bytes
                or hashlib.sha256(data).hexdigest() != content.sha256
            ):
                raise ValueError("Committed carved candidate data is unavailable or changed")
            key = (offset, content.sha256)
            if data is not None:
                retained_data[key] = data
            references.append(CarvedCandidateReference(
                offset=offset,
                extension=extension.casefold(),
                size_bytes=int(content.size_bytes),
                sha256=content.sha256,
                range_end=getattr(record, "raw_candidate_range_end", None),
            ))
            path_parts = tuple(
                part for part in str(node.full_path).replace("\\", "/").split("/") if part
            )
            if path_parts and path_parts[-1].casefold() == node.name.casefold():
                path_parts = path_parts[:-1]
            locations[key] = (
                path_parts,
                node.properties.get("clusterAllocationStatus"),
            )
        return tuple(references), retained_data, locations

    def build(self, volume, progress_callback=None, include_orphaned=False, phase_callback=None,
              precomputed_orphans=None, precomputed_carving_ranges=None,
              carving_ranges_truncated=False, precomputed_uncertain_carving_ranges=None,
              uncertain_carving_ranges_truncated=None, carving_options=None,
              carving_checkpoint=None, carving_checkpoint_callback=None,
              raw_candidate_references=None, raw_session_candidate_limit=None,
              raw_session_retained_byte_limit=None,
              raw_candidate_data=None,
              raw_candidate_locations=None,
              png_recovery_progress=None,
              previous_raw_catalog_snapshot=None,
              png_scope_identity=None,
              raw_range_progress=None,
              range_page_progress=None,
              range_scope_key=None,
              range_start_index=0,
              candidate_restore_budget_bytes=None,
              jpeg_operation_budget_usage=None,
              allocation_status="free",
              reconstruction_ranges=None,
              cancellation_requested=None,
              defer_content_reference_commit=False):
        source = None
        if getattr(volume, "source_id", None) and self.source_factory is not None:
            source = self.source_factory(volume.source_id)
            disk = self.source_factory.open_reader(source)
        else:
            disk = self.disk_factory(volume.disk_number)
        try:
            self.content_reference_store.begin_catalog()
            source = getattr(disk, "source", None)
            if source is None and self.source_resolver is not None:
                source = self.source_resolver(volume.disk_number)
            if source is None:
                source = StorageSource(
                    source_id=f"physical-device:{int(volume.disk_number)}",
                    source_type="physical_disk",
                    display_name=f"Physical disk {volume.disk_number}",
                    size_bytes=int(getattr(disk, "size_bytes", disk.size)),
                    bytes_per_sector=int(getattr(disk, "bytes_per_sector", 512)),
                    locator=str(int(volume.disk_number)),
                )
            source_id = source.source_id
            volume_id = self._volume_identity(source_id, volume)
            builder = TreeBuilder(
                disk,
                volume.fragments_as_dicts(),
                volume.partition_offset,
                volume.record_size,
                cluster_size=volume.cluster_size,
                volume_size_bytes=volume.partition_size,
            )
            nodes = builder.build(progress_callback=progress_callback, phase_callback=phase_callback)
            content_carving_summary = None
            low_confidence_carving_summary = None
            recycle_bin_summary = None
            usn_journal_summary = None
            ntfs_log_file_summary = None
            updated_png_recovery_progress = None
            if include_orphaned:
                from infrastructure.recovery.extractor import Extractor

                if precomputed_orphans is None:
                    ghosts = GhostMFTCarver(disk).hunt(
                        volume,
                        allowed_extensions=Extractor.supported_extensions(),
                        existing_records=(node.record for node in nodes.values()),
                        progress_callback=progress_callback,
                        phase_callback=phase_callback,
                    )
                else:
                    allowed_extensions = {item.casefold() for item in Extractor.supported_extensions()}
                    existing_fingerprints = {
                        bytes(node.record.raw_data)
                        for node in nodes.values()
                        if getattr(node.record, "is_valid", False)
                    }
                    ghosts = {
                        synthetic_id: record for synthetic_id, record in precomputed_orphans.items()
                        if os.path.splitext(record.name)[1].casefold() in allowed_extensions
                        and bytes(record.raw_data) not in existing_fingerprints
                    }
                content_validator = CatalogContentValidator(
                    disk,
                    volume.partition_offset,
                    volume.partition_offset + volume.partition_size,
                    volume.cluster_size,
                )
                ghosts = self._validate_orphan_content(ghosts, content_validator)
                builder.inject_ghosts(ghosts)
                evidence_reader = NTFSFileContentReader(
                    disk,
                    volume.partition_offset,
                    volume.cluster_size,
                    volume_size_bytes=volume.partition_size,
                )
                ntfs_log_file_summary = NTFSLogFileEvidenceScanner().scan(
                    builder.nodes.values(), evidence_reader.iter_chunks,
                ).to_dict()
                recycle_bin_summary = self._add_recycle_bin_aliases(
                    builder, evidence_reader,
                )
                usn_journal_summary, usn_delete_events = self._scan_usn_journal(
                    builder.nodes.values(), evidence_reader,
                )
                usn_journal_summary.update(UsnMftCorrelator().correlate(
                    usn_delete_events,
                    builder,
                    content_validator,
                    Extractor.supported_extensions(),
                ))
                if precomputed_carving_ranges is not None:
                    (content_carving_summary, low_confidence_carving_summary,
                     updated_png_recovery_progress) = (
                        self._scan_content_carving(
                            disk,
                            builder,
                            precomputed_carving_ranges,
                            carving_ranges_truncated,
                            carving_options,
                            carving_checkpoint,
                            carving_checkpoint_callback,
                            precomputed_uncertain_carving_ranges,
                            uncertain_carving_ranges_truncated,
                            phase_callback,
                            raw_candidate_references,
                            raw_session_candidate_limit,
                            raw_session_retained_byte_limit,
                            raw_candidate_data,
                            raw_candidate_locations,
                            volume.partition_offset,
                            volume.partition_offset + volume.partition_size,
                            volume.cluster_size,
                             source_id,
                             volume_id,
                            png_recovery_progress,
                            previous_raw_catalog_snapshot,
                            png_scope_identity,
                            raw_range_progress,
                            range_page_progress,
                            range_scope_key,
                            range_start_index,
                            candidate_restore_budget_bytes,
                            source,
                            volume,
                            jpeg_operation_budget_usage,
                            cancellation_requested,
                            allocation_status,
                            reconstruction_ranges,
                        )
                    )
                nodes = builder.nodes
            recovery_catalog = self._to_recovery_catalog(
                nodes, builder.root_nodes, source, volume, volume_id,
            )
            snapshot = RecoveryCatalogSnapshot(
                catalog=recovery_catalog,
                source=source,
                source_id=source_id,
                volume_id=volume_id,
                filesystem_id="ntfs",
                orphan_scan_performed=bool(include_orphaned),
                content_carving_summary=content_carving_summary,
                parent_reference_issue_count=int(builder.parent_reference_issue_count),
                low_confidence_carving_summary=low_confidence_carving_summary,
                recycle_bin_summary=recycle_bin_summary,
                usn_journal_summary=usn_journal_summary,
                ntfs_log_file_summary=ntfs_log_file_summary,
                png_recovery_progress=updated_png_recovery_progress,
            )
            builder.release_source_tree()
            if not defer_content_reference_commit:
                self.content_reference_store.commit_catalog()
            return snapshot
        except Exception:
            self.content_reference_store.abort_catalog()
            raise
        finally:
            disk.close()

    @staticmethod
    def _volume_identity(source_id, volume):
        identity = [
            source_id,
            "ntfs",
            int(volume.partition_number),
            int(volume.partition_size),
            str(volume.partition_name or "").casefold(),
        ]
        encoded = json.dumps(identity, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _to_recovery_catalog(self, source_nodes, source_roots, source, volume, volume_id):
        source_id = source.source_id
        used_node_ids = set()
        converted = {}
        for source_node in source_nodes.values():
            record = source_node.record
            is_directory = bool(record.is_dir)
            properties = self._catalog_properties(source_node, record)
            candidate = None
            if not is_directory:
                resident_data = getattr(record, "resident_data", None)
                provenance = getattr(record, "fragment_reconstruction_evidence", None)
                raw_digest = getattr(record, "raw_content_sha256", None)
                digest = (
                    str(raw_digest) if raw_digest else
                    hashlib.sha256(bytes(resident_data)).hexdigest()
                    if resident_data is not None else
                    str(provenance.get("candidateSha256"))
                    if isinstance(provenance, dict) and provenance.get("candidateSha256") else None
                )
                logical_identity = getattr(record, "original_path", None)
                if not logical_identity and not self._is_generated_recovery_path(source_node.full_path):
                    logical_identity = source_node.full_path
                if not logical_identity and digest is None:
                    candidate_id = uuid.uuid4().hex
                else:
                    candidate_id = stable_candidate_id(
                        source_id,
                        volume_id,
                        logical_identity,
                        int(record.file_size),
                        digest,
                    )
                if candidate_id in used_node_ids:
                    candidate_id = uuid.uuid4().hex
                used_node_ids.add(candidate_id)
                allocation = self._allocation_state(record)
                fragment_reconstruction = bool(
                    getattr(source_node, "is_fragment_reconstructed", False)
                )
                complete = bool(getattr(record, "data_is_complete", False))
                valid = bool(getattr(record, "is_valid", True))
                consistent = getattr(record, "is_metadata_consistent", True)
                reference = ContentReference(
                    reference_id=candidate_id,
                    source_id=source_id,
                    size_bytes=int(record.file_size),
                    sha256=digest,
                )
                self.content_reference_store.register(
                    candidate_id, source, volume, source_node,
                )
                if fragment_reconstruction and isinstance(provenance, dict):
                    evidence = RecoveryEvidence(
                        "fragment_reconstruction",
                        str(provenance.get("strategy", "png_idat")),
                        tuple(sorted((
                            ("signatureOffset", provenance.get("signatureOffset")),
                            ("sourceOffsets", ",".join(map(
                                str, provenance.get("sourceRanges", ()),
                            ))),
                            ("validation", provenance.get("validation")),
                        ))),
                    )
                elif getattr(record, "historical_integrity_unknown", False):
                    evidence = RecoveryEvidence(
                        "content_carving", "mpeg_layer_iii_frame_sequence",
                        (("boundary", "unknown"), ("playability", "not_decoded")),
                    )
                elif getattr(record, "raw_content_sha256", None):
                    evidence = RecoveryEvidence(
                        "content_carving", "contiguous_iso_bmff_structure",
                        (("boundary", "declared_top_level_boxes"),
                         ("historicalIntegrity", "unknown"),
                         ("digestPurpose", "catalog_freshness_only")),
                    )
                else:
                    evidence = RecoveryEvidence(
                        "filesystem_metadata",
                        str(getattr(record, "recovery_source", None) or "ntfs"),
                        tuple(sorted((
                            ("recordNumber", getattr(record, "index", None)),
                            ("sequenceNumber", getattr(record, "sequence_number", None)),
                            ("physicalOffset", getattr(record, "mft_offset", None)),
                        ))),
                    )
                candidate = RecoveryCandidate(
                    candidate_id=candidate_id,
                    source_id=source_id,
                    volume_id=volume_id,
                    name=record.name,
                    original_path=getattr(record, "original_path", None),
                    size_bytes=int(record.file_size),
                    filesystem_id="ntfs",
                    discovery_methods=(self._discovery_method(source_node),),
                    evidence=(evidence,),
                    deletion_state=(
                        "unknown" if fragment_reconstruction else
                        "deleted" if not getattr(record, "is_allocated", True) else "not_deleted"
                    ),
                    allocation_state=allocation,
                    integrity_state=(
                        "unknown" if (fragment_reconstruction
                                      or getattr(record, "historical_integrity_unknown", False)
                                      or getattr(record, "raw_content_sha256", None)) else
                        "validated" if valid and consistent is not False else "partial"
                    ),
                    recoverability=(
                        "unavailable" if getattr(record, "data_unsupported_reason", None)
                        else "recoverable" if complete else "partial"
                    ),
                    content_reference=reference,
                )
                node_id = candidate_id
            else:
                node_id = self._folder_identity(source_id, volume_id, source_node.full_path)
                if node_id in used_node_ids:
                    node_id = "folder:" + uuid.uuid4().hex
                used_node_ids.add(node_id)
            converted[id(source_node)] = CatalogNode(
                node_id=node_id,
                name=record.name,
                full_path=source_node.full_path,
                is_directory=is_directory,
                size_bytes=int(record.file_size),
                candidate=candidate,
                properties=properties,
            )

        for source_node in source_nodes.values():
            node = converted[id(source_node)]
            node.parent = converted.get(id(source_node.parent)) if source_node.parent else None
            node.children.extend(
                converted[id(child)] for child in source_node.children
                if id(child) in converted
            )
        by_id = {node.node_id: node for node in converted.values()}
        roots = [converted[id(node)] for node in source_roots if id(node) in converted]
        return RecoveryCatalog(by_id, roots)

    @staticmethod
    def _folder_identity(source_id, volume_id, path):
        payload = json.dumps(
            [source_id, volume_id, os.path.normcase(path).replace("\\", "/").casefold()],
            separators=(",", ":"),
        ).encode("utf-8")
        return "folder:" + hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _is_generated_recovery_path(path):
        normalized = str(path).replace("\\", "/").casefold()
        return normalized.startswith("lost_files_deepscan/")

    @staticmethod
    def _discovery_method(node):
        if getattr(node, "is_fragment_reconstructed", False):
            return "fragment_reconstruction"
        if getattr(node, "is_content_carved", False):
            return "content_carving"
        if getattr(node, "is_orphaned", False):
            return "orphan_mft"
        return "filesystem_metadata"

    @staticmethod
    def _allocation_state(record):
        evidence = getattr(record, "cluster_allocation_evidence", None)
        status = evidence.get("status") if isinstance(evidence, dict) else None
        status = status or getattr(record, "cluster_allocation_status", None)
        return status if status in {"free", "allocated", "mixed"} else "unknown"

    @classmethod
    def _catalog_properties(cls, node, record):
        extent_resolution = getattr(record, "data_extent_resolution", None)
        raw_allocation = getattr(record, "cluster_allocation_status", None)
        allocation_evidence = getattr(record, "cluster_allocation_evidence", None)
        if isinstance(allocation_evidence, dict):
            raw_allocation = allocation_evidence.get("status") or raw_allocation
        if raw_allocation not in {
            "free", "allocated", "mixed", "unknown", "bitmap_unobserved", "possibly_reused",
        }:
            raw_allocation = cls._allocation_state(record)
        return {
            "isDeleted": not bool(getattr(record, "is_allocated", True)),
            "isOrphaned": bool(getattr(node, "is_orphaned", False)),
            "isContentCarved": bool(getattr(node, "is_content_carved", False)),
            "contentValidation": getattr(record, "catalog_content_validation", None),
            "clusterAllocationStatus": raw_allocation,
            "metadataConsistent": getattr(record, "is_metadata_consistent", None),
            "recoverySource": getattr(record, "recovery_source", None),
            "originalPath": getattr(record, "original_path", None),
            "deletionTimestampUtc": getattr(record, "deletion_timestamp_utc", None),
            "originalSizeBytes": getattr(record, "recycle_bin_original_size_bytes", None),
            "dataExtentResolution": extent_resolution,
            "dataExtentResolutionReason": getattr(record, "data_extent_resolution_reason", None),
            "dataExtentCount": getattr(record, "data_extent_count", None),
            "fragmentReconstruction": getattr(record, "fragment_reconstruction_evidence", None),
        }

    def _scan_content_carving(
        self, disk, builder, ranges, ranges_truncated, options, checkpoint,
        checkpoint_callback, uncertain_ranges, uncertain_ranges_truncated,
        phase_callback, raw_candidate_references=None, raw_session_candidate_limit=None,
        raw_session_retained_byte_limit=None, raw_candidate_data=None,
        raw_candidate_locations=None, volume_start=0, volume_end=None, cluster_size=4096,
        source_id="", volume_id="", png_recovery_progress=None,
        previous_raw_catalog_snapshot=None,
        png_scope_identity=None,
        raw_range_progress=None, range_page_progress=None,
        range_scope_key=None, range_start_index=0,
        candidate_restore_budget_bytes=None, source=None, volume=None,
        jpeg_operation_budget_usage=None,
        cancellation_requested=None,
        allocation_status="free",
        reconstruction_ranges=None,
    ):
        """Run trusted and bounded low-confidence carving passes for one volume."""
        carver_options = {}
        if options is not None:
            candidate_read_bytes_per_format = (
                int(getattr(options, "max_candidate_read_mib_per_format", 256))
                * 1024**2
            )
            carver_options = {
                "max_scan_bytes": max(
                    0,
                    int(options.scan_budget_gib) * 1024**3
                    - int((raw_range_progress or {}).get("totalScanBytes", 0)),
                ),
                "max_files": min(
                    int(options.max_files), int(raw_session_candidate_limit),
                ) if raw_session_candidate_limit is not None else int(options.max_files),
                "max_total_file_bytes": int(
                    getattr(options, "max_retained_mib", 128)
                ) * 1024**2,
                "max_candidate_read_bytes_per_format": candidate_read_bytes_per_format,
                "max_candidate_read_bytes": candidate_read_bytes_per_format * 3,
            }
        if raw_session_retained_byte_limit is not None:
            carver_options["max_total_file_bytes"] = min(
                carver_options.get("max_total_file_bytes", 128 * 1024**2),
                int(raw_session_retained_byte_limit),
            )
        if candidate_restore_budget_bytes is not None:
            carver_options["max_candidate_restore_bytes"] = max(
                0, int(candidate_restore_budget_bytes),
            )
        reconstruction_enabled = bool(getattr(
            options, "enable_png_fragment_reconstruction", False,
        ))
        jpeg_reconstruction_enabled = bool(getattr(
            options, "enable_jpeg_fragment_reconstruction", False,
        ))
        session_scoped_continuation = bool(png_scope_identity)
        retained_png_fragment_candidates = ()
        reconstruction_revalidation_bytes = 0
        reconstruction_source_changed = False
        if reconstruction_enabled and previous_raw_catalog_snapshot is not None:
            retained_png_fragment_candidates, reconstruction_revalidation_bytes, reconstruction_source_changed = (
                self._revalidate_png_fragment_candidates(
                    disk,
                    previous_raw_catalog_snapshot,
                    ((int(volume_start), int(volume_end)),),
                    volume_start=volume_start,
                    volume_end=volume_end,
                )
            )
        if reconstruction_source_changed:
            checkpoint = None
            png_recovery_progress = None
        if jpeg_reconstruction_enabled and isinstance(jpeg_operation_budget_usage, dict):
            if "jpegSignatureHistoryComplete" not in jpeg_operation_budget_usage:
                starts_at_first_byte = (
                    checkpoint is None
                    or not ranges
                    or (
                        checkpoint.range_index == 0
                        and checkpoint.next_offset == ranges[0][0]
                        and checkpoint.bytes_scanned == 0
                    )
                )
                jpeg_operation_budget_usage["jpegSignatureHistoryComplete"] = (
                    starts_at_first_byte
                )

        carving = RawContentCarver(disk, **carver_options).scan(
            ranges,
            progress_callback=self._phase_progress(
                phase_callback,
                "unknown_allocation_search"
                if allocation_status == "unknown" else "content_carving",
            ),
            resume_checkpoint=checkpoint,
            retained_candidates=raw_candidate_references,
            retained_candidate_data=raw_candidate_data,
            candidate_restore_ranges=(
                ((int(volume_start), int(volume_end)),)
                if raw_candidate_references is not None else None
            ),
            candidate_ranges=(
                ((int(volume_start), min(
                    int(volume_end), int(volume_start) + int(
                        getattr(options, "scan_budget_gib", 1)
                    ) * 1024**3,
                )),)
                if allocation_status == "unknown" and volume_end is not None
                else ranges
            ),
            require_all_retained_candidates=raw_candidate_references is not None,
            checkpoint_callback=checkpoint_callback,
            ranges_truncated=bool(ranges_truncated),
            collect_png_signatures=reconstruction_enabled,
            collect_jpeg_signatures=jpeg_reconstruction_enabled,
            cancellation_requested=cancellation_requested,
            defer_png_signature_scan=bool(
                png_recovery_progress is not None
                and png_recovery_progress.window_signature_count
                and not jpeg_reconstruction_enabled
            ),
        )
        candidate_catalog = CarvedCandidateCatalog(
            builder,
            disk.size,
            max_files=raw_session_candidate_limit,
            max_retained_bytes=raw_session_retained_byte_limit,
            retained_candidate_data=raw_candidate_data,
            retained_candidate_locations=raw_candidate_locations,
        )
        candidate_catalog.add(
            carving.files, ("Lost_Files_DeepScan", "ContentCarving"),
            allocation_status=allocation_status,
        )
        candidate_catalog.add(
            retained_png_fragment_candidates,
            ("Lost_Files_DeepScan", "PNGFragmentHypotheses"),
            allocation_status=allocation_status,
        )
        fragment_ranges = tuple(reconstruction_ranges or ranges)
        retained_jpeg_candidates = ()
        jpeg_revalidation_bytes = 0
        jpeg_source_changed = False
        if jpeg_reconstruction_enabled and previous_raw_catalog_snapshot is not None:
            retained_jpeg_candidates, jpeg_revalidation_bytes, jpeg_source_changed = (
                self._revalidate_jpeg_candidates(
                    disk, previous_raw_catalog_snapshot, fragment_ranges,
                    volume_start=volume_start, volume_end=volume_end,
                    source_identity=source_id,
                )
            )
            candidate_catalog.add(
                retained_jpeg_candidates,
                ("Lost_Files_DeepScan", "JPEGFragmentHypotheses"),
                allocation_status=allocation_status,
            )
        signature_offsets = carving.png_signature_offsets
        window_identity = hashlib.sha256(
            json.dumps(signature_offsets, separators=(",", ":")).encode("ascii"),
        ).hexdigest()
        if png_scope_identity is None:
            png_scope_identity = hashlib.sha256(json.dumps({
                "source": source_id,
                "volume": volume_id,
                "ranges": ranges,
                "reconstruction": reconstruction_enabled,
            }, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        if (png_recovery_progress is None
                or png_recovery_progress.scope_identity != png_scope_identity):
            png_recovery_progress = PngRecoveryProgress(
                scope_identity=png_scope_identity,
                signature_window_identity=window_identity,
                window_signature_count=len(signature_offsets),
                discovered_signatures=len(signature_offsets),
            )
        elif png_recovery_progress.signature_window_identity != window_identity:
            previous_window_count = png_recovery_progress.window_signature_count
            png_recovery_progress = replace(
                png_recovery_progress,
                signature_window_identity=window_identity,
                window_signature_count=len(signature_offsets),
                discovered_signatures=(
                    png_recovery_progress.discovered_signatures + len(signature_offsets)
                ),
                completed_windows=(
                    png_recovery_progress.completed_windows
                    + (1 if previous_window_count else 0)
                ),
                reconstruction_next_index=0,
                reconstruction_outcomes=(),
                reconstruction_stop_reason="pending",
            )
        if reconstruction_revalidation_bytes:
            png_recovery_progress = replace(
                png_recovery_progress,
                reconstruction_bytes_read=(
                    png_recovery_progress.reconstruction_bytes_read
                    + reconstruction_revalidation_bytes
                ),
                reconstruction_retained_bytes=sum(
                    len(item.data) for item in retained_png_fragment_candidates
                ),
            )
        if not reconstruction_enabled:
            png_recovery_progress = None
        updated_png_recovery_progress = png_recovery_progress
        if updated_png_recovery_progress is not None:
            updated_png_recovery_progress = replace(
                updated_png_recovery_progress,
                discovery_bytes_read=max(
                    updated_png_recovery_progress.discovery_bytes_read,
                    carving.cumulative_bytes_scanned,
                ),
            )
        reconstruction_summary = None
        payload_reconstruction_summary = None
        if reconstruction_enabled:
            if phase_callback is not None:
                phase_callback("png_fragment_reconstruction", 0, 0)
            updated_png_recovery_progress, reconstruction_summary = reconstruct_png_window(
                disk, candidate_catalog, carving, fragment_ranges, ranges_truncated=False
                if reconstruction_ranges is not None else ranges_truncated,
                volume_start=volume_start, volume_end=volume_end, cluster_size=cluster_size,
                progress=updated_png_recovery_progress,
                retained_png_fragment_candidates=retained_png_fragment_candidates,
                allocation_status=allocation_status,
            )
            if phase_callback is not None:
                phase_callback("png_payload_reconstruction", 0, 0)
            payload_reconstruction_summary = reconstruct_png_payload_fragments(
                disk, candidate_catalog, signature_offsets, fragment_ranges,
                volume_start=volume_start, volume_end=volume_end,
                cluster_size=cluster_size, source=source, volume=volume,
                source_id=source_id,
                cancelled=cancellation_requested,
                source_resolver=self.source_resolver,
                ranges_complete=(
                    not carving.scan_limit_reached
                    and not carving.png_signature_set_truncated
                    and not ranges_truncated
                    and bool((range_page_progress or {}).get(
                        "reconstructionScopeComplete", True,
                    ))
                    and (carving.checkpoint is None
                         or carving.checkpoint.range_index >= len(ranges))
                ),
                allocation_status=allocation_status,
            )
        jpeg_reconstruction_summary = None
        if jpeg_reconstruction_enabled:
            if phase_callback is not None:
                phase_callback("jpeg_reconstruction", 0, 0)
            from infrastructure.filesystems.ntfs.catalog_jpeg import (
                JpegCatalogLimits, reconstruct_jpeg_candidates,
            )
            jpeg_reconstruction_summary = reconstruct_jpeg_candidates(
                disk,
                candidate_catalog,
                carving,
                ranges,
                ranges_truncated=(False if reconstruction_ranges is not None else ranges_truncated),
                volume_start=volume_start,
                volume_end=volume_end,
                cluster_size=cluster_size,
                source=source,
                volume=volume,
                source_id=source_id,
                source_resolver=self.source_resolver,
                catalog_limits=JpegCatalogLimits(
                    signatures=self.JPEG_ADVANCED_MAX_SIGNATURES,
                    work_units=self.JPEG_ADVANCED_MAX_WORK_UNITS,
                    source_bytes=self.JPEG_ADVANCED_MAX_SOURCE_BYTES,
                    read_operations=self.JPEG_ADVANCED_MAX_READ_OPERATIONS,
                    candidate_bytes=self.JPEG_ADVANCED_MAX_CANDIDATE_BYTES,
                    seconds=self.JPEG_ADVANCED_MAX_SECONDS,
                    retained_bytes=self.JPEG_ADVANCED_MAX_RETAINED_BYTES,
                ),
                operation_budget=jpeg_operation_budget_usage,
                cancelled=cancellation_requested,
                range_page_progress=range_page_progress,
                phase_callback=phase_callback,
                allocation_status=allocation_status,
            )
        budget_gib = options.scan_budget_gib if options is not None else 1
        retained_budget_mib = (
            getattr(options, "max_retained_mib", 128) if options is not None else 128
        )
        trusted_summary = {
            "filesFound": len(carving.files),
            **self._format_metrics(carving),
            "candidateReadCapBytes": carving.candidate_read_cap_bytes,
            "candidateReadCapBytesPerFormat": carving.candidate_read_cap_bytes_per_format,
            "maxFileBytes": carving.max_file_bytes,
            "maxDecodedPngBytes": carving.max_decoded_png_bytes,
            "scanByteCap": carving.max_scan_bytes,
            "scanBudgetGiB": budget_gib,
            "rangeCollectionCapBytes": budget_gib * 1024**3,
            "retainedBudgetMiB": retained_budget_mib,
            "rangeBytesRetained": sum(end - start for start, end in ranges),
            "retainedBytesCap": carving.max_total_file_bytes,
            "fileCountCap": carving.max_files,
            "bytesScanned": carving.bytes_scanned,
            "cumulativeBytesScanned": carving.cumulative_bytes_scanned,
            "resumeAvailable": carving.checkpoint is not None,
            "candidateRestoreBytesRead": carving.candidate_restore_bytes_read,
            "scanLimitReached": carving.scan_limit_reached,
            "candidateBytesRead": carving.candidate_bytes_read,
            "candidateLimitReached": carving.candidate_limit_reached,
            "fileCountLimitReached": carving.file_count_limit_reached,
            "retainedBytesLimitReached": carving.retained_bytes_limit_reached,
            "rangeCount": len(ranges),
            "rangeCollectionTruncated": bool(ranges_truncated),
            "rangePage": {
                "startIndex": int((range_page_progress or {}).get(
                    "rangeWindowStartIndex", range_start_index,
                )),
                "endIndex": int((range_page_progress or {}).get(
                    "rangeWindowEndIndex", range_start_index + len(ranges),
                )),
                "observedRangeCount": int((range_page_progress or {}).get(
                    "observedRangeCount", len(ranges),
                )),
                "retainedRangeCount": len(ranges),
                "eligibleBytes": sum(end - start for start, end in ranges),
                "previouslyExaminedRangeCount": int(range_start_index),
                "pendingRangeCount": int((range_page_progress or {}).get(
                    "pendingRangeCount", 0,
                )),
                "omittedRangeCount": int((range_page_progress or {}).get(
                    "pendingRangeCount", 0,
                )),
                "unreadableRangeCount": None,
                "allocationEvidenceExcludedRangeCount": (
                    int(range_page_progress["allocationEvidenceExcludedRangeCount"])
                    if "allocationEvidenceExcludedRangeCount" in (range_page_progress or {})
                    else None
                ),
                "allocationEvidenceExcludedClusterCount": (
                    int(range_page_progress["allocationEvidenceExcludedClusterCount"])
                    if "allocationEvidenceExcludedClusterCount" in (range_page_progress or {})
                    else None
                ),
                "collectionScopeComplete": not bool(ranges_truncated),
                "scanScopeComplete": (
                    carving.bytes_scanned >= sum(end - start for start, end in ranges)
                    and not carving.scan_limit_reached
                    and not carving.candidate_limit_reached
                    and not carving.file_count_limit_reached
                    and not carving.retained_bytes_limit_reached
                ),
                "byteLimitReached": bool((range_page_progress or {}).get(
                    "byteLimitReached", False,
                )),
                "truncated": bool(ranges_truncated),
                "scopeKey": range_scope_key,
                "allocationBitmapSha256": (
                    (range_page_progress or {}).get("bitmapSha256")
                    or (raw_range_progress or {}).get("bitmapSha256")
                ),
                "cumulativeBytesScanned": (
                    int((raw_range_progress or {}).get("totalScanBytes", 0))
                    + int(carving.bytes_scanned)
                ),
            },
            "confidence": (
                "trusted_free_space" if allocation_status == "free"
                else "allocation_unknown"
            ),
            "stopReason": self._carving_stop_reason(
                carving, ranges_truncated,
                session_limit_reached=(candidate_catalog.session_limit_reached
                    or (carving.file_count_limit_reached
                        and raw_session_candidate_limit is not None
                        and carving.max_files == int(raw_session_candidate_limit))
                    or (carving.retained_bytes_limit_reached
                        and raw_session_retained_byte_limit is not None
                        and carving.max_total_file_bytes == int(raw_session_retained_byte_limit))),
            ),
        }
        if carving.cancelled:
            trusted_summary["stopReason"] = "cancelled"
        if reconstruction_summary is not None:
            trusted_summary["pngFragmentReconstruction"] = reconstruction_summary
        if payload_reconstruction_summary is not None:
            trusted_summary["pngPayloadFragmentReconstruction"] = payload_reconstruction_summary
        if jpeg_reconstruction_summary is not None:
            trusted_summary["jpegFragmentReconstruction"] = jpeg_reconstruction_summary
        raw_scan_complete = (
            not carving.scan_limit_reached
            and not carving.png_signature_set_truncated
            and not (jpeg_reconstruction_enabled and carving.jpeg_signature_set_truncated)
            and not ranges_truncated
            and (carving.checkpoint is None
                 or carving.checkpoint.range_index >= len(ranges))
        )
        updated_png_recovery_progress = finish_png_window(
            carving, updated_png_recovery_progress, trusted_summary,
            raw_scan_complete=raw_scan_complete, session_scoped=session_scoped_continuation,
            checkpoint_callback=checkpoint_callback,
        )
        low_confidence_summary = None
        if uncertain_ranges is not None and allocation_status == "free":
            low_confidence_summary = self._scan_low_confidence_ranges(
                disk,
                candidate_catalog,
                uncertain_ranges,
                uncertain_ranges_truncated or {},
                phase_callback,
            )
            if candidate_catalog.session_limit_reached:
                trusted_summary["stopReason"] = "session_limit"
                trusted_summary["sessionLimitReached"] = True
        if allocation_status == "unknown":
            page = range_page_progress or {}
            pending_pages = int(page.get("pendingRangeCount", 0))
            selected_window_bytes = sum(end - start for start, end in ranges)
            examined_window_bytes = min(
                selected_window_bytes, max(0, int(carving.bytes_scanned)),
            )
            trusted_summary["allocationIndependentSearch"] = {
                "status": (
                    "window_scanned" if examined_window_bytes == selected_window_bytes
                    else "partial_window" if examined_window_bytes > 0
                    else "not_examined"
                ),
                "allocationEvidence": "unknown",
                "windowStartIndex": int(page.get("rangeWindowStartIndex", range_start_index)),
                "windowEndIndex": int(page.get("rangeWindowEndIndex", range_start_index + 1)),
                "windowBytes": selected_window_bytes,
                "examinedBytes": examined_window_bytes,
                "pendingWindowCount": pending_pages,
                "stopReason": trusted_summary["stopReason"],
                "continuationSupported": True,
                "candidateScope": "signatures in this window; reconstruction continuations across selected volume",
                "historicalIntegrity": "unknown",
            }
            if pending_pages and trusted_summary.get("stopReason") == "scope_complete":
                trusted_summary["stopReason"] = "advanced_recovery_pending"
        return trusted_summary, low_confidence_summary, updated_png_recovery_progress

    def raw_png_recovery_results_are_current(self, source, snapshot, eligible_ranges,
                                             *, volume_start, volume_end):
        """Revalidate cached PNG evidence before reusing a completed session catalog."""
        progress = snapshot.png_recovery_progress
        has_fragment_candidates = any(
            node.candidate is not None
            and "fragment_reconstruction" in node.candidate.discovery_methods
            for node in snapshot.catalog.nodes.values()
        )
        if not has_fragment_candidates:
            return True, 0
        if self.source_factory is None:
            raise RuntimeError("PNG recovery cache cannot be revalidated without a source reader")

        disk = self.source_factory.open_reader(source)
        fragment_bytes_read = 0
        try:
            if has_fragment_candidates:
                from infrastructure.carving.png_idat_fragment_reconstructor import (
                    PNGIDATFragmentReconstructor,
                )

                valid_candidates, fragment_bytes_read, fragment_changed = self._revalidate_png_fragment_candidates(
                    disk,
                    snapshot,
                    eligible_ranges,
                    volume_start=volume_start,
                    volume_end=volume_end,
                    remaining_bytes=max(
                        0,
                        PNGIDATFragmentReconstructor.READS_PER_PASS
                        * PNGIDATFragmentReconstructor.MAX_PASSES
                        - (progress.reconstruction_bytes_read if progress is not None else 0),
                    ),
                )
                if fragment_changed or not valid_candidates:
                    return False, fragment_bytes_read
            return True, fragment_bytes_read
        finally:
            disk.close()

    def raw_jpeg_recovery_results_are_current(self, source, snapshot, eligible_ranges,
                                              *, volume_start, volume_end):
        """Revalidate cached JPEG fragment and EXIF component source ranges."""
        has_jpeg_candidates = any(
            node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy") in {
                "jpeg_fragment_reconstruction", "jpeg_exif_thumbnail",
            }
            for node in snapshot.catalog.nodes.values()
        )
        if not has_jpeg_candidates:
            return True, 0
        if self.source_factory is None:
            raise RuntimeError("JPEG recovery cache cannot be revalidated without a source reader")
        disk = self.source_factory.open_reader(source)
        try:
            validate_source = getattr(disk, "validate_source", None)
            if callable(validate_source) and validate_source() != source.source_id:
                return False, 0
            _candidates, bytes_read, changed = self._revalidate_jpeg_candidates(
                disk,
                snapshot,
                eligible_ranges,
                volume_start=volume_start,
                volume_end=volume_end,
                source_identity=source.source_id,
            )
            return not changed, bytes_read
        finally:
            disk.close()

    def _revalidate_png_fragment_candidates(
        self, disk, snapshot, eligible_ranges, *, volume_start, volume_end,
        remaining_bytes=None,
    ):
        from infrastructure.carving.png_idat_fragment_reconstructor import (
            PNGIDATFragmentReconstructor,
        )

        ranges = tuple(sorted((int(start), int(end)) for start, end in eligible_ranges))
        candidates = []
        bytes_read = 0
        source_changed = False
        for node in snapshot.catalog.nodes.values():
            candidate = node.candidate
            if (candidate is None
                    or "fragment_reconstruction" not in candidate.discovery_methods):
                continue
            evidence = node.properties.get("fragmentReconstruction") or {}
            strategy = evidence.get("strategy")
            if strategy not in {
                "aligned_complete_idat_chunks", "single_idat_payload_split",
            }:
                source_changed = True
                continue
            try:
                reference = candidate.content_reference
                if reference is None or reference.sha256 is None:
                    raise ValueError("Missing fragment candidate reference")
                _, _, retained_node = self.content_reference_store.resolve(
                    reference.reference_id,
                )
                retained_value = retained_node.record.resident_data
                retained_data = None if retained_value is None else bytes(retained_value)
                source_ranges = tuple(
                    (int(start), int(end)) for start, end in evidence["sourceRanges"]
                )
                signature_offset = int(evidence["signatureOffset"])
                ordered_fragments = evidence.get("orderedFragments")
                if ordered_fragments is not None:
                    ordered_fragments = tuple(
                        (int(index), int(start), int(end))
                        for index, start, end in ordered_fragments
                    )
            except (KeyError, TypeError, ValueError):
                source_changed = True
                continue
            total = sum(end - start for start, end in source_ranges)
            # sourceRanges is in logical reconstruction order. Its sequence
            # implies dense logical offsets by cumulative extent length; use
            # a separate physical ordering only for overlap validation.
            physical_ranges = tuple(sorted(source_ranges))
            if (not source_ranges or total <= 0
                    or signature_offset != source_ranges[0][0]
                    or total != reference.size_bytes
                    or total > PNGIDATFragmentReconstructor.MAX_CANDIDATE_BYTES
                    or any(start < volume_start or end > volume_end or end <= start
                           for start, end in source_ranges)
                    or any(left[1] > right[0]
                           for left, right in zip(physical_ranges, physical_ranges[1:]))
                    or any(not any(low <= start and end <= high for low, high in ranges)
                           for start, end in source_ranges)
                    or (ordered_fragments is not None
                        and ordered_fragments != tuple(
                            (index, start, end)
                            for index, (start, end) in enumerate(source_ranges)
                        ))):
                source_changed = True
                continue
            byte_limit = (
                PNGIDATFragmentReconstructor.READS_PER_PASS
                * PNGIDATFragmentReconstructor.MAX_PASSES
                if remaining_bytes is None else max(0, int(remaining_bytes))
            )
            if bytes_read + total > byte_limit:
                raise RuntimeError(
                    "PNG fragment result revalidation reached the cumulative session read limit; "
                    "the previous catalog generation was preserved."
                )
            data_parts = []
            for start, end in source_ranges:
                part = bytes(disk.read_at(start, end - start))
                bytes_read += len(part)
                if len(part) != end - start:
                    raise OSError(f"Short PNG fragment source revalidation read at {start:#x}")
                data_parts.append(part)
            data = b"".join(data_parts)
            if (len(data) != reference.size_bytes
                    or (retained_data is not None and data != retained_data)
                    or hashlib.sha256(data).hexdigest() != reference.sha256):
                source_changed = True
                continue
            candidates.append(CarvedContent(
                offset=signature_offset,
                extension=".png",
                data=data,
                strategy="png_fragment_reconstruction",
                evidence=dict(evidence),
            ))
        return tuple(candidates), bytes_read, source_changed

    def _revalidate_jpeg_candidates(
        self, disk, snapshot, eligible_ranges, *, volume_start, volume_end,
        source_identity, remaining_bytes=32 * 1024 * 1024,
    ):
        """Revalidate cached JPEG hypotheses before carrying them into a new page."""
        from infrastructure.formats.jpeg.entropy import validate_baseline_jpeg
        from infrastructure.formats.jpeg.validator import valid_jpeg

        ranges = tuple(sorted((int(start), int(end)) for start, end in eligible_ranges))
        candidates = []
        bytes_read = 0
        source_changed = False
        for node in snapshot.catalog.nodes.values():
            candidate = node.candidate
            evidence = node.properties.get("fragmentReconstruction") or {}
            strategy = evidence.get("strategy")
            if strategy not in {"jpeg_fragment_reconstruction", "jpeg_exif_thumbnail"}:
                continue
            try:
                reference = candidate.content_reference
                source_ranges = tuple(
                    (int(start), int(end)) for start, end in evidence["sourceRanges"]
                )
                if (candidate is None or reference is None or reference.sha256 is None
                        or evidence.get("searchComplete") is not True
                        or evidence.get("searchClassification") not in {
                            "unique_structural_hypothesis_in_scope",
                            "unique_referenced_component_in_scope",
                        }):
                    raise ValueError("JPEG provenance is incomplete")
                if sum(end - start for start, end in source_ranges) != reference.size_bytes:
                    raise ValueError("JPEG extent size changed")
            except (AttributeError, KeyError, TypeError, ValueError):
                source_changed = True
                continue
            physical_ranges = tuple(sorted(source_ranges))
            if (not source_ranges or reference.size_bytes <= 0
                    or reference.size_bytes > self.JPEG_ADVANCED_MAX_CANDIDATE_BYTES
                    or any(start < volume_start or end > volume_end or end <= start
                           for start, end in source_ranges)
                    or any(left[1] > right[0]
                           for left, right in zip(physical_ranges, physical_ranges[1:]))
                    or any(not any(low <= start and end <= high for low, high in ranges)
                           for start, end in source_ranges)):
                source_changed = True
                continue
            if bytes_read + reference.size_bytes > max(0, int(remaining_bytes)):
                raise RuntimeError(
                    "JPEG fragment revalidation reached the cumulative session read limit; "
                    "the previous catalog generation was preserved."
                )
            data_parts = []
            for start, end in source_ranges:
                part = bytes(disk.read_at(start, end - start))
                bytes_read += len(part)
                if len(part) != end - start:
                    raise OSError(f"Short JPEG fragment revalidation read at {start:#x}")
                data_parts.append(part)
            data = b"".join(data_parts)
            if (hashlib.sha256(data).hexdigest() != reference.sha256
                    or not valid_jpeg(data)
                    or validate_baseline_jpeg(data).status != "valid"):
                source_changed = True
                continue
            candidates.append(CarvedContent(
                offset=int(evidence.get("signatureOffset", source_ranges[0][0])),
                extension=".jpg",
                data=data,
                strategy=strategy,
                evidence=dict(evidence),
            ))
        return tuple(candidates), bytes_read, source_changed

    def _scan_low_confidence_ranges(
        self, disk, candidate_catalog, uncertain_ranges, truncation, phase_callback,
    ):
        summary = {}
        passes = (
            ("bitmapUnobserved", "bitmap_unobserved", "BitmapUnobserved",
             "content_carving_unobserved"),
            ("possiblyReused", "possibly_reused", "PossiblyReused",
             "content_carving_reused"),
        )
        for key, allocation_status, folder_name, phase_name in passes:
            ranges = tuple(uncertain_ranges.get(key, ()))
            low_carver = RawContentCarver(
                disk,
                max_scan_bytes=self.LOW_CONFIDENCE_MAX_SCAN_BYTES,
                max_candidate_read_bytes=self.LOW_CONFIDENCE_MAX_CANDIDATE_READ_BYTES,
                max_candidate_read_bytes_per_format=(
                    self.LOW_CONFIDENCE_MAX_CANDIDATE_READ_BYTES_PER_FORMAT
                ),
                max_file_bytes=self.LOW_CONFIDENCE_MAX_FILE_BYTES,
                max_total_file_bytes=self.LOW_CONFIDENCE_MAX_TOTAL_FILE_BYTES,
                max_files=self.LOW_CONFIDENCE_MAX_FILES,
            )
            low_carving = low_carver.scan(
                ranges,
                progress_callback=self._phase_progress(phase_callback, phase_name),
            )
            added = candidate_catalog.add(
                low_carving.files,
                ("Lost_Files_DeepScan", "LowConfidence", folder_name),
                allocation_status=allocation_status,
            )
            summary[key] = self._carving_summary(
                low_carving,
                ranges,
                bool(truncation.get(key, False)),
                confidence="low",
                allocation_status=allocation_status,
                catalog_items_added=added,
            )
            summary[key]["rangeBytesRetained"] = sum(
                end - start for start, end in ranges
            )
            summary[key]["rangeCollectionCapBytes"] = (
                ClusterAllocationEvidence.DEFAULT_UNCERTAIN_RANGE_BYTES
            )
            scope_complete = summary[key]["stopReason"] == "scope_complete"
            summary[key]["pendingRangeCount"] = 0 if scope_complete else None
            summary[key]["omittedRangeCount"] = 0 if scope_complete else None
            summary[key]["scopeComplete"] = scope_complete
            summary[key]["continuationSupported"] = False
            if candidate_catalog.session_limit_reached:
                summary[key]["stopReason"] = "session_limit"
                summary[key]["sessionLimitReached"] = True
        return summary

    @staticmethod
    def _phase_progress(phase_callback, phase_name):
        if phase_callback is None:
            return None

        def report(completed, total):
            phase_callback(phase_name, completed, total)

        return report

    @staticmethod
    def supported_extensions():
        from infrastructure.recovery.extractor import Extractor

        return Extractor.supported_extensions()

    @staticmethod
    def _validate_orphan_content(ghosts, validator):
        """Filter known-bad headers and retain bounded evidence on each candidate."""
        validated = {}
        for synthetic_id, record in ghosts.items():
            evidence = validator.validate(record)
            record.catalog_content_validation = evidence.status
            record.catalog_content_validation_reason = evidence.reason
            if evidence.status != "signature_mismatch":
                validated[synthetic_id] = record
        return validated

    @staticmethod
    def _add_recycle_bin_aliases(builder, reader):
        """Expose supported, size-matched $R data under generated safe paths."""
        from infrastructure.recovery.extractor import Extractor

        supported = {extension.casefold() for extension in Extractor.supported_extensions()}
        helper = RecycleBinRecoveryHelper()

        def read_index(node, _max_bytes):
            return b"".join(reader.iter_chunks(node))

        recycle_bin_nodes = tuple(
            node for node in builder.nodes.values()
            if has_path_component(node, "$Recycle.Bin")
        )
        associations = helper.associate(recycle_bin_nodes, read_index)
        counts = {
            "indexCount": len(associations),
            "aliasesAdded": 0,
            "pairedCount": 0,
            "missingContentCount": 0,
            "ambiguousContentCount": 0,
            "metadataMismatchCount": 0,
            "invalidIndexCount": 0,
            "readErrorCount": 0,
            "limitedIndexCount": 0,
            "incompleteContentCount": 0,
            "unsupportedExtensionCount": 0,
            "directoryContentCount": 0,
        }
        inconclusive_statuses = {
            "missing_content", "ambiguous", "metadata_mismatch", "invalid_index",
            "read_error", "incomplete", "limited", "unpaired",
        }
        inconclusive = not associations
        for association in associations:
            status_key = {
                "missing_content": "missingContentCount",
                "ambiguous": "ambiguousContentCount",
                "metadata_mismatch": "metadataMismatchCount",
                "invalid_index": "invalidIndexCount",
                "read_error": "readErrorCount",
                "incomplete": "invalidIndexCount",
                "limited": "limitedIndexCount",
                "unpaired": "invalidIndexCount",
            }.get(association.status)
            if status_key is not None:
                counts[status_key] += 1
            if association.status in inconclusive_statuses:
                inconclusive = True
            if association.status != "paired" or association.content_node is None:
                continue

            counts["pairedCount"] += 1
            source_record = association.content_node.record
            if bool(getattr(source_record, "is_dir", False)):
                counts["directoryContentCount"] += 1
                continue
            if getattr(source_record, "data_is_complete", True) is False:
                counts["incompleteContentCount"] += 1
                inconclusive = True
                continue

            extension = os.path.splitext(association.metadata.name or "")[1].casefold()
            if extension not in supported:
                counts["unsupportedExtensionCount"] += 1
                continue
            if not association.target_name:
                counts["invalidIndexCount"] += 1
                inconclusive = True
                continue

            alias_record = copy.copy(source_record)
            alias_record.name = association.target_name
            alias_record.recovery_source = "recycle_bin"
            alias_record.original_path = association.metadata.original_path
            alias_record.deletion_timestamp_utc = (
                association.metadata.timestamp_utc.isoformat()
                if association.metadata.timestamp_utc is not None else None
            )
            alias_record.recycle_bin_original_size_bytes = association.metadata.size_bytes
            source_index = int(getattr(source_record, "index", 0) or 0)
            synthetic_id = -(abs(source_index) + 1)
            while synthetic_id in builder.nodes:
                synthetic_id -= 1
            alias_record.index = synthetic_id
            alias_node = FileNode(alias_record)
            alias_node.is_recycle_bin_alias = True
            alias_node.full_path = os.path.join(
                "Lost_Files_DeepScan", "RecycleBin", association.target_name,
            )
            builder.nodes[synthetic_id] = alias_node
            builder.root_nodes.append(alias_node)
            counts["aliasesAdded"] += 1

        status = "inconclusive" if inconclusive else "complete"
        return {
            "status": status,
            "inconclusive": inconclusive,
            "reason": "no_recycle_bin_index_found" if not associations else None,
            **counts,
        }

    @staticmethod
    def _scan_usn_journal(nodes, reader):
        """Summarize bounded USN metadata without exposing journal events."""
        try:
            evidence = UsnJournalEvidenceScanner().scan(nodes, reader.read_named_stream)
        except Exception:
            return {
                "status": "inconclusive",
                "inconclusive": True,
                "journalCount": 0,
                "streamCount": 0,
                "bytesRead": 0,
                "recordsExamined": 0,
                "parsedRecords": 0,
                "deletedEvents": 0,
                "malformedRecords": 0,
                "limitReached": False,
                "errorCount": 1,
            }, ()

        scans = [item.scan for item in evidence if item.scan is not None]
        inconclusive = any(item.status != "complete" for item in evidence)
        summary = {
            "status": "inconclusive" if inconclusive else "complete",
            "inconclusive": inconclusive,
            "journalCount": sum(item.journal_node is not None for item in evidence),
            "streamCount": len(scans),
            "bytesRead": sum(item.bytes_read for item in evidence),
            "recordsExamined": sum(item.records_examined for item in scans),
            "parsedRecords": sum(len(item.artifacts) for item in scans),
            "deletedEvents": sum(
                artifact.indicates_delete
                for scan in scans for artifact in scan.artifacts
            ),
            "malformedRecords": sum(item.malformed_records for item in scans),
            "limitReached": any(
                item.status == "partial" or item.scan is not None and item.scan.limit_reached
                for item in evidence
            ),
            "errorCount": sum(item.status in {"read_error", "invalid_stream"} for item in evidence),
        }
        delete_events = tuple(
            artifact for item in evidence for artifact in item.events
            if artifact.indicates_delete
        )
        return summary, delete_events

    @staticmethod
    def _format_metrics(carving):
        """Build the shared per-format diagnostics for every carving tier."""
        return {
            "filesFoundByExtension": {
                item.extension: item.files_found for item in carving.format_stats
            },
            "candidatesExaminedByExtension": {
                item.extension: item.candidates_examined for item in carving.format_stats
            },
            "candidateBytesReadByExtension": {
                item.extension: item.candidate_bytes_read for item in carving.format_stats
            },
            "candidateLimitReachedByExtension": {
                item.extension: item.candidate_limit_reached for item in carving.format_stats
            },
            "fileSizeLimitReachedByExtension": {
                item.extension: item.file_size_limit_reached for item in carving.format_stats
            },
            "decodedDataLimitReachedByExtension": {
                item.extension: item.decoded_data_limit_reached for item in carving.format_stats
            },
            "formatsAttempted": [item.extension for item in carving.format_stats],
            "validationScope": "contiguous_structure_and_signature",
            "streamingIsoBmff": {
                "candidatesAttempted": carving.streaming_iso_bmff_candidates,
                "validationBytesRead": carving.streaming_validation_bytes_read,
                "digestBytesRead": carving.streaming_digest_bytes_read,
                "sourceBytesRequested": carving.streaming_source_bytes_requested,
                "sourceBytesReturned": carving.streaming_source_bytes_returned,
                "sourceReadOperations": carving.streaming_source_read_operations,
                "maxReadRequestBytes": carving.streaming_max_read_request_bytes,
                "stopReasons": dict(carving.streaming_stop_reasons),
                "maxCandidateBytes": RawContentCarver.MAX_STREAMED_ISO_BMFF_BYTES,
                "candidateRetainedBytes": carving.streaming_retained_payload_bytes,
            },
        }

    @staticmethod
    def _carving_summary(
        carving, ranges, range_collection_truncated, *, confidence, allocation_status,
        catalog_items_added,
    ):
        return {
            "filesFound": len(carving.files),
            **CatalogBuilder._format_metrics(carving),
            "confidence": confidence,
            "allocationStatus": allocation_status,
            "catalogItemsAdded": catalog_items_added,
            "bytesScanned": carving.bytes_scanned,
            "scanLimitReached": carving.scan_limit_reached,
            "candidateBytesRead": carving.candidate_bytes_read,
            "candidateReadCapBytes": carving.candidate_read_cap_bytes,
            "candidateReadCapBytesPerFormat": carving.candidate_read_cap_bytes_per_format,
            "maxFileBytes": carving.max_file_bytes,
            "maxDecodedPngBytes": carving.max_decoded_png_bytes,
            "scanByteCap": carving.max_scan_bytes,
            "retainedBytesCap": carving.max_total_file_bytes,
            "fileCountCap": carving.max_files,
            "candidateLimitReached": carving.candidate_limit_reached,
            "fileCountLimitReached": carving.file_count_limit_reached,
            "retainedBytesLimitReached": carving.retained_bytes_limit_reached,
            "rangeCount": len(ranges),
            "rangeCollectionTruncated": bool(range_collection_truncated),
            "stopReason": CatalogBuilder._carving_stop_reason(
                carving, range_collection_truncated,
            ),
        }

    @staticmethod
    def _carving_stop_reason(carving, ranges_truncated, session_limit_reached=False):
        """Separate session caps, resource caps, exhausted budgets and completion."""
        if session_limit_reached:
            return "session_limit"
        per_format_candidate_limit = any(
            item.candidate_limit_reached for item in carving.format_stats
        )
        if (carving.candidate_limit_reached or carving.file_count_limit_reached
                or carving.retained_bytes_limit_reached or per_format_candidate_limit):
            return "resource_limit"
        if carving.scan_limit_reached:
            return "budget_exhausted"
        if ranges_truncated:
            return "range_collection_truncated"
        return "scope_complete"

    @staticmethod
    def search(snapshot, query, limit=500):
        normalized = query.casefold()
        if not normalized:
            return (), 0
        matches = [
            node for node in snapshot.catalog.nodes.values()
            if normalized in node.record.name.casefold()
            or normalized in node.full_path.casefold()
        ]
        matches.sort(key=lambda node: (node.full_path.casefold(), node.full_path))
        return tuple(matches[:limit]), len(matches)



class CarvedCandidateCatalog:
    """Keep carving deduplication and synthetic-node construction in one place."""

    def __init__(self, builder, disk_size, max_files=None, max_retained_bytes=None,
                 retained_candidate_data=None, retained_candidate_locations=None):
        self.builder = builder
        self.disk_size = int(disk_size)
        self.max_files = None if max_files is None else max(0, int(max_files))
        self.max_retained_bytes = (
            None if max_retained_bytes is None else max(0, int(max_retained_bytes))
        )
        self.retained_candidate_data = retained_candidate_data or {}
        self.retained_candidate_locations = retained_candidate_locations or {}
        self.content_digests = set()
        self.physical_offsets = set()
        self.added_count = 0
        self.retained_bytes = 0
        self.session_limit_reached = False
        self.reconstruction_offsets = {}
        self.content_sources = {}

    def add(self, candidates, path_parts, allocation_status=None):
        added = 0
        for candidate in candidates:
            digest = candidate.content_digest
            offset = int(candidate.offset)
            evidence = candidate.evidence or {}
            strategy = evidence.get("strategy", candidate.strategy)
            is_reconstructed = candidate.strategy in {
                "png_fragment_reconstruction", "jpeg_fragment_reconstruction",
                "jpeg_exif_thumbnail",
            }
            source_ranges = tuple(
                (int(start), int(end)) for start, end in evidence.get("sourceRanges", ())
            )
            if not source_ranges and candidate.size_bytes:
                source_ranges = ((offset, offset + candidate.size_bytes),)
            source_key = (digest, source_ranges)
            jpeg_evidence = strategy in {
                "jpeg_fragment_reconstruction", "jpeg_exif_thumbnail",
            }
            same_source = source_key in self.content_sources
            if same_source or (not jpeg_evidence and digest in self.content_digests) or (
                not is_reconstructed and offset in self.physical_offsets
            ):
                continue
            content = self.retained_candidate_data.get((offset, digest.hex()), candidate.data)
            retained_content_bytes = len(content or b"")
            if (self.max_files is not None and self.added_count >= self.max_files
                    or self.max_retained_bytes is not None
                    and self.retained_bytes + retained_content_bytes > self.max_retained_bytes):
                self.session_limit_reached = True
                continue
            self.content_digests.add(digest)
            self.physical_offsets.add(offset)
            self.content_sources[source_key] = True

            retained_location = self.retained_candidate_locations.get(
                (offset, digest.hex()),
            )
            candidate_path_parts, candidate_allocation_status = (
                retained_location if retained_location is not None
                else (path_parts, allocation_status)
            )

            synthetic_id = -(self.disk_size + offset + 1)
            while synthetic_id in self.builder.nodes:
                synthetic_id -= 1
            if is_reconstructed:
                alternative = self.reconstruction_offsets.get(offset, 0) + 1
                self.reconstruction_offsets[offset] = alternative
                prefix = "JPEG_Thumbnail" if strategy == "jpeg_exif_thumbnail" else "Carved"
                name = f"{prefix}_{offset:016X}_Hypothesis_{alternative}{candidate.extension}"
            else:
                name = f"Carved_{offset:016X}{candidate.extension}"
            record = CarvedContentRecord(
                index=synthetic_id,
                offset=offset,
                name=name,
                resident_data=(
                    None if content is None or is_reconstructed and strategy in {
                        "single_idat_payload_split", "jpeg_fragment_reconstruction",
                        "jpeg_exif_thumbnail",
                    }
                    else content
                ),
                file_size=candidate.size_bytes,
                raw_source_ranges=(
                    ((offset, offset + candidate.size_bytes),)
                    if candidate.strategy == "contiguous_carving" else ()
                ),
                raw_candidate_range_end=candidate.candidate_range_end,
                raw_content_sha256=(digest.hex() if content is None else None),
                cluster_allocation_status=candidate_allocation_status or "free",
                catalog_content_validation=(
                    "fragment_structure_hypothesis" if is_reconstructed
                    else "mpeg_layer_iii_sequence" if candidate.extension == ".mp3"
                    else "format_structure_match"
                ),
                catalog_content_validation_reason=(
                    f"{candidate.extension[1:].upper()} structure checks passed for a fragment "
                    "or embedded-component hypothesis; "
                    "the original file integrity is unknown"
                    if is_reconstructed else
                    "A bounded sequence of consistent Layer III frames was found; "
                    "playability and the historical file boundary are unknown"
                    if candidate.extension == ".mp3" else
                    "ISO-BMFF boxes and sample tables passed bounded validation; the digest "
                    "supports catalog freshness only and historical integrity is unknown"
                    if candidate.extension in {".mp4", ".mov"} and content is None else
                    "Contiguous format structure passed validation; allocation "
                    "is unknown or may describe current/reused data"
                    if allocation_status is not None else
                    "Contiguous file structure and format markers passed validation"
                ),
                fragment_reconstruction_evidence=(
                    dict(evidence) if is_reconstructed else None
                ),
                fragment_source_ranges=(
                    source_ranges if is_reconstructed and source_ranges and strategy in {
                        "single_idat_payload_split", "jpeg_fragment_reconstruction",
                        "jpeg_exif_thumbnail",
                    } else ()
                ),
                fragment_eligible_ranges=(
                    tuple((int(start), int(end)) for start, end in
                          evidence.get("eligibleRanges", ()))
                    if is_reconstructed and source_ranges and strategy in {
                        "single_idat_payload_split", "jpeg_fragment_reconstruction",
                        "jpeg_exif_thumbnail",
                    } else ()
                ),
                fragment_search_id=str(evidence.get("searchId", "")),
                historical_integrity_unknown=candidate.extension == ".mp3",
            )
            node = FileNode(record, is_orphaned=True, is_content_carved=True)
            node.is_fragment_reconstructed = is_reconstructed
            node.full_path = os.path.join(*candidate_path_parts, record.name)
            self.builder.nodes[synthetic_id] = node
            self.builder.root_nodes.append(node)
            added += 1
            self.added_count += 1
            if record.resident_data is not None:
                self.retained_bytes += retained_content_bytes
        return added


@dataclass(frozen=True)
class CandidateContentValidation:
    """Bounded signature evidence gathered while building the catalog."""

    status: str
    reason: str


class CatalogContentValidator:
    """Check only the header window; full file/container validation stays in extraction."""

    def __init__(self, disk, volume_start, volume_end, cluster_size):
        self.disk = disk
        self.volume_start = int(volume_start)
        self.volume_end = int(volume_end)
        self.cluster_size = int(cluster_size)

    def validate(self, record):
        extension = self._extension(record.name)
        if extension not in FileSignatureValidator.supported_extensions():
            return CandidateContentValidation("unsupported", "No signature rule is available")
        if not getattr(record, "data_is_complete", True):
            return CandidateContentValidation("incomplete_metadata", "MFT data attributes are incomplete")
        unsupported_reason = getattr(record, "data_unsupported_reason", None)
        if unsupported_reason:
            return CandidateContentValidation("unsupported_data_attribute", unsupported_reason)

        size = int(record.file_size)
        if size <= 0:
            return CandidateContentValidation("invalid_size", "File has no content bytes")
        window_size = min(size, FileSignatureValidator.header_window(extension))
        try:
            header = self._read_prefix(record, window_size)
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            return CandidateContentValidation("unavailable", str(exc))

        if len(header) != window_size:
            return CandidateContentValidation("unavailable", "File data runs ended before the signature window")
        if not FileSignatureValidator.matches(extension, header):
            return CandidateContentValidation("signature_mismatch", "File header does not match its extension")
        return CandidateContentValidation("signature_match", "File header matches its extension")

    def _read_prefix(self, record, size):
        resident_data = getattr(record, "resident_data", None)
        if resident_data is not None:
            return bytes(resident_data[:size])

        runs = tuple(getattr(record, "data_runs", ()))
        if not runs:
            raise ValueError("No data runs are available")
        if self.cluster_size <= 0:
            raise ValueError("Invalid NTFS cluster size")

        header = bytearray()
        remaining = size
        for lcn, cluster_count in runs:
            if remaining <= 0:
                break
            cluster_count = int(cluster_count)
            if cluster_count <= 0:
                raise ValueError("A data run has a non-positive length")
            run_size = min(cluster_count * self.cluster_size, remaining)
            if lcn is None:
                header.extend(bytes(run_size))
            else:
                run_start = self.volume_start + int(lcn) * self.cluster_size
                run_end = run_start + run_size
                if run_start < self.volume_start or run_end > self.volume_end:
                    raise ValueError("A file data run is outside the selected volume")
                chunk = self.disk.read_at(run_start, run_size)
                if len(chunk) != run_size:
                    raise OSError(f"Short header read at {run_start:#x}: {len(chunk)} of {run_size} bytes")
                header.extend(chunk)
            remaining -= run_size
        return bytes(header)

    @staticmethod
    def _extension(name):
        return os.path.splitext(str(name))[1].casefold()
