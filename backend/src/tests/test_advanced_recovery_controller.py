"""Application command contracts for opt-in Phase 7E recovery operations."""

import os
import sys
import tempfile
import unittest
import zlib
import struct
import binascii
import threading
import hashlib
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from application.session import RecoverySession
from infrastructure.disk.output_safety import OutputSafetyGuard
from modules.catalog.entities import RecoveryCatalog, RecoveryCatalogSnapshot
from modules.disk.entities import NTFSVolume
from modules.storage.entities import StorageSource
from presentation.controller import RecoveryCommandHandler


def _png_chunk(kind, data):
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", binascii.crc32(body) & 0xFFFFFFFF)


def _valid_png():
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(b"\x00\x10\x20\x30"))
            + _png_chunk(b"IEND", b""))


class _MemorySource:
    def __init__(self, data, source_id):
        self.data = bytes(data)
        self.size = len(self.data)
        self.size_bytes = self.size
        self.source_id = source_id
        self.bytes_per_sector = 512

    def read_at(self, offset, size):
        if offset < 0 or size < 0 or offset + size > self.size:
            raise OSError("synthetic read out of bounds")
        return self.data[offset:offset + size]

    def close(self):
        pass


class _Storage:
    def __init__(self, source, image):
        self.source = source
        self.image = image

    def is_source_current(self, source_id):
        return source_id == self.source.source_id

    def open_reader(self, source):
        if not self.is_source_current(source.source_id):
            raise OSError("synthetic source changed")
        return _MemorySource(self.image, source.source_id)


def _bare_handler(snapshot, volume, storage):
    handler = object.__new__(RecoveryCommandHandler)
    handler.session = RecoverySession()
    volume_id = handler.session.register_volume(volume, snapshot.source_id)
    handler.session.set_catalog(snapshot, volume_id)
    handler.storage_service = storage
    handler.content_reference_store = None
    handler.recovery_service = SimpleNamespace(output_guard=OutputSafetyGuard(lambda _path: {22}))
    handler._cancel_lock = threading.RLock()
    handler._active_cancellations = {}
    return handler


