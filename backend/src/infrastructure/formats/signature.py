import os
import mmap
import zlib
import zipfile
from dataclasses import dataclass

from modules.catalog.entities import SUPPORTED_CATALOG_EXTENSIONS
from infrastructure.formats.registry import (
    OLE_SIGNATURE as REGISTRY_OLE_SIGNATURE,
    SIGNATURES_BY_EXTENSION,
    ZIP_SIGNATURE as REGISTRY_ZIP_SIGNATURE,
    format_for_extension,
)
from infrastructure.formats.mp3.validator import parse_frame_header, parse_id3v2_header
from infrastructure.formats.additional import validate_iso_bmff_candidate


@dataclass(frozen=True)
class ContainerValidationResult:
    status: str
    reason: str = ""


class FileSignatureValidator:
    ZIP_SIGNATURE = REGISTRY_ZIP_SIGNATURE
    OLE_SIGNATURE = REGISTRY_OLE_SIGNATURE
    SIGNATURES = SIGNATURES_BY_EXTENSION

    @classmethod
    def supported_extensions(cls):
        return SUPPORTED_CATALOG_EXTENSIONS

    @classmethod
    def header_window(cls, extension):
        definition = format_for_extension(extension)
        return definition.header_window if definition is not None else 8

    @classmethod
    def matches(cls, extension, header):
        if extension == ".mp3":
            if header.startswith(b"ID3"):
                return parse_id3v2_header(header).status == "valid"
            return parse_frame_header(header).status == "valid"
        signatures = cls.SIGNATURES.get(extension)
        if not signatures:
            return True
        definition = format_for_extension(extension)
        if definition is not None and definition.search_header_signature:
            return any(signature in header[:definition.header_window] for _, signature in signatures)
        return any(header[offset:offset + len(signature)] == signature for offset, signature in signatures)

    @classmethod
    def validate_container(cls, path, extension, header):
        result = cls.validate_container_result(path, extension, header)
        return result.reason if result.status != "valid" else ""

    @classmethod
    def validate_container_result(cls, path, extension, header):
        if extension == ".mp3":
            from infrastructure.formats.mp3.validator import validate_mp3_bytes

            try:
                total_size = os.path.getsize(path)
                with open(path, "rb") as content:
                    prefix = content.read(2 * 1024 * 1024)
            except OSError:
                return ContainerValidationResult(
                    "invalid", "MP3 candidate could not be read for bounded frame validation",
                )
            validation = validate_mp3_bytes(
                prefix, allow_truncated_after_min_frames=total_size > len(prefix),
            )
            if validation.status != "valid":
                return ContainerValidationResult(
                    "invalid",
                    validation.reason or "MP3 candidate has no valid Layer III frame sequence",
                )
            return ContainerValidationResult("valid")
        if extension in {".mp4", ".mov"}:
            try:
                if os.path.getsize(path) == 0:
                    return ContainerValidationResult("invalid", "ISO-BMFF candidate is empty")
                with open(path, "rb") as content:
                    with mmap.mmap(content.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                        result = validate_iso_bmff_candidate(mapped)
            except (OSError, ValueError, OverflowError, MemoryError):
                return ContainerValidationResult(
                    "invalid", "ISO-BMFF candidate could not be read for bounded structural validation",
                )
            if result is not None and result.extension == extension:
                if result.support_status == "unsupported":
                    return ContainerValidationResult("unsupported", result.validation_scope)
                return ContainerValidationResult("valid")
            return ContainerValidationResult(
                "invalid", "ISO-BMFF box or supported sample-table bounds are invalid",
            )
        definition = format_for_extension(extension)
        required_member = (
            next((member for item_extension, member in definition.container_members
                  if item_extension == extension), None)
            if definition is not None else None
        )
        if required_member is None or header.startswith(cls.OLE_SIGNATURE):
            return ContainerValidationResult("valid")
        try:
            with zipfile.ZipFile(path) as archive:
                if archive.testzip() is not None:
                    return ContainerValidationResult("invalid", "ZIP container has a corrupt member")
                if required_member not in archive.namelist():
                    return ContainerValidationResult(
                        "invalid", f"ZIP container is missing {required_member}",
                    )
        except (OSError, RuntimeError, zipfile.BadZipFile, zlib.error):
            return ContainerValidationResult("invalid", "ZIP container is incomplete or invalid")
        return ContainerValidationResult("valid")
