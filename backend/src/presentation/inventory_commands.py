from modules.deep_scan.dto import PartitionScanRequestDto
from modules.disk.mapper import DiskDtoMapper
from modules.validation.dto import DiskValidationRequestDto


def _source_id_for_disk(disk):
    as_source = getattr(disk, "as_storage_source", None)
    return as_source().source_id if callable(as_source) else None


def register_raw_image(payload, storage_service):
    if storage_service is None:
        raise RuntimeError("Raw image sources are unavailable")
    source = storage_service.register_raw_image(payload.get("path", ""))
    return {
        "sourceId": source.source_id,
        "sourceType": source.source_type,
        "displayName": source.display_name,
        "sizeBytes": source.size_bytes,
    }


def list_source_partitions(payload, storage_service, session, progress):
    source_id = str(payload.get("sourceId", ""))
    if storage_service is None or not source_id:
        raise ValueError("A registered raw image source is required")
    source = storage_service.get_source(source_id)
    reader = storage_service.open_reader(source)
    try:
        if bool(payload.get("deepScan", False)):
            from dataclasses import replace
            from infrastructure.disk.lost_partition_scanner import LostPartitionScanner
            volumes = LostPartitionScanner(reader, -1).scan(progress)
            volumes = [replace(volume, source_id=source.source_id) for volume in volumes]
        else:
            from infrastructure.filesystems.ntfs.discovery.volume_scanner import NTFSVolumeScanner
            volumes = NTFSVolumeScanner(
                reader, -1, source_id=source.source_id,
            ).scan(progress)
    finally:
        reader.close()
    return [
        {
            "id": session.register_volume(volume, source.source_id),
            "sourceId": source.source_id,
            "sourceType": "raw_image",
            "diskNumber": -1,
            "partitionNumber": volume.partition_number,
            "offset": volume.partition_offset,
            "sizeBytes": volume.partition_size,
            "estimatedSize": volume.partition_size_is_estimated,
            "name": volume.display_name,
        }
        for volume in volumes
    ]


def list_disks(disk_service, session):
    result = []
    for item in disk_service.list_disks():
        source_id = _source_id_for_disk(item.disk)
        dto = DiskDtoMapper.disk(
            item, lambda volume: session.register_volume(volume, source_id),
        )
        result.append(dto.to_dict())
    return result


def list_partitions(payload, disk_service, deep_scan_service, session, progress):
    request = PartitionScanRequestDto.from_payload(payload)
    volumes, scanned_at = deep_scan_service.scan_partitions(
        request.disk_number,
        request.deep_scan,
        progress,
        resume=request.resume,
    )
    source_id = _source_id_for_disk(disk_service.get_disk(request.disk_number))
    return [
        DiskDtoMapper.partition(
            volume,
            session.register_volume(volume, source_id),
            scanned_at,
        ).to_dict()
        for volume in volumes
    ]


def validate_disk(payload, validation_service, progress):
    request = DiskValidationRequestDto.from_payload(payload)
    report = validation_service.validate_disk(
        request.disk_number,
        progress,
    )
    return validation_service.to_dto(report).to_dict()
