"""Statically composed, read-only readers for contiguous format candidates."""

from types import MappingProxyType

from infrastructure.formats.additional import validate_additional_candidate

from .iso_bmff import read_iso_bmff
from .jpeg import read_jpeg
from .mp3 import read_mp3
from .office_zip import read_office_zip
from .pdf import read_pdf
from .png import read_png
from .structured import read_structured_additional


READERS = MappingProxyType({
    "iso_bmff": read_iso_bmff,
    "jpeg": read_jpeg,
    "mp3": read_mp3,
    "office_zip": read_office_zip,
    "pdf": read_pdf,
    "png": read_png,
    "structured_additional": read_structured_additional,
})
_ADDITIONAL_CLASSIFIER_IDS = frozenset({
    "iso_bmff", "office_zip", "structured_additional",
})


def reader_for(reader_id):
    """Resolve a known reader explicitly; unsupported IDs remain unavailable."""
    return READERS.get(reader_id)


def candidate_extension(reader_id, family, data):
    """Resolve a candidate's extension without format branches in the scanner."""
    if reader_id in _ADDITIONAL_CLASSIFIER_IDS:
        result = validate_additional_candidate(data)
        return (
            result.extension if result is not None and result.support_status == "supported"
            else None
        )
    return family