class AdvancedRecoveryControllerTests(unittest.TestCase):
    def test_expanded_discovery_requires_explicit_unknown_allocation_consent(self):
        source = StorageSource("synthetic-7e", "raw_image", "Synthetic", 2 * 1024 * 1024, 512, "image")
        volume = NTFSVolume(1, 1, 4096, 1024 * 1024, 512, 4096, 1024,
                            8192, 2048, (), source_id=source.source_id)
        snapshot = RecoveryCatalogSnapshot(
            RecoveryCatalog(()), source, source.source_id,
            "synthetic-volume", filesystem_id="ntfs",
        )
        image = bytearray(source.size_bytes)
        png = _valid_png()
        image[volume.partition_offset + 4096:volume.partition_offset + 4096 + len(png)] = png
        handler = _bare_handler(snapshot, volume, _Storage(source, image))

        with self.assertRaisesRegex(ValueError, "explicit authorization"):
            handler.dispatch("expanded_discovery", {
                "volumeId": f"{source.source_id}:{volume.partition_offset}",
                "authorizeUnknownAllocation": False,
            }, lambda _event: None)

    def test_expanded_discovery_returns_bounded_unattributed_candidates(self):
        source = StorageSource("synthetic-7e", "raw_image", "Synthetic", 2 * 1024 * 1024, 512, "image")
        volume = NTFSVolume(1, 1, 4096, 1024 * 1024, 512, 4096, 1024,
                            8192, 2048, (), source_id=source.source_id)
        snapshot = RecoveryCatalogSnapshot(
            RecoveryCatalog(()), source, source.source_id,
            "synthetic-volume", filesystem_id="ntfs",
        )
        image = bytearray(source.size_bytes)
        png = _valid_png()
        image[volume.partition_offset + 4096:volume.partition_offset + 4096 + len(png)] = png
        source_digest_before = hashlib.sha256(image).hexdigest()
        handler = _bare_handler(snapshot, volume, _Storage(source, image))
        volume_id = f"{source.source_id}:{volume.partition_offset}"

        result = handler.dispatch("expanded_discovery", {
            "volumeId": volume_id, "authorizeUnknownAllocation": True,
        }, lambda _event: None)

        self.assertEqual("complete", result["status"])
        self.assertLessEqual(result["scanBytes"], 8 * 1024 * 1024)
        self.assertEqual("unavailable_or_invalid", result["allocationEvidence"])
        self.assertTrue(any(item["extension"] == ".png" for item in result["candidates"]))
        self.assertTrue(all(item["historicalAttribution"] == "unverified"
                            for item in result["candidates"]))
        self.assertEqual(source_digest_before, hashlib.sha256(image).hexdigest())
        with self.assertRaisesRegex(ValueError, "already used for this catalog"):
            handler.dispatch("expanded_discovery", {
                "volumeId": volume_id, "authorizeUnknownAllocation": True,
            }, lambda _event: None)

    def test_expanded_discovery_stops_when_authoritative_source_identity_changes(self):
        source = StorageSource("synthetic-7e", "raw_image", "Synthetic", 2 * 1024 * 1024, 512, "image")
        volume = NTFSVolume(1, 1, 4096, 1024 * 1024, 512, 4096, 1024,
                            8192, 2048, (), source_id=source.source_id)
        snapshot = RecoveryCatalogSnapshot(
            RecoveryCatalog(()), source, source.source_id,
            "synthetic-volume", filesystem_id="ntfs",
        )
        storage = _Storage(source, bytes(source.size_bytes))
        storage.is_source_current = lambda _source_id: False
        handler = _bare_handler(snapshot, volume, storage)

        with self.assertRaisesRegex(ValueError, "identity changed"):
            handler.dispatch("expanded_discovery", {
                "volumeId": f"{source.source_id}:{volume.partition_offset}",
                "authorizeUnknownAllocation": True,
            }, lambda _event: None)

    def test_expanded_discovery_rejects_partition_outside_catalog_scope(self):
        source = StorageSource("synthetic-7e", "raw_image", "Synthetic", 2 * 1024 * 1024, 512, "image")
        catalog_volume = NTFSVolume(1, 1, 4096, 1024 * 1024, 512, 4096, 1024,
                                    8192, 2048, (), source_id=source.source_id)
        other_volume = NTFSVolume(2, 2, 8192, 1024 * 1024, 512, 4096, 1024,
                                  8192, 2048, (), source_id=source.source_id)
        snapshot = RecoveryCatalogSnapshot(
            RecoveryCatalog(()), source, source.source_id,
            "synthetic-volume", filesystem_id="ntfs",
        )
        storage = _Storage(source, bytes(source.size_bytes))
        handler = _bare_handler(snapshot, catalog_volume, storage)
        other_volume_id = handler.session.register_volume(other_volume, source.source_id)

        with self.assertRaisesRegex(ValueError, "catalog for this verified source and partition"):
            handler.dispatch("expanded_discovery", {
                "volumeId": other_volume_id, "authorizeUnknownAllocation": True,
            }, lambda _event: None)

    def test_advanced_contract_rejects_unknown_ipc_fields(self):
        handler = RecoveryCommandHandler(None, None, None, None, None, None)
        with self.assertRaisesRegex(ValueError, "unsupported fields"):
            handler.dispatch("expanded_discovery", {
                "volumeId": "synthetic-volume", "authorizeUnknownAllocation": True,
                "oracleHash": "must-not-be-accepted",
            }, lambda _event: None)

    def test_partial_export_command_publishes_distinct_bundle_with_uncertain_integrity(self):
        import test_ntfs_partial_extent_exporter as partial_fixture

        fixture = partial_fixture.NTFSPartialExtentExporterTests()._fixture(
            failures=(partial_fixture.RUN_LCNS[1],),
        )
        node = fixture["node"]
        snapshot = RecoveryCatalogSnapshot(
            RecoveryCatalog([node]), fixture["source"], fixture["source"].source_id,
            fixture["candidate"].volume_id, filesystem_id="ntfs",
        )
        storage = _Storage(fixture["source"], bytes(partial_fixture.SOURCE_BYTES))
        storage.open_reader = fixture["reader_factory"]
        handler = _bare_handler(snapshot, fixture["volume"], storage)
        handler.content_reference_store = fixture["store"]
        handler.recovery_service.output_guard = fixture["exporter"].output_safety_guard

        with tempfile.TemporaryDirectory() as destination:
            result = handler.dispatch("partial_export", {
                "nodeId": node.node_id, "outputDirectory": destination,
            }, lambda _event: None)
            self.assertEqual("partial_exported", result["status"])
            self.assertFalse(result["completeOriginal"])
            self.assertEqual("unknown", result["originalIntegrity"])
            self.assertEqual(1, len(result["missingIntervals"]))
            self.assertTrue(os.path.isfile(result["outputPath"]))
            self.assertTrue(result["outputPath"].endswith(".partial.zip"))


if __name__ == "__main__":
    unittest.main()
