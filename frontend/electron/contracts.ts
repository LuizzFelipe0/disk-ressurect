export interface DiskInfo {
  number: number;
  model: string;
  sizeBytes: number;
  serialNumber: string;
  displayName: string;
  cachedPartitions?: VolumeInfo[];
  deepScanResumeAvailable?: boolean;
}

export interface VolumeInfo {
  id: string;
  diskNumber: number;
  partitionNumber: number;
  offset: number;
  sizeBytes: number;
  estimatedSize: boolean;
  name: string;
  scanSavedAt?: string;
}

export interface CarvingOptions {
  scanBudgetGiB: 1 | 4 | 16 | 64;
  maxFiles: 256 | 512 | 1024 | 2048 | 4096 | 8192 | 16384;
  maxRetainedMiB: 128 | 256 | 512;
  maxCandidateReadMiBPerFormat: 256 | 512 | 1024;
  enablePngFragmentReconstruction?: boolean;
  enableJpegFragmentReconstruction?: boolean;
}

export type RecoveryLevel = "basic" | "intermediate" | "advanced";

export interface ExpandedDiscoveryResult {
  status: "complete" | "stopped";
  stopReason: string;
  sourceIdentity: string;
  volumeStart: number;
  volumeEnd: number;
  allocationEvidence: string;
  tiers: Record<string, Record<string, number | string | boolean>>;
  candidates: Array<{
    offset: number; extension: string; sizeBytes: number; sha256: string;
    allocationStatuses: string[]; structuralStatus: string; historicalAttribution: string;
  }>;
  sourceReadBytes: number; requestedSourceBytes: number; sourceReadOperations: number;
  uniqueSourceBytes: number; scanBytes: number;
  candidateValidationBytes: number; peakCandidateBufferBytes: number;
  pendingRangeBytes: number; elapsedSeconds: number;
  scanElapsedSeconds?: number; preparationElapsedSeconds?: number;
}

export interface PartialExportResult {
  status: string; reason: string; outputPath?: string | null;
  declaredSizeBytes: number; availableBytes: number; unavailableBytes: number;
  uncertainBytes: number; missingIntervals: Array<{
    logicalStart: number; sourceOffset: number; length: number; reason: string;
  }>;
  requestedSourceBytes: number; returnedSourceBytes: number;
  uniquePhysicalCoverageBytes: number; readOperations: number;
  retainedBytesEstimate: number; outputBytes: number; elapsedSeconds: number;
  stopReason: string; completeOriginal: false; originalIntegrity: "unknown";
}

export interface FragmentReconstructionEvidence {
  strategy:
    | "aligned_complete_idat_chunks"
    | "single_idat_payload_split"
    | "jpeg_fragment_reconstruction"
    | "jpeg_exif_thumbnail";
  signatureOffset: number;
  sourceRanges: [number, number][];
  orderedFragments: Array<[number, number, number] | {
    logicalOffset: number;
    physicalOffset: number;
    length: number;
  }>;
  validation: "png_structure_hypothesis" | "baseline_entropy_valid" | "not_validated";
  searchComplete: boolean;
  searchStopReason?: string;
  searchClassification?: string;
  hypothesisStatus?:
    | "unique_hypothesis_in_scope"
    | "multiple_competing_hypotheses"
    | "resource_limited_search"
    | "inconclusive_search"
    | "rejected";
  extentCount?: number;
  historicalIntegrity?: "unknown";
  metadataAssociation?: string;
  parentSourceRange?: [number, number];
}

export interface PNGFragmentReconstructionSummary {
  enabled: boolean;
  strategy: "aligned_complete_idat_chunks";
  signaturesSeen: number;
  signaturesExamined: number;
  signatureDiscoveryComplete: boolean;
  candidatesFound: number;
  structuralHypotheses: number;
  signaturesRejected: number | null;
  combinationsEvaluated: number;
  bytesRead: number;
  elapsedSeconds: number;
  retainedBytesEstimate: number;
  retainedMemoryDefinition: string;
  stopReason: string;
  searchScope: string;
  integrity: "unknown_without_independent_original_hash";
  hypothesesByStatus: Record<string, number>;
  signatureSetTruncated?: boolean;
  limits: {
    combinationsPerPass: number;
    passes: number;
    combinations: number;
    bytesReadPerPass: number;
    bytesRead: number;
    candidateBytes: number;
    secondsPerPass: number;
    seconds: number;
    retainedBytes: number;
  };
}

