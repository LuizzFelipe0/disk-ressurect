"""Accounting and stop decisions for bounded catalog continuation."""


def initial_budget(previous_progress):
    return {
        "scanBaseline": int((previous_progress or {}).get("totalScanBytes", 0)),
        "scanThisOperation": 0,
        "candidateBaseline": int((previous_progress or {}).get(
            "totalCandidateBytesRead", 0,
        )),
        "candidateThisOperation": 0,
        "restoreBaseline": int((previous_progress or {}).get(
            "totalCandidateRestoreBytesRead", 0,
        )),
        "restoreThisOperation": 0,
        "jpegSignaturesSeen": 0,
        "jpegSignaturesExamined": 0,
        "jpegWorkUnits": 0,
        "jpegSourceBytes": 0,
        "jpegReadOperations": 0,
        "jpegElapsedSeconds": 0.0,
        "jpegRetainedBytes": 0,
        "jpegHypotheses": 0,
        "jpegCandidatesAdded": 0,
        "jpegStopReason": "pending",
    }


def charge_page(operation_budget_usage, summary):
    operation_budget_usage["scanThisOperation"] += max(
        0, int(summary.get("bytesScanned", 0)),
    )
    operation_budget_usage["candidateThisOperation"] += max(
        0, int(summary.get("candidateBytesRead", 0)),
    )
    operation_budget_usage["restoreThisOperation"] += max(
        0, int(summary.get("candidateRestoreBytesRead", 0)),
    )


def range_collection_byte_cap_stalled(snapshot):
    """Stop replaying a truncated run when the collector has no inner cursor."""
    summary = getattr(snapshot, "content_carving_summary", None) or {}
    page = summary.get("rangePage") or {}
    return (
        summary.get("stopReason") == "range_collection_truncated"
        and bool(page.get("byteLimitReached"))
        and int(page.get("pendingRangeCount", 0)) > 0
    )


def continuation_stop(snapshot, previous_progress, current_progress, start_index):
    """Return None only when another page can advance the cursor."""
    summary = snapshot.content_carving_summary or {}
    page = summary.get("rangePage") or {}
    actual_start_index = int(page.get("rangeWindowStartIndex", start_index))
    if (previous_progress and current_progress
            and previous_progress.get("bitmapSha256")
            != current_progress.get("bitmapSha256")):
        # A changed allocation bitmap invalidates the old cursor;
        # compare progress against the page actually rescanned.
        actual_start_index = 0
    next_index = int((current_progress or {}).get("nextRangeIndex", start_index))
    pending = int((current_progress or {}).get(
        "pendingRangeCount", page.get("pendingRangeCount", 0),
    ))
    cap_stalled = range_collection_byte_cap_stalled(snapshot)
    png_stop = str((summary.get("pngFragmentReconstruction") or {}).get(
        "stopReason", "",
    ))
    if png_stop in {
        "signature_limit", "combination_limit", "read_limit", "time_limit",
        "memory_limit", "cumulative_combination_limit",
        "cumulative_time_limit",
    }:
        return "resource_limit"
    if png_stop in {"read_error", "search_error", "range_error"}:
        return "error"
    if (summary.get("stopReason") == "advanced_recovery_pending"
            and pending <= 0):
        return "advanced_recovery_pending"
    page_resource_limited = any(bool(summary.get(key)) for key in (
        "scanLimitReached", "candidateLimitReached",
        "fileCountLimitReached", "retainedBytesLimitReached",
    ))
    if page_resource_limited:
        return "resource_limit"
    if pending <= 0 and page.get("collectionScopeComplete", True):
        return "scope_complete"
    if not current_progress:
        return "cursor_unavailable"
    if cap_stalled or next_index <= actual_start_index:
        return "non_progress"
    return None
