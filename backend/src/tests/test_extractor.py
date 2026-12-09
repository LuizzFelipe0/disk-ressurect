import hashlib
import io
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from infrastructure.recovery.extractor import Extractor
from modules.catalog.entities import CatalogNode
from modules.recovery.entities import ContentReference, RecoveryCandidate
from modules.storage.entities import StorageSource


class MemoryContentReader:
    def __init__(self, content_by_reference):
        self.content_by_reference = content_by_reference

    def iter_chunks(self, reference):
        yield self.content_by_reference[reference.reference_id]


class CancellingContentReader:
    def __init__(self, chunks_by_reference, cancel_after_first_chunk, cancel_on_reference):
        self.chunks_by_reference = chunks_by_reference
        self.cancel_after_first_chunk = cancel_after_first_chunk
        self.cancel_on_reference = cancel_on_reference

    def iter_chunks(self, reference):
        for index, chunk in enumerate(self.chunks_by_reference[reference.reference_id]):
            yield chunk
            if reference.reference_id == self.cancel_on_reference and index == 0:
                self.cancel_after_first_chunk.set()


def make_node(name, content, full_path=None):
    source_id = "test-source"
    path = full_path or name
    candidate_id = hashlib.sha256(f"{source_id}:{path}".encode()).hexdigest()
    reference = ContentReference(
        candidate_id, source_id, len(content), hashlib.sha256(content).hexdigest(),
    )
    candidate = RecoveryCandidate(
        candidate_id=candidate_id,
        source_id=source_id,
        volume_id="test-volume",
        name=name,
        original_path=path,
        size_bytes=len(content),
        filesystem_id="test-filesystem",
        discovery_methods=("test",),
        evidence=(),
        integrity_state="validated",
        recoverability="recoverable",
        content_reference=reference,
    )
    return CatalogNode(candidate_id, name, path, False, len(content), candidate)


def make_ooxml(member):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(member, "<document/>")
    return payload.getvalue()


def make_mov():
    def box(kind, payload):
        return (len(payload) + 8).to_bytes(4, "big") + kind + payload

    def fullbox(kind, payload):
        return box(kind, b"\x00" * 4 + payload)

    ftyp = box(b"ftyp", b"qt  \x00\x00\x00\x00qt  ")
    media = b"media"
    stsd = fullbox(b"stsd", (1).to_bytes(4, "big") + box(b"avc1", bytes(78)))
    stts = fullbox(b"stts", (1).to_bytes(4, "big") + (1).to_bytes(4, "big") + (1).to_bytes(4, "big"))
    stsc = fullbox(b"stsc", (1).to_bytes(4, "big") + (1).to_bytes(4, "big")
                   + (1).to_bytes(4, "big") + (1).to_bytes(4, "big"))
    stsz = fullbox(b"stsz", len(media).to_bytes(4, "big") + (1).to_bytes(4, "big"))
    tables = stsd + stts + stsc + stsz
    offset = len(ftyp) + 40 + len(tables) + 20 + 8
    stco = fullbox(b"stco", (1).to_bytes(4, "big") + offset.to_bytes(4, "big"))
    moov = box(b"moov", box(b"trak", box(b"mdia", box(
        b"minf", box(b"stbl", tables + stco),
    ))))
    return ftyp + moov + box(b"mdat", media)


def make_fragmented_mp4_shape():
    def box(kind, payload):
        return (len(payload) + 8).to_bytes(4, "big") + kind + payload

    def fullbox(kind, payload):
        return box(kind, b"\x00" * 4 + payload)

    ftyp = box(b"ftyp", b"isom\x00\x00\x00\x00isom")
    trak = box(b"trak", box(b"mdia", box(b"minf", box(b"stbl", b""))))
    trex = fullbox(b"trex", b"\x00\x00\x00\x01" + b"\x00" * 16)
    moov = box(b"moov", trak + box(b"mvex", trex))
    mfhd = fullbox(b"mfhd", b"\x00\x00\x00\x01")
    tfhd = fullbox(b"tfhd", b"\x00\x00\x00\x01")
    trun = fullbox(b"trun", b"\x00\x00\x00\x01")
    moof = box(b"moof", mfhd + box(b"traf", tfhd + trun))
    return ftyp + moov + moof + box(b"mdat", b"synthetic sample")