export interface PNGPayloadFragmentReconstructionSummary {
  enabled: boolean;
  strategy: "single_cluster_aligned_idat_payload_cut";
  status: "complete" | "stopped" | "not_run";
  classification: string;
  stopReason: string;
  signaturesSeen: number;
  signaturesExamined?: number;
  cutsConsidered: number;
  continuationOffsetsConsidered: number;
  combinationsEvaluated: number;
  candidateEvaluations: number;
  constraintRejections: number;
  structuralRejections: number;
  structuralHypotheses: number;
  catalogCandidatesAdded: number;
  pendingCombinations: number | null;
  bytesRead: number;
  uniqueBytesRead: number;
  readOperations: number;
  elapsedSeconds: number;
  retainedBytesEstimate: number;
  retainedMemoryDefinition: string;
  integrity: "unknown_without_independent_original_hash";
  searchScope?: string;
  limits?: Record<string, number>;
}

export interface JPEGFragmentReconstructionSummary {
  enabled: boolean;
  status: "complete" | "pending" | "stopped" | "not_run";
  classification: string;
  stopReason: string;
  scopeComplete: boolean;
  signatureDiscoveryComplete: boolean;
  eligibleSignatures: number;
  signaturesExamined: number;
  unexaminedSignatures: number;
  twoExtentHypotheses: number;
  threeExtentHypotheses: number;
  unsupportedCandidates: number;
  structuralHypotheses: number;
  catalogCandidatesAdded: number;
  bytesRead: number;
  readOperations: number;
  candidateWorkUnits: number;
  elapsedSeconds: number;
  retainedBytesEstimate: number;
  retainedMemoryDefinition: string;
  integrity: "unknown";
  historicalAttribution: "unknown";
  limits: Record<string, number>;
  thumbnailOutcomes?: Array<{
    parentOffset: number;
    status: string;
    reason: string;
    componentRange: number[] | null;
    componentSize: number;
    validation: string;
    metadataAssociation: string;
    historicalIntegrity: "unknown";
  }>;
}

export interface CatalogNode {
  id: string;
  name: string;
  path: string;
  isDirectory: boolean;
  sizeBytes: number;
  hasChildren: boolean;
  parentId?: string | null;
  ancestorIds?: string[];
  isDeleted?: boolean;
  isOrphaned?: boolean;
  isContentCarved?: boolean;
  contentValidation?: "signature_match" | "signature_mismatch" | "format_structure_match" | "fragment_structure_hypothesis" | "unavailable" | "incomplete_metadata" | "invalid_size" | "unsupported";
  clusterAllocationStatus?: "free" | "allocated" | "mixed" | "unknown" | "partially_observed" | "unavailable" | "no_non_sparse_runs" | "bitmap_unobserved" | "possibly_reused";
  metadataConsistent?: boolean;
  recoverySource?: "recycle_bin" | string;
  originalPath?: string;
  deletionTimestampUtc?: string;
  originalSizeBytes?: number;
  dataExtentResolution?: "resolved" | "inconclusive";
  dataExtentResolutionReason?: string;
  dataExtentCount?: number;
  fragmentReconstruction?: FragmentReconstructionEvidence;
}

