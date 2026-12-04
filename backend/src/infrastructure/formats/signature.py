import zlib
import zipfile

from modules.catalog.entities import SUPPORTED_CATALOG_EXTENSIONS
from infrastructure.formats.registry import (
    OLE_SIGNATURE as REGISTRY_OLE_SIGNATURE,
    SIGNATURES_BY_EXTENSION,
    ZIP_SIGNATURE as REGISTRY_ZIP_SIGNATURE,
    format_for_extension,
)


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
        signatures = cls.SIGNATURES.get(extension)
        if not signatures:
            return True
        definition = format_for_extension(extension)
        if definition is not None and definition.search_header_signature:
            return any(signature in header[:definition.header_window] for _, signature in signatures)
        return any(header[offset:offset + len(signature)] == signature for offset, signature in signatures)

    @classmethod
    def validate_container(cls, path, extension, header):
        definition = format_for_extension(extension)
        required_member = (
            next((member for item_extension, member in definition.container_members
                  if item_extension == extension), None)
            if definition is not None else None
        )
        if required_member is None or header.startswith(cls.OLE_SIGNATURE):
            return ""
        try:
            with zipfile.ZipFile(path) as archive:
                if archive.testzip() is not None:
                    return "ZIP container has a corrupt member"
                if required_member not in archive.namelist():
                    return f"ZIP container is missing {required_member}"
        except (OSError, RuntimeError, zipfile.BadZipFile, zlib.error):
            return "ZIP container is incomplete or invalid"
        return ""
