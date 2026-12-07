"""Static format metadata shared by signature validation and raw carving.

This is an explicit inventory, not a plugin registry. Candidate readers are
composed by the carving adapter from the stable ``reader_id`` values below.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType


ZIP_SIGNATURE = b"PK\x03\x04"
OLE_SIGNATURE = bytes.fromhex("D0CF11E0A1B11AE1")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
PDF_SIGNATURE = b"%PDF-"
RTF_SIGNATURE = b"{\\rtf"
COMPOUND_FILE_SIGNATURE = OLE_SIGNATURE
ISO_BMFF_FILE_TYPE = b"ftyp"


@dataclass(frozen=True, slots=True)
class FormatDefinition:
    """Recognition, validation and reader metadata for one scan family."""

    family: str
    extensions: tuple[str, ...]
    scan_signature: bytes
    scan_offset: int
    reader_id: str
    extension_signatures: tuple[tuple[str, tuple[tuple[int, bytes], ...]], ...]
    header_window: int = 8
    search_header_signature: bool = False
    container_members: tuple[tuple[str, str], ...] = ()
    additional_scan_hint: str | None = None
    reconstruction_strategies: tuple[str, ...] = ()
    reconstruction_opt_in: bool = False
    scan_signatures: tuple[bytes, ...] = ()
    max_candidates: int | None = None


FORMAT_DEFINITIONS = (
    FormatDefinition(
        family=".jpg", extensions=(".jpg", ".jpeg"), scan_signature=JPEG_SIGNATURE,
        scan_offset=0, reader_id="jpeg",
        extension_signatures=((".jpg", ((0, JPEG_SIGNATURE),)),
                              (".jpeg", ((0, JPEG_SIGNATURE),))),
        reconstruction_strategies=("two_extent", "three_extent"),
        reconstruction_opt_in=False,
    ),
    FormatDefinition(
        family=".png", extensions=(".png",), scan_signature=PNG_SIGNATURE,
        scan_offset=0, reader_id="png",
        extension_signatures=((".png", ((0, PNG_SIGNATURE),)),),
        reconstruction_strategies=("complete_idat_chunks", "single_idat_payload_cut"),
        reconstruction_opt_in=True,
    ),
    FormatDefinition(
        family=".pdf", extensions=(".pdf",), scan_signature=PDF_SIGNATURE,
        scan_offset=0, reader_id="pdf",
        extension_signatures=((".pdf", ((0, PDF_SIGNATURE),)),),
        header_window=1024, search_header_signature=True,
    ),
    FormatDefinition(
        family=".office_zip", extensions=(".docx", ".docm", ".xlsx", ".xlsm"),
        scan_signature=ZIP_SIGNATURE, scan_offset=0, reader_id="office_zip",
        extension_signatures=(
            (".docx", ((0, ZIP_SIGNATURE), (0, OLE_SIGNATURE))),
            (".docm", ((0, ZIP_SIGNATURE), (0, OLE_SIGNATURE))),
            (".xlsx", ((0, ZIP_SIGNATURE), (0, OLE_SIGNATURE))),
            (".xlsm", ((0, ZIP_SIGNATURE), (0, OLE_SIGNATURE))),
        ),
        container_members=(
            (".docx", "word/document.xml"), (".docm", "word/document.xml"),
            (".xlsx", "xl/workbook.xml"), (".xlsm", "xl/workbook.xml"),
        ),
        additional_scan_hint="ooxml",
    ),
    FormatDefinition(
        family=".mp4", extensions=(".mp4", ".mov"), scan_signature=ISO_BMFF_FILE_TYPE,
        scan_offset=4, reader_id="iso_bmff",
        extension_signatures=((".mp4", ((4, ISO_BMFF_FILE_TYPE),)),
                              (".mov", ((4, ISO_BMFF_FILE_TYPE),))),
        additional_scan_hint="iso_bmff",
    ),
    FormatDefinition(
        family=".mp3", extensions=(".mp3",), scan_signature=b"\xff\xe2",
        scan_offset=0, reader_id="mp3",
        extension_signatures=(
            (".mp3", ((0, b"ID3"), (0, b"\xff\xe2"), (0, b"\xff\xe3"),
                      (0, b"\xff\xf2"), (0, b"\xff\xf3"), (0, b"\xff\xfa"),
                      (0, b"\xff\xfb"))),
        ),
        header_window=10,
        scan_signatures=(
            b"ID3", b"\xff\xe2", b"\xff\xe3", b"\xff\xf2",
            b"\xff\xf3", b"\xff\xfa", b"\xff\xfb",
        ),
        max_candidates=64,
    ),
    FormatDefinition(
        family=".rtf", extensions=(".rtf",), scan_signature=RTF_SIGNATURE,
        scan_offset=0, reader_id="structured_additional",
        extension_signatures=((".rtf", ((0, RTF_SIGNATURE),)),),
        additional_scan_hint="rtf",
    ),
    FormatDefinition(
        family=".ole_cfb", extensions=(".doc", ".xls"),
        scan_signature=COMPOUND_FILE_SIGNATURE, scan_offset=0,
        reader_id="structured_additional",
        extension_signatures=((".doc", ((0, OLE_SIGNATURE),)),
                              (".xls", ((0, OLE_SIGNATURE),))),
        additional_scan_hint="ole_compound",
    ),
)


FORMATS_BY_FAMILY = MappingProxyType({item.family: item for item in FORMAT_DEFINITIONS})
FORMATS_BY_EXTENSION = MappingProxyType({
    extension: item
    for item in FORMAT_DEFINITIONS
    for extension in item.extensions
})
SIGNATURES_BY_EXTENSION = MappingProxyType({
    extension: signatures
    for item in FORMAT_DEFINITIONS
    for extension, signatures in item.extension_signatures
})
EXTENSIONS_BY_FAMILY = MappingProxyType(
    {item.family: item.extensions for item in FORMAT_DEFINITIONS}
)
FORMAT_SIGNATURES = tuple(
    (item.family, signature)
    for item in FORMAT_DEFINITIONS
    for signature in (item.scan_signatures or (item.scan_signature,))
)
SIGNATURE_OFFSETS = MappingProxyType({
    item.family: item.scan_offset for item in FORMAT_DEFINITIONS if item.scan_offset
})
ADDITIONAL_SIGNATURES = tuple(
    (item.additional_scan_hint, item.scan_signature, item.scan_offset)
    for item in FORMAT_DEFINITIONS
    if item.additional_scan_hint is not None
)


def format_for_extension(extension: str) -> FormatDefinition | None:
    """Return the shared definition for a supported extension alias."""
    return FORMATS_BY_EXTENSION.get(str(extension).lower())


def format_for_family(family: str) -> FormatDefinition | None:
    """Return the shared definition used by the carver scan family."""
    return FORMATS_BY_FAMILY.get(str(family))