class ExtractorOfficeFormatTests(unittest.TestCase):
    def make_extractor(self, nodes, contents):
        source = StorageSource("test-source", "raw_image", "test image", 4096, 512, "unused")
        reader = MemoryContentReader({
            node.candidate.content_reference.reference_id: contents[node.name]
            for node in nodes.values() if not node.is_directory
        })
        extractor = Extractor(
            source, nodes, content_reader=reader,
        )
        extractor.set_filters(
            exts=[".pdf", ".doc", ".docx", ".docm", ".rtf", ".xls", ".xlsx", ".xlsm", ".mov"],
            min_kb=0,
        )
        return extractor

    def test_supported_file_types_follow_user_selection_without_folder_blacklists(self):
        names = [
            ("report.pdf", b"%PDF-data"),
            ("legacy.doc", bytes.fromhex("D0CF11E0A1B11AE1")),
            ("modern.docx", make_ooxml("word/document.xml")),
            ("macro.docm", make_ooxml("word/document.xml")),
            ("notes.rtf", b"{\\rtfdata"),
            ("legacy.xls", bytes.fromhex("D0CF11E0A1B11AE1")),
            ("sheet.xlsx", make_ooxml("xl/workbook.xml")),
            ("macro.xlsm", make_ooxml("xl/workbook.xml")),
            ("photo.pdf", b"%PDF-nested"),
        ]
        nodes = {
            str(index): make_node(name, content, "selected-folder/" + name if name == "photo.pdf" else name)
            for index, (name, content) in enumerate(names)
        }
        contents = {node.name: next(payload for name, payload in names if name == node.name)
                    for node in nodes.values()}
        extractor = self.make_extractor(nodes, contents)

        self.assertEqual(len(extractor.candidate_nodes()), len(names))
        extractor.set_filters(exts=[".pdf"], min_kb=0)
        self.assertEqual(
            {node.name for node in extractor.candidate_nodes()},
            {"report.pdf", "photo.pdf"},
        )

    def test_extracts_supported_signatures_and_rejects_mismatch(self):
        contents = {
            "report.pdf": b"%PDF-data",
            "legacy.doc": bytes.fromhex("D0CF11E0A1B11AE1"),
            "modern.docx": make_ooxml("word/document.xml"),
            "macro.docm": make_ooxml("word/document.xml"),
            "notes.rtf": b"{\\rtfdata",
            "legacy.xls": bytes.fromhex("D0CF11E0A1B11AE1"),
            "sheet.xlsx": make_ooxml("xl/workbook.xml"),
            "macro.xlsm": make_ooxml("xl/workbook.xml"),
            "quicktime.mov": make_mov(),
            "broken.xlsx": b"not-a-zip",
        }
        nodes = {name: make_node(name, content) for name, content in contents.items()}
        extractor = self.make_extractor(nodes, contents)

        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        with tempfile.TemporaryDirectory(dir=repo_root) as output_dir:
            recovered = extractor.extract(output_dir)
            self.assertEqual(recovered, 9)
            self.assertIn("available signature/container checks", extractor.results[0].reason)
            for name in list(contents)[:-1]:
                with open(os.path.join(output_dir, name), "rb") as recovered_file:
                    self.assertEqual(recovered_file.read(), contents[name])
            self.assertFalse(os.path.exists(os.path.join(output_dir, "broken.xlsx")))

    def test_recognized_fragmented_mp4_is_reported_unsupported_not_malformed(self):
        content = make_fragmented_mp4_shape()
        node = make_node("fragmented.mp4", content)
        source = StorageSource("test-source", "raw_image", "test image", 4096, 512)
        extractor = Extractor(
            source,
            {node.node_id: node},
            content_reader=MemoryContentReader({node.candidate.content_reference.reference_id: content}),
        )
        extractor.set_filters(exts=[".mp4"], min_kb=0)

        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        with tempfile.TemporaryDirectory(dir=repo_root) as output_directory:
            self.assertEqual(0, extractor.extract(output_directory, (node,)))
            self.assertEqual("unsupported_container", extractor.results[0].status)
            self.assertIn("moof-based", extractor.results[0].reason)
            self.assertEqual([], os.listdir(output_directory))

    def test_short_read_is_reported_and_never_published_as_recovered(self):
        content = b"%PDF-complete"
        node = make_node("report.pdf", content)
        extractor = self.make_extractor({"report": node}, {"report.pdf": content})
        extractor.content_reader.content_by_reference[node.candidate.content_reference.reference_id] = b"%PDF"
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

        with tempfile.TemporaryDirectory(dir=root) as output_dir:
            recovered = extractor.extract(output_dir)
            self.assertEqual(recovered, 0)
            self.assertEqual(extractor.results[0].status, "incomplete_read")
            self.assertFalse(os.path.exists(os.path.join(output_dir, "report.pdf")))

    def test_checked_folder_expands_to_all_user_selected_type_descendants(self):
        content = b"%PDF-report"
        folder = CatalogNode("folder", "folder", "folder", True, 0)
        child = make_node("inside.pdf", content, "folder/inside.pdf")
        nested = make_node("nested.pdf", content, "selected-folder/nested.pdf")
        folder.children.extend((child, nested))
        child.parent = nested.parent = folder
        nodes = {child.node_id: child, nested.node_id: nested}
        extractor = self.make_extractor(nodes, {"inside.pdf": content, "nested.pdf": content})

        self.assertEqual(extractor.plan_selection([folder]), [child, nested])
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        with tempfile.TemporaryDirectory(dir=root) as output_dir:
            recovered = extractor.extract(output_dir, selected_nodes=[folder])
            self.assertEqual(recovered, 2)
            self.assertTrue(os.path.exists(os.path.join(output_dir, "folder", "inside.pdf")))
            self.assertTrue(os.path.exists(os.path.join(output_dir, "selected-folder", "nested.pdf")))

    def test_progress_callback_receives_each_result(self):
        content = b"%PDF-report"
        node = make_node("report.pdf", content)
        extractor = self.make_extractor({"report": node}, {"report.pdf": content})
        events = []
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

        with tempfile.TemporaryDirectory(dir=root) as output_dir:
            extractor.extract(output_dir, progress_callback=lambda *event: events.append(event))

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0:2], (1, 1))
        self.assertEqual(events[0][2].status, "recovered")

    def test_cancellation_discards_active_temporary_file_and_keeps_completed_output(self):
        import threading

        completed = b"%PDF-first-complete"
        interrupted = b"%PDF-second-incomplete"
        first = make_node("first.pdf", completed)
        second = make_node("second.pdf", interrupted)
        cancellation = threading.Event()
        source = StorageSource("test-source", "raw_image", "test image", 4096, 512)
        reader = CancellingContentReader({
            first.candidate.content_reference.reference_id: [completed],
            second.candidate.content_reference.reference_id: [b"%PDF-", b"remaining"],
        }, cancellation, second.candidate.content_reference.reference_id)
        extractor = Extractor(source, {first.node_id: first, second.node_id: second}, content_reader=reader)
        extractor.set_filters(exts=[".pdf"], min_kb=0)
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

        with tempfile.TemporaryDirectory(dir=root) as output_dir:
            self.assertEqual(1, extractor.extract(
                output_dir, cancelled=cancellation.is_set,
            ))
            with open(os.path.join(output_dir, "first.pdf"), "rb") as recovered:
                self.assertEqual(completed, recovered.read())
            self.assertFalse(os.path.exists(os.path.join(output_dir, "second.pdf")))
            self.assertFalse(any(name.endswith(".tmp") for name in os.listdir(output_dir)))

        self.assertEqual(["recovered", "cancelled"], [item.status for item in extractor.results])
        self.assertEqual("Extraction cancelled; incomplete output was discarded", extractor.results[-1].reason)
        self.assertTrue(extractor.cancelled)

    def test_cancellation_after_container_validation_still_prevents_publication(self):
        import threading

        content = b"%PDF-complete"
        node = make_node("cancelled.pdf", content)
        cancellation = threading.Event()

        class Validator:
            @staticmethod
            def supported_extensions():
                return {".pdf"}

            @staticmethod
            def header_window(_extension):
                return 4

            @staticmethod
            def matches(_extension, _header):
                return True

            @staticmethod
            def validate_container_result(_path, _extension, _header):
                cancellation.set()
                return SimpleNamespace(status="valid", reason="valid")

        source = StorageSource("test-source", "raw_image", "test image", 4096, 512)
        extractor = Extractor(
            source, {node.node_id: node},
            content_reader=MemoryContentReader({node.candidate.content_reference.reference_id: content}),
            signature_validator=Validator,
        )
        extractor.set_filters(exts=[".pdf"], min_kb=0)
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

        with tempfile.TemporaryDirectory(dir=root) as output_dir:
            self.assertEqual(0, extractor.extract(
                output_dir, cancelled=cancellation.is_set,
            ))
            self.assertEqual("cancelled", extractor.results[0].status)
            self.assertEqual([], os.listdir(output_dir))


if __name__ == "__main__":
    unittest.main()
