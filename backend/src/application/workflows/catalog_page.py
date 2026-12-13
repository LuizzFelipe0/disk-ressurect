"""Select validation evidence for one partition without changing the report."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass


Ranges = Sequence[tuple[int, int]]


def page_cursor(report, partition_offset):
    check = next((
        item for item in report.get("ntfs_checks", ())
        if int(item.get("partitionOffset", -1)) == int(partition_offset)
    ), {})
    bitmap = (check.get("bitmapAllocation") or {}).get("bitmapSha256")
    progress = dict(check.get("contentCarvingRangeProgress") or {})
    if bitmap:
        progress["bitmapSha256"] = bitmap
    return bitmap, progress


@dataclass(frozen=True)
class PageEvidence:
    orphans: Sequence[object] | None = None
    ranges: Ranges | None = None
    truncated: bool = False
    uncertain_ranges: Mapping[str, Ranges] | None = None
    uncertain_truncated: Mapping[str, bool] | None = None
    allocation_bitmap_valid: bool | None = None

    @classmethod
    def from_report(cls, report, partition_offset):
        offset = int(partition_offset)
        check = next((
            item for item in report.get("ntfs_checks", ())
            if int(item.get("partitionOffset", -1)) == offset
        ), {})
        return cls(
            orphans=report.get("orphan_records_by_partition", {}).get(offset),
            ranges=report.get("content_carving_ranges_by_partition", {}).get(offset),
            truncated=report.get("content_carving_ranges_truncated_by_partition", {}).get(offset, False),
            uncertain_ranges=report.get("uncertain_content_carving_ranges_by_partition", {}).get(offset),
            uncertain_truncated=report.get(
                "uncertain_content_carving_ranges_truncated_by_partition", {},
            ).get(offset),
            allocation_bitmap_valid=(
                bool(check["bitmapRecordValid"])
                if "bitmapRecordValid" in check else None
            ),
        )