export interface ContentCarvingSummary {
  filesFound: number;
  bytesScanned: number;
  scanLimitReached: boolean;
  candidateBytesRead: number;
  candidateLimitReached: boolean;
  fileCountLimitReached: boolean;
  retainedBytesLimitReached: boolean;
  rangeCount: number;
  rangeCollectionTruncated: boolean;
  filesFoundByExtension?: Record<string, number>;
  candidatesExaminedByExtension?: Record<string, number>;
  candidateBytesReadByExtension?: Record<string, number>;
  candidateLimitReachedByExtension?: Record<string, boolean>;
  fileSizeLimitReachedByExtension?: Record<string, boolean>;
  decodedDataLimitReachedByExtension?: Record<string, boolean>;
  candidateReadCapBytes?: number;
  candidateReadCapBytesPerFormat?: number;
  maxFileBytes?: number;
  maxDecodedPngBytes?: number;
  scanByteCap?: number;
  retainedBytesCap?: number;
  fileCountCap?: number;
  rangeBytesRetained?: number;
  rangeCollectionCapBytes?: number;
  formatsAttempted?: string[];
  validationScope?: string;
  pngFragmentReconstruction?: PNGFragmentReconstructionSummary;
  pngPayloadFragmentReconstruction?: PNGPayloadFragmentReconstructionSummary;
  jpegFragmentReconstruction?: JPEGFragmentReconstructionSummary;
  continuation?: {
    passes: number;
    stopReason: string;
    pendingRangeCount: number;
    maxPasses: number;
  };
  allocationIndependentSearch?: {
    status: "window_scanned" | "partial_window" | "not_examined";
    allocationEvidence: "unknown";
    windowStartIndex: number;
    windowEndIndex: number;
    windowBytes: number;
    examinedBytes: number;
    totalExaminedBytes?: number;
    authorizedBytes?: number;
    scanBudgetBytes?: number;
    remainingAuthorizedBytes?: number;
    pendingWindowCount: number;
    stopReason: string;
    continuationSupported: boolean;
    candidateScope: "signatures_in_window_continuations_across_volume";
    historicalIntegrity: "unknown";
  };
  stopReason?: string;
  rangePage?: {
    observedRangeCount: number;
    retainedRangeCount: number;
    pendingRangeCount: number;
    collectionScopeComplete: boolean;
    scanScopeComplete: boolean;
    byteLimitReached: boolean;
  };
}

export interface LowConfidenceCarvingTier extends ContentCarvingSummary {
  confidence: string;
  allocationStatus: "bitmap_unobserved" | "possibly_reused";
  catalogItemsAdded: number;
}

export interface LowConfidenceCarvingSummary {
  bitmapUnobserved: LowConfidenceCarvingTier;
  possiblyReused: LowConfidenceCarvingTier;
}

export interface CatalogInfo {
  recordCount: number;
  orphanedRecordCount?: number;
  contentCarvedCount?: number;
  orphanScanPerformed?: boolean;
  diskValidation?: DiskValidationSummary;
  contentCarving?: ContentCarvingSummary;
  lowConfidenceCarving?: LowConfidenceCarvingSummary;
  recycleBinRecovery?: RecycleBinRecoverySummary;
  usnJournalEvidence?: UsnJournalEvidenceSummary;
  ntfsLogFileEvidence?: NtfsLogFileEvidenceSummary;
  availableExtensions: string[];
  roots: CatalogNode[];
}

export interface RecycleBinRecoverySummary {
  status: "complete" | "inconclusive";
  inconclusive: boolean;
  indexCount: number;
  aliasesAdded: number;
  pairedCount: number;
  missingContentCount: number;
  ambiguousContentCount: number;
  metadataMismatchCount: number;
  invalidIndexCount: number;
  readErrorCount: number;
  limitedIndexCount: number;
  incompleteContentCount: number;
  unsupportedExtensionCount: number;
  directoryContentCount: number;
}

export interface UsnJournalEvidenceSummary {
  status: "complete" | "inconclusive";
  inconclusive: boolean;
  journalCount: number;
  streamCount: number;
  bytesRead: number;
  recordsExamined: number;
  parsedRecords: number;
  deletedEvents: number;
  malformedRecords: number;
  limitReached: boolean;
  errorCount: number;
  matchedMftRecords?: number;
  matchedDeletedMftRecords?: number;
  staleReferences?: number;
  unmatchedReferences?: number;
  signatureMatchedRecords?: number;
  signatureMismatches?: number;
  incompleteRecords?: number;
  aliasesAdded?: number;
  correlationLimitReached?: boolean;
}

