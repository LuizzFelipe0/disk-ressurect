import { describe, expect, it } from "vitest";
import { translate, translateError, translateStatus } from "./translations";

describe("application translations", () => {
  it("localizes expanded discovery labels, scopes and stop reasons", () => {
    const languages = ["pt-BR", "en-US", "es-ES", "fr-FR", "zh-CN"] as const;
    const keys = [
      "advancedDiscoveryEvidenceOnly", "advancedDiscoveryDescription", "advancedDiscoveryResultHeading",
      "discoveryDisabledRunning", "discoveryDisabledConsent", "discoveryDisabledUsed",
      "discoveryStopComplete", "discoveryStopNoRanges", "discoveryStopLimit", "discoveryStopSafety",
      "discoveryStopError", "discoveryStopCancelled", "discoveryStopUnknown",
      "discoveryAllocationTrustedFree", "discoveryAllocationBitmapUnobserved",
      "discoveryAllocationPossiblyReused", "discoveryAllocationUnknown",
      "discoveryAllocationCurrentlyAllocated", "discoveryAllocationOther", "discoveryStateComplete",
      "discoveryStateStopped", "discoveryVolumeScope", "discoveryCandidatesFound", "discoveryRangeScanWork",
      "discoveryUniqueBytesRead", "discoverySourceReadTraffic", "discoveryElapsed", "discoveryStructuralMatch",
      "discoveryAttributionUnknown", "discoveryNoCandidates", "discoveryCategoriesMayOverlap",
      "discoveryTechnicalDetails", "discoveryAllocationEvidence", "discoveryBitmapValid",
      "discoveryBitmapUnavailable", "discoveryRequestedReadBytes", "discoveryReturnedReadBytes",
      "discoveryReadOperations", "discoveryCandidateValidationBytes", "discoveryCandidateBufferEstimate",
      "discoveryPendingCategoryWork", "discoverySourceIdentity", "discoveryVolumeOffsets", "discoveryStopCode",
      "discoveryTierCode", "discoveryTierStopCode", "discoveryTierRangeTruncated",
      "discoveryPotentialRangeScope", "discoverySelectedScope", "discoveryExaminedCoverage",
      "discoveryPendingSelectedScope", "discoveryDeferredByRangeCap", "discoveryMetricInconsistent",
      "discoveryYes", "discoveryNo",
    ] as const;
    for (const language of languages) {
      for (const key of keys) expect(translate(language, key)).toBeTruthy();
      expect(translate(language, "discoverySeconds", { seconds: "2.00" })).toContain("2.00");
    }
  });

  it("provides the main recovery actions in every language exported by the shared toggle", () => {
    const languages = ["pt-BR", "en-US", "es-ES", "fr-FR", "zh-CN"] as const;
    for (const language of languages) {
      if (language !== "en-US") expect(translate(language, "recoverSelected")).not.toBe("Recover selected");
      expect(translate(language, "sourceDisk")).toBeTruthy();
      expect(translate(language, "openFilters")).toBeTruthy();
      expect(translate(language, "fileTypeFilterScope")).toMatch(/scan|varredura|análisis|analyse|扫描|扫描工作量/i);
      expect(translate(language, "includeOrphaned")).toBeTruthy();
      expect(translate(language, "carvingScanBudget")).toBeTruthy();
      expect(translate(language, "carvingMaxFiles")).toBeTruthy();
      expect(translate(language, "carvingCandidateReadBudget")).toBeTruthy();
      expect(translate(language, "carvingCandidateRead1024")).toMatch(/1 GiB|1 Gio|1 GB|1 吉比字节/);
      expect(translate(language, "carvingRetainedBudget")).toBeTruthy();
      expect(translate(language, "usnMftCorrelationLimitReached")).toBeTruthy();
      expect(translate(language, "usnMftRecoverySourceLabel")).toBeTruthy();
      expect(translate(language, "recycleBinRecoveryHeading")).toBeTruthy();
      expect(translate(language, "usnJournalEvidenceHeading")).toBeTruthy();
      expect(translate(language, "ntfsLogFileEvidenceHeading")).toBeTruthy();
      expect(translate(language, "ntfsLogFileEvidenceInterpretation")).toBeTruthy();
      expect(translate(language, "ntfsLogFileEvidenceHeading")).toBeTruthy();
      expect(translate(language, "recycleBinSourceLabel")).toBeTruthy();
      expect(translate(language, "orphanedEntriesCount", { count: 2 })).toContain("2");
      expect(translate(language, "loadingContents", { name: "Photos" })).toContain("Photos");
      for (const key of ["includeOrphaned", "orphanedDeleted", "partitionLabel", "catalogItems", "statusScanningOrphans"] as const) {
        expect(translate(language, key)).not.toMatch(/MFT|NTFS/i);
      }
      expect(translate(language, "orphanScanWarning")).toBeTruthy();
      expect(translate(language, "orphanScanWarning")).toMatch(/64 GiB|64 Gio/);
      expect(translateStatus("Reconstructing PNG IDAT candidates within the configured search scope…", language))
        .toBe(translate(language, "statusPngIdatReconstruction"));
      expect(translateStatus("Reconstructing PNG payload candidates within the configured search scope…", language))
        .toBe(translate(language, "statusPngPayloadReconstruction"));
      expect(translateStatus("Evaluating bounded JPEG reconstruction and referenced EXIF thumbnails…", language))
        .toBe(translate(language, "statusJpegReconstruction"));
      expect(translateStatus("Checking referenced EXIF thumbnail components…", language))
        .toBe(translate(language, "statusJpegExifThumbnails"));
      expect(translateStatus("Finalizing the catalog and recovery evidence…", language))
        .toBe(translate(language, "statusCatalogFinalizing"));
      expect(translate(language, "orphanRecordAllocationSummary", {
        free: 9910, allocated: 0, mixed: 2, unknown: 921,
      })).toContain("9910");
      expect(translate(language, "validationEvidence", {
        coverage: 100, partitions: 1, ntfs: 1, deleted: 0, orphans: 0,
      })).toBeTruthy();
      expect(translate(language, "validationCachedSnapshot", {
        scannedAt: "2026-11-23T12:00:00Z", coverage: 100,
      })).toContain("2026-11-23");
      expect(translate(language, "forceFreshValidation")).toBeTruthy();
      expect(translate(language, "enablePngFragmentReconstruction")).toBeTruthy();
      expect(translate(language, "pngFragmentReconstructionInfo")).toBeTruthy();
      expect(translate(language, "enableJpegFragmentReconstruction")).toBeTruthy();
      expect(translate(language, "jpegFragmentReconstructionInfo")).toBeTruthy();
      expect(translate(language, "jpegReconstructionHeading")).toBeTruthy();
      const jpegSummary = translate(language, "jpegReconstructionSummary", {
        classification: "ambiguous", signatures: 2, total: 3, two: 1, three: 2,
        hypotheses: 2, unsupported: 0, added: 0, thumbnails: 0, bytes: "8192", reads: 12,
        work: 20, seconds: "0.5", memory: "1024", stop: "ambiguous",
      });
      expect(jpegSummary).toContain("ambiguous");
      expect(jpegSummary).not.toContain("{unsupported}");
      expect(translate(language, "jpegReconstructionIntegrityNotice")).toBeTruthy();
      expect(translate(language, "advancedDiscoveryRunning")).toBeTruthy();
      expect(translate(language, "partialExportRunning")).toBeTruthy();
      expect(translate(language, "expandedDiscoveryCompleted")).toBeTruthy();
      expect(translate(language, "partialExportCompleted")).toBeTruthy();
      expect(translate(language, "trustedRangeIncomplete", { reason: "range_collection_truncated" })).toContain("range_collection_truncated");
    }
  });

  it("localizes all recovery levels in every supported language", () => {
    const languages = ["pt-BR", "en-US", "es-ES", "fr-FR", "zh-CN"] as const;
    const keys = [
      "recoveryLevelLabel", "recoveryLevelBasic", "recoveryLevelBasicDescription",
      "recoveryLevelIntermediate", "recoveryLevelIntermediateDescription",
      "recoveryLevelAdvanced", "recoveryLevelAdvancedDescription",
    ] as const;
    for (const language of languages) {
      for (const key of keys) expect(translate(language, key)).toBeTruthy();
    }
  });

  it("localizes advanced operation status and validation messages", () => {
    const languages = ["pt-BR", "en-US", "es-ES", "fr-FR", "zh-CN"] as const;
    for (const language of languages) {
      expect(translateStatus("Expanded discovery completed; review its evidence summary.", language))
        .toBe(translate(language, "expandedDiscoveryCompleted"));
      expect(translateStatus("Partial export completed; original integrity remains unknown.", language))
        .toBe(translate(language, "partialExportCompleted"));
      expect(translateError("Explicit authorization is required to examine unknown-allocation ranges.", language))
        .toBe(translate(language, "expandedDiscoveryConsentError"));
    }
  });

  it("translates known workflow statuses and keeps dynamic backend errors intact", () => {
    expect(translateStatus("Scanning partitions…", "pt-BR")).toBe("Verificando partições…");
    expect(translateStatus("Scanning partitions…", "zh-CN")).toBe("正在扫描分区…");
    expect(translateStatus("Reading MFT metadata and searching for orphaned entries…", "pt-BR"))
      .toBe("Buscando arquivos fora da lista normal…");
    expect(translateStatus("Reading disk and scanning deleted MFT records | 15,921/500,104 bytes", "pt-BR"))
      .toBe("Lendo o disco e verificando registros MFT órfãos: 15,921/500,104 bytes");
    expect(translateStatus("Reading disk and scanning deleted MFT records | 15,921/500,104 bytes", "en-US"))
      .toBe("Reading the disk and checking orphan MFT records: 15,921/500,104 bytes");
    expect(translateStatus("Searching trusted free space for validated file candidates…", "pt-BR"))
      .toBe("Procurando candidatos validados no espaço livre confiável…");
    expect(translateStatus("Searching ranges with unobserved allocation bitmap for file candidates…", "fr-FR"))
      .toBe("Recherche de candidats dans les zones où la bitmap n’a pas été observée…");
    expect(translateStatus("Reading MFT records", "en-US")).toBe("Reading catalog items…");
    expect(translateStatus("Catalog ready: 12 MFT records.", "pt-BR")).toBe("Catálogo pronto: 12 itens.");
    expect(translateError("Choose a destination folder to continue.", "fr-FR")).toBe("Choisissez un dossier de destination pour continuer.");
    expect(translateError("OSError: device is unavailable", "es-ES")).toBe("OSError: device is unavailable");
    expect(translateError(
      "Error invoking remote method 'recovery:scan-catalog': Error: Physical storage size changed since it was selected (selected: 4096 bytes, device reports: 8192 bytes)",
      "pt-BR",
    )).toContain("4096 bytes, mas o dispositivo informa 8192 bytes");
  });
});
