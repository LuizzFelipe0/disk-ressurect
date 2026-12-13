import os
import sys
import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from application.workflows.catalog_continuation import charge_page, continuation_stop, initial_budget
from application.workflows.catalog_page import PageEvidence, page_cursor
from application.workflows.catalog_scan import CatalogScanWorkflow
from infrastructure.filesystems.ntfs.catalog_jpeg import JpegCatalogLimits, reconstruct_jpeg_candidates
from infrastructure.filesystems.ntfs.catalog_png import finish_png_window, reconstruct_png_window
from modules.catalog.entities import PngRecoveryProgress


class CatalogCoordinationTests(unittest.TestCase):
    def test_audit_distinguishes_initial_disk_validation_from_explicit_image_restart(self):
        validation = Mock()
        validation.validate_disk.return_value = validation.validate_source.return_value = {}
        workflow = CatalogScanWorkflow(None, None, validation, None)
        volume = SimpleNamespace(partition_offset=0, disk_number=3)
        workflow._audit_page(volume, None, None, None, None, None, start_index=None, force_fresh=True)
        options = validation.validate_disk.call_args.kwargs
        self.assertTrue(options["force_fresh"])
        self.assertNotIn("content_carving_range_start_index", options)
        volume.source_id = "image"
        workflow._audit_page(volume, object(), None, None, None, None, start_index=0, force_fresh=True)
        options = validation.validate_source.call_args.kwargs
        self.assertNotIn("force_fresh", options)
        self.assertEqual(0, options["content_carving_range_start_index"])

    def test_finished_png_window_clears_only_window_state_and_publishes_next_checkpoint(self):
        @dataclass(frozen=True)
        class Checkpoint:
            png_signature_offsets: tuple = (4,)
            png_signature_set_truncated: bool = True
            range_index: int = 2

        carving = SimpleNamespace(checkpoint=Checkpoint(), png_signature_offsets=(4,),
                                  png_signature_set_truncated=True)
        progress = PngRecoveryProgress("a" * 64, "b" * 64, window_signature_count=1,
                                       reconstruction_next_index=1, reconstruction_bytes_read=17)
        published, summary = [], {"pngFragmentReconstruction": {}}
        updated = finish_png_window(carving, progress, summary, raw_scan_complete=False,
                                    session_scoped=True, checkpoint_callback=published.append)
        self.assertEqual([Checkpoint((), False, 2)], published)
        self.assertEqual((1, 0, 17), (updated.completed_windows, updated.reconstruction_next_index,
                                      updated.reconstruction_bytes_read))
        self.assertEqual("advanced_recovery_pending", summary["stopReason"])
        self.assertTrue(summary["resumeAvailable"])

    def test_cursor_and_evidence_select_only_requested_partition(self):
        original = {"pendingRangeCount": 3}
        report = {
            "ntfs_checks": [
                {"partitionOffset": 0, "bitmapAllocation": {"bitmapSha256": "other"}},
                {"partitionOffset": 8, "bitmapAllocation": {"bitmapSha256": "selected"},
                 "contentCarvingRangeProgress": original},
            ],
            "content_carving_ranges_by_partition": {0: [(0, 8)], 8: []},
        }
        self.assertEqual(("selected", {"pendingRangeCount": 3, "bitmapSha256": "selected"}),
                         page_cursor(report, 8))
        self.assertEqual({"pendingRangeCount": 3}, original)
        self.assertEqual([], PageEvidence.from_report(report, 8).ranges)
        self.assertIsNone(PageEvidence.from_report(report, 16).ranges)

    def test_changed_bitmap_restarts_cursor_but_does_not_override_resource_stop(self):
        previous = {"bitmapSha256": "old"}
        current = {"bitmapSha256": "new", "nextRangeIndex": 1, "pendingRangeCount": 1}
        summary = {}
        snapshot = SimpleNamespace(content_carving_summary=summary)
        self.assertIsNone(continuation_stop(snapshot, previous, current, 5))
        self.assertEqual("non_progress", continuation_stop(snapshot, current, current, 5))
        summary["candidateLimitReached"] = True
        self.assertEqual("resource_limit", continuation_stop(snapshot, previous, current, 5))

    def test_unknown_allocation_cursor_advances_without_claiming_bitmap_identity(self):
        page = {
            "rangeWindowStartIndex": 3, "rangeWindowEndIndex": 4,
            "nextRangeIndex": 4, "pendingRangeCount": 12,
            "collectionScopeComplete": True, "truncated": False,
            "byteLimitReached": False,
        }
        summary = {
            "bytesScanned": 8 * 1024 * 1024,
            "rangeBytesRetained": 8 * 1024 * 1024,
            "stopReason": "advanced_recovery_pending",
        }
        progress = CatalogScanWorkflow._next_raw_range_progress(
            "unknown-scope", {"nextRangeIndex": 3}, page, summary, None,
            allocation_identity="unknown_allocation",
        )
        self.assertEqual("unknown_allocation", progress["allocationIdentity"])
        self.assertNotIn("bitmapSha256", progress)
        self.assertEqual(4, progress["nextRangeIndex"])
        snapshot = SimpleNamespace(content_carving_summary={
            "stopReason": "advanced_recovery_pending",
            "rangePage": page,
        })
        self.assertIsNone(continuation_stop(snapshot, {"nextRangeIndex": 3}, progress, 3))

    def test_unknown_allocation_resumed_page_uses_cumulative_scan_coverage(self):
        page = {
            "rangeWindowStartIndex": 3, "rangeWindowEndIndex": 4,
            "nextRangeIndex": 4, "pendingRangeCount": 2,
            "collectionScopeComplete": True, "truncated": False,
            "byteLimitReached": False,
        }
        summary = {
            "bytesScanned": 256,
            "cumulativeBytesScanned": 256,
            "rangeBytesRetained": 1024,
            "rangePage": {"cumulativeBytesScanned": 1024},
            "stopReason": "advanced_recovery_pending",
        }
        progress = CatalogScanWorkflow._next_raw_range_progress(
            "unknown-scope", {"nextRangeIndex": 3}, page, summary, None,
            allocation_identity="unknown_allocation",
        )
        self.assertEqual(4, progress["nextRangeIndex"])
        self.assertEqual(2, progress["pendingRangeCount"])
        self.assertEqual(256, progress["totalScanBytes"])

    def test_unknown_allocation_partial_window_remains_pending_for_resume(self):
        page = {
            "rangeWindowStartIndex": 3, "rangeWindowEndIndex": 4,
            "nextRangeIndex": 4, "pendingRangeCount": 2,
            "collectionScopeComplete": True, "truncated": False,
            "byteLimitReached": False,
        }
        summary = {
            "bytesScanned": 512,
            "rangeBytesRetained": 1024,
            "rangePage": {"cumulativeBytesScanned": 512},
            "scanLimitReached": True,
            "stopReason": "resource_limit",
        }
        progress = CatalogScanWorkflow._next_raw_range_progress(
            "unknown-scope", {"nextRangeIndex": 3}, page, summary, None,
            allocation_identity="unknown_allocation",
        )
        self.assertEqual(3, progress["nextRangeIndex"])
        self.assertEqual(3, progress["pendingRangeCount"])

    def test_page_charges_preserve_baseline_and_shared_jpeg_usage(self):
        usage = initial_budget({
            "totalScanBytes": 12,
            "jpegBudget": {
                "jpegWorkUnits": 7,
                "jpegSourceBytes": 1024,
                "jpegSignatureOffsets": [16, 32],
                "jpegEligibleRanges": [[0, 64]],
            },
        })
        usage["jpegWorkUnits"] = 7
        charge_page(usage, {"bytesScanned": 4, "candidateBytesRead": 3})
        charge_page(usage, {"bytesScanned": -1, "candidateRestoreBytesRead": 2})
        self.assertEqual((12, 4, 3, 2, 7), (
            usage["scanBaseline"], usage["scanThisOperation"], usage["candidateThisOperation"],
            usage["restoreThisOperation"], usage["jpegWorkUnits"],
        ))
        self.assertEqual(1024, usage["jpegSourceBytes"])
        self.assertEqual({16, 32}, usage["jpegSignatureOffsets"])
        self.assertEqual({(0, 64)}, usage["jpegEligibleRanges"])

    def test_png_search_budget_does_not_stop_remaining_physical_pages(self):
        snapshot = SimpleNamespace(content_carving_summary={
            "stopReason": "advanced_recovery_pending",
            "rangePage": {"pendingRangeCount": 2, "collectionScopeComplete": True},
            "pngFragmentReconstruction": {"stopReason": "combination_limit"},
        })
        previous = {"nextRangeIndex": 1}
        current = {"nextRangeIndex": 2, "pendingRangeCount": 2}
        self.assertIsNone(continuation_stop(snapshot, previous, current, 1))

    def test_jpeg_identity_change_stops_continuation_but_format_budget_does_not(self):
        previous = {"nextRangeIndex": 1}
        current = {"nextRangeIndex": 2, "pendingRangeCount": 1}
        snapshot = SimpleNamespace(content_carving_summary={
            "rangePage": {"pendingRangeCount": 1, "collectionScopeComplete": True},
            "jpegFragmentReconstruction": {"stopReason": "combination_limit"},
        })
        self.assertIsNone(continuation_stop(snapshot, previous, current, 1))
        snapshot.content_carving_summary["jpegFragmentReconstruction"][
            "stopReason"
        ] = "source_identity_changed"
        self.assertEqual("source_changed", continuation_stop(
            snapshot, previous, current, 1,
        ))

    def test_jpeg_budget_checkpoint_restores_counters_and_cross_page_inputs(self):
        usage = initial_budget({
            "jpegBudget": {
                "jpegSignaturesSeen": 2,
                "jpegWorkUnits": 19,
                "jpegSourceBytes": 4096,
                "jpegStopReason": "pending",
                "jpegSignatureHistoryComplete": True,
                "jpegSignatureOffsets": [10, 20],
                "jpegEligibleRanges": [[0, 4096], [8192, 12288]],
            },
        })
        checkpoint = CatalogScanWorkflow._persist_jpeg_budget(usage)
        resumed = initial_budget({"jpegBudget": checkpoint})
        self.assertEqual(19, resumed["jpegWorkUnits"])
        self.assertEqual(4096, resumed["jpegSourceBytes"])
        self.assertEqual({10, 20}, resumed["jpegSignatureOffsets"])
        self.assertEqual({(0, 4096), (8192, 12288)}, resumed["jpegEligibleRanges"])

    def test_incomplete_range_progress_retains_small_clean_validation_snapshot(self):
        page = {
            "rangeWindowStartIndex": 0,
            "rangeWindowEndIndex": 1,
            "nextRangeIndex": 1,
            "pendingRangeCount": 1,
            "collectionScopeComplete": True,
        }
        summary = {
            "bytesScanned": 512,
            "rangeBytesRetained": 512,
            "rangePage": page,
            "stopReason": "scope_complete",
        }
        snapshot = {
            "version": 1, "diskSize": 4096, "issues": [],
            "intervals": [[0, 4096]],
        }
        progress = CatalogScanWorkflow._next_raw_range_progress(
            "unknown-scope", None, page, summary, None,
            allocation_identity="unknown_allocation",
            validation_scan_snapshot=snapshot,
        )
        self.assertEqual(snapshot, progress["validationScanSnapshot"])

    def test_stale_jpeg_discards_cached_page_before_png_accounting_is_published(self):
        builder, session = Mock(), Mock()
        builder.raw_png_recovery_results_are_current.return_value = True, 8
        builder.raw_jpeg_recovery_results_are_current.return_value = False, 4
        workflow = CatalogScanWorkflow(None, None, None, builder, session)
        result = workflow._current_cached_snapshot(
            SimpleNamespace(png_recovery_progress=object()), source=object(),
            volume=SimpleNamespace(partition_offset=8, partition_size=16), ranges=[(8, 24)],
            carving_options=SimpleNamespace(enable_png_fragment_reconstruction=True,
                                            enable_jpeg_fragment_reconstruction=True),
            checkpoint_owner="owner", checkpoint_identity="identity",
        )
        self.assertIsNone(result)
        session.update_raw_catalog_snapshot.assert_not_called()

    def test_pending_jpeg_pages_deduplicate_inputs_without_search_or_double_charge(self):
        disk, catalog, usage = Mock(), Mock(), {}
        carving = SimpleNamespace(
            jpeg_signature_offsets=(4,), jpeg_signature_set_truncated=False,
            scan_limit_reached=False, candidate_limit_reached=False,
            file_count_limit_reached=False, retained_bytes_limit_reached=False,
        )
        charges = []
        for _ in range(2):
            summary = reconstruct_jpeg_candidates(
                disk, catalog, carving, [(0, 16)], ranges_truncated=False,
                catalog_limits=JpegCatalogLimits(4, 10, 1024, 10, 512, 1.0, 4096),
                source_resolver=None, volume_start=0, volume_end=16, cluster_size=4,
                source=None, volume=None, source_id="fixture", operation_budget=usage,
                cancelled=None, range_page_progress={"pendingRangeCount": 1},
            )
            self.assertEqual("range_page_pending", summary["stopReason"])
            self.assertEqual(1, summary["eligibleSignatures"])
            charges.append(summary["retainedBytesEstimate"])
        self.assertGreater(charges[0], 0)
        self.assertEqual(charges[0], charges[1])
        disk.read_at.assert_not_called()
        catalog.add.assert_not_called()

    def test_contiguous_png_advances_window_without_spending_more_search_bytes(self):
        progress = PngRecoveryProgress("a" * 64, "b" * 64, window_signature_count=1,
                                       discovered_signatures=1, reconstruction_bytes_read=17)
        carving = SimpleNamespace(
            png_signature_offsets=(4,), files=[SimpleNamespace(offset=4, extension=".png")],
            scan_limit_reached=False, png_signature_set_truncated=False, checkpoint=None,
        )
        updated, summary = reconstruct_png_window(
            Mock(), Mock(), carving, [(0, 16)], ranges_truncated=False, volume_start=0,
            volume_end=16, cluster_size=4, progress=progress, retained_png_fragment_candidates=(),
        )
        self.assertEqual(0, progress.reconstruction_next_index)
        self.assertEqual(1, updated.reconstruction_next_index)
        self.assertEqual(17, summary["bytesRead"])
        self.assertEqual("search_exhausted", summary["stopReason"])