export interface NtfsLogFileEvidenceSummary {
  status: "complete" | "inconclusive";
  inconclusive: boolean;
  logFileCount: number;
  bytesRead: number;
  pagesExamined: number;
  restartPages: number;
  recordPages: number;
  malformedPages: number;
  currentLsns: string[];
  limitReached: boolean;
  errorCount: number;
  reason?: string | null;
  recoveryClaim: "structural_evidence_only";
}

export interface DiskValidationSummary {
  coverageStatus: "complete" | "incomplete" | "cached_snapshot" | "unavailable";
  evidenceFreshness?: "fresh" | "cached_snapshot";
  evidenceScannedAt?: string | null;
  assessment: "evidence_collected" | "inconclusive";
  bytesRead: number;
  sizeBytes: number;
  readErrorCount: number;
  partitionCount: number;
  ntfsVolumeCount: number;
  deletedMftRecordCount: number;
  orphanedFileRecordCount: number;
  inconsistentMftRecordCount?: number;
  orphanRecordsByAllocationStatus?: { free: number; allocated: number; mixed: number; unknown: number };
  unsupportedFilesystems: string[];
  validationError?: string;
}

export interface CatalogSearchResult {
  totalMatches: number;
  results: CatalogNode[];
}

export interface FilePreview {
  available: boolean;
  reason?: "unsupported_format" | "too_large" | "invalid_content";
  name?: string;
  mimeType?: string;
  kind?: "image" | "pdf";
  sizeBytes?: number;
  dataBase64?: string;
}

export interface ProgressInfo {
  stage: string;
  completed: number;
  total: number;
  message: string;
  operationId?: string;
}

export interface RecoveryResult {
  recoveredCount: number;
  candidateCount: number;
  selectedCount?: number;
  rejectedCount?: number;
  statusCounts?: Record<string, number>;
  results?: Array<{ name: string; path: string; status: string; reason: string; bytesWritten: number }>;
  resultsTruncated?: boolean;
  cancelled?: boolean;
}

export interface BackendRuntimeStatus {
  state: "starting" | "ready" | "error";
  message: string;
}

export interface PrivilegeStatus {
  isAdministrator: boolean;
}

export interface DesktopApi {
  listDisks(): Promise<DiskInfo[]>;
  listPartitions(diskNumber: number, deepScan: boolean, resume?: boolean, operationId?: string): Promise<VolumeInfo[]>;
  scanCatalog(
    volumeId: string, includeOrphaned?: boolean, carvingOptions?: CarvingOptions,
    forceFreshValidation?: boolean,
    operationId?: string,
    recoveryLevel?: RecoveryLevel,
    authorizeUnknownAllocation?: boolean,
  ): Promise<CatalogInfo>;
  expandedDiscovery(volumeId: string, authorizeUnknownAllocation: true, operationId?: string): Promise<ExpandedDiscoveryResult>;
  exportPartial(nodeId: string, outputDirectory: string, operationId?: string): Promise<PartialExportResult>;
  cancelOperation(operationId: string): Promise<{ accepted: boolean }>;
  searchCatalog(query: string): Promise<CatalogSearchResult>;
  listSupportedFileTypes(): Promise<string[]>;
  getChildren(nodeId: string): Promise<CatalogNode[]>;
  previewFile(nodeId: string): Promise<FilePreview>;
  recover(options: {
    selectedNodeIds: string[];
    excludedNodeIds: string[];
    outputDirectory: string;
    extensions: string[];
    minimumSizeKb: number;
    operationId?: string;
  }): Promise<RecoveryResult>;
  chooseOutputDirectory(): Promise<string | null>;
  onProgress(callback: (progress: ProgressInfo) => void): () => void;
  getBackendStatus(): Promise<BackendRuntimeStatus>;
  onBackendStatus(callback: (status: BackendRuntimeStatus) => void): () => void;
  getPrivilegeStatus(): Promise<PrivilegeStatus>;
  requestAdministrator(): Promise<{ relaunched: boolean; cancelled: boolean; accessGranted?: boolean }>;
}

declare global {
  interface Window {
    diskResurrect: DesktopApi;
  }
}
