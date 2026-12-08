export type {
  CarvingOptions,
  RecoveryLevel,
  ContentCarvingSummary,
  FragmentReconstructionEvidence,
  PNGFragmentReconstructionSummary,
  PNGPayloadFragmentReconstructionSummary,
  JPEGFragmentReconstructionSummary,
  BackendRuntimeStatus,
  CatalogInfo,
  CatalogNode,
  CatalogSearchResult,
  FilePreview,
  DiskInfo,
  ProgressInfo,
  PrivilegeStatus,
  ExpandedDiscoveryResult,
  PartialExportResult,
  RecoveryResult,
  VolumeInfo,
} from "../../electron/contracts";

export type BackendStatus = "starting" | "ready" | "error";

export interface RecoveryOptions {
  selectedNodeIds: string[];
  excludedNodeIds: string[];
  outputDirectory: string;
  extensions: string[];
  minimumSizeKb: number;
  operationId?: string;
}
