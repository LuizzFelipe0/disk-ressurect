import { useCallback, useEffect, useRef, useState } from "react";
import { recoveryService } from "../services/recoveryService";
import type { CarvingOptions, ExpandedDiscoveryResult, PartialExportResult, RecoveryResult } from "../types/recovery";
import { useCatalogSelection } from "./useCatalogSelection";
import { useCatalogBrowser } from "./useCatalogBrowser";
import { useRecoveryOperationState } from "./useRecoveryOperationState";
import { useRecoverySource } from "./useRecoverySource";

export function useRecoveryController() {
  const operation = useRecoveryOperationState();
  const {
    backendStatus, isAdministrator, busy, error, status, progress, partitionScanCanResume,
    backendSessionGeneration, beginOperation, finishOperation,
    setBusy, setError, setStatus, setProgress, ensureAdministrator,
  } = operation;
  const browser = useCatalogBrowser(setError);
  const {
    catalog, setCatalog, preview, previewLoading, searchQuery, setSearchQuery,
    searchResult, searchingCatalog, childrenById, parentById, loadingFolderIds,
    expandedFolderIds, setRootParents, clear: clearBrowser, getGeneration: getCatalogGeneration,
    toggleFolder, previewFile,
  } = browser;
  const selection = useCatalogSelection(catalog, childrenById, parentById);
  const [availableExtensions, setAvailableExtensions] = useState<string[]>([]);
  const [extensions, setExtensions] = useState<string[]>([]);
  const [minimumSizeKb, setMinimumSizeKb] = useState(0);
  const [outputDirectory, setOutputDirectory] = useState("");
  const [recoveryResult, setRecoveryResult] = useState<RecoveryResult | null>(null);
  const catalogBuildRequest = useRef(0);
  const recoveryCommandInFlight = useRef(false);
  const activeCatalogOperationId = useRef<string | null>(null);
  const [catalogBuildActive, setCatalogBuildActive] = useState(false);
  const [catalogCancellationRequested, setCatalogCancellationRequested] = useState(false);
  const [expandedDiscoveryResult, setExpandedDiscoveryResult] = useState<ExpandedDiscoveryResult | null>(null);
  const [expandedDiscoveryAttempted, setExpandedDiscoveryAttempted] = useState(false);
  const [partialExportResult, setPartialExportResult] = useState<PartialExportResult | null>(null);
  const [advancedOperationKind, setAdvancedOperationKind] = useState<"discovery" | "partial" | null>(null);
  const activeAdvancedOperationId = useRef<string | null>(null);

  const clearCatalog = useCallback(() => {
    clearBrowser();
    selection.clearSelection();
    setRecoveryResult(null);
    setExpandedDiscoveryResult(null);
    setExpandedDiscoveryAttempted(false);
    setPartialExportResult(null);
  }, [clearBrowser, selection.clearSelection]);

  const source = useRecoverySource(clearCatalog, operation);

  useEffect(() => {
    void recoveryService.listSupportedFileTypes().then((fileTypes) => {
      setAvailableExtensions(fileTypes);
      setExtensions((current) => current.length ? current : fileTypes);
    }).catch((cause: unknown) => {
      setError(cause instanceof Error ? cause.message : String(cause));
    });
  }, [setError]);

  const buildCatalog = useCallback(async (
    includeOrphaned = false,
    carvingOptions?: CarvingOptions,
    forceFreshValidation = false,
  ): Promise<boolean> => {
    if (!source.selectedVolumeId || recoveryCommandInFlight.current) return false;
    recoveryCommandInFlight.current = true;
    setBusy(true);
    const generation = getCatalogGeneration();
    if (!await ensureAdministrator()) {
      recoveryCommandInFlight.current = false;
      setBusy(false);
      return false;
    }
    if (generation !== getCatalogGeneration()) {
      recoveryCommandInFlight.current = false;
      setBusy(false);
      return false;
    }
    clearCatalog();
    const catalogGeneration = getCatalogGeneration();
    const requestId = ++catalogBuildRequest.current;
    const operationId = beginOperation();
    activeCatalogOperationId.current = operationId;
    setCatalogBuildActive(true);
    setCatalogCancellationRequested(false);
    setError("");
    setProgress(null);
    setStatus(includeOrphaned
      ? "Reading MFT metadata and searching for orphaned entries…"
      : "Reading metadata and building the catalog…");
    try {
      const result = includeOrphaned
        ? await recoveryService.scanCatalog(
          source.selectedVolumeId, true, carvingOptions, forceFreshValidation, operationId,
        )
        : await recoveryService.scanCatalog(source.selectedVolumeId, false, undefined, false, operationId);
      if (catalogGeneration !== getCatalogGeneration() || requestId !== catalogBuildRequest.current) return false;
      setCatalog(result);
      setRootParents(result.roots);
      setStatus(`Catalog ready: ${result.recordCount.toLocaleString()} MFT records.`);
      return true;
    } catch (cause) {
      if (catalogGeneration === getCatalogGeneration() && requestId === catalogBuildRequest.current) {
        setError(cause instanceof Error ? cause.message : String(cause));
        setStatus("Unable to build the catalog.");
      }
      return false;
    } finally {
      if (requestId === catalogBuildRequest.current) setBusy(false);
      finishOperation(operationId);
      activeCatalogOperationId.current = null;
      setCatalogBuildActive(false);
      setCatalogCancellationRequested(false);
      recoveryCommandInFlight.current = false;
    }
  }, [source.selectedVolumeId, ensureAdministrator, clearCatalog, beginOperation,
    finishOperation, getCatalogGeneration, setCatalog, setRootParents, setBusy, setError, setProgress, setStatus]);

  const cancelCatalogBuild = useCallback(async () => {
    const operationId = activeCatalogOperationId.current;
    if (!operationId) return false;
    try {
      const result = await recoveryService.cancelOperation(operationId);
      if (result.accepted) setCatalogCancellationRequested(true);
      return result.accepted;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      return false;
    }
  }, [setError, setStatus]);

  const runExpandedDiscovery = useCallback(async (authorizeUnknownAllocation: boolean) => {
    if (!source.selectedVolumeId || !catalog || recoveryCommandInFlight.current
      || expandedDiscoveryAttempted) return false;
    if (!authorizeUnknownAllocation) {
      setError("Explicit authorization is required to examine unknown-allocation ranges.");
      return false;
    }
    recoveryCommandInFlight.current = true;
    setBusy(true); setError(""); setProgress(null); setExpandedDiscoveryResult(null);
    setAdvancedOperationKind("discovery");
    setStatus("Examining a bounded unknown-allocation range; current files may be present.");
    if (!await ensureAdministrator()) {
      recoveryCommandInFlight.current = false; setBusy(false); return false;
    }
    const operationId = beginOperation();
    activeAdvancedOperationId.current = operationId;
    try {
      setExpandedDiscoveryAttempted(true);
      const result = await recoveryService.expandedDiscovery(
        source.selectedVolumeId, true, operationId,
      );
      setExpandedDiscoveryResult(result);
      setStatus("Expanded discovery completed; review its evidence summary.");
      return true;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      setStatus("Expanded discovery failed.");
      return false;
    } finally {
      activeAdvancedOperationId.current = null;
      setAdvancedOperationKind(null);
      finishOperation(operationId); setBusy(false); recoveryCommandInFlight.current = false;
    }
  }, [source.selectedVolumeId, catalog, expandedDiscoveryAttempted, ensureAdministrator, beginOperation, finishOperation,
    setBusy, setError, setProgress, setStatus]);

  const exportPartial = useCallback(async () => {
    if (selection.selectedIds.size !== 1 || !outputDirectory.trim() || recoveryCommandInFlight.current) {
      setError("Select exactly one file and choose a safe destination for partial export.");
      return false;
    }
    recoveryCommandInFlight.current = true;
    setBusy(true); setError(""); setProgress(null); setPartialExportResult(null);
    setAdvancedOperationKind("partial");
    setStatus("Exporting readable NTFS extents; original integrity remains unknown.");
    if (!await ensureAdministrator()) {
      recoveryCommandInFlight.current = false; setBusy(false); return false;
    }
    const operationId = beginOperation();
    activeAdvancedOperationId.current = operationId;
    try {
      const [nodeId] = [...selection.selectedIds];
      const result = await recoveryService.exportPartial(nodeId, outputDirectory, operationId);
      setPartialExportResult(result);
      setStatus("Partial export completed; original integrity remains unknown.");
      return true;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      setStatus("Partial export failed.");
      return false;
    } finally {
      activeAdvancedOperationId.current = null;
      setAdvancedOperationKind(null);
      finishOperation(operationId); setBusy(false); recoveryCommandInFlight.current = false;
    }
  }, [selection.selectedIds, outputDirectory, ensureAdministrator, beginOperation, finishOperation,
    setBusy, setError, setProgress, setStatus]);

  const cancelAdvancedOperation = useCallback(async () => {
    const operationId = activeAdvancedOperationId.current;
    if (!operationId) return false;
    try {
      return (await recoveryService.cancelOperation(operationId)).accepted;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      return false;
    }
  }, [setError]);

  const chooseOutputDirectory = useCallback(async () => {
    try {
      const directory = await recoveryService.chooseOutputDirectory();
      if (directory) setOutputDirectory(directory);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    }
  }, [setError]);

  const recover = useCallback(async () => {
    if (!selection.selectedIds.size
        || (selection.selectedIds.size > 0 && !extensions.length) || !outputDirectory.trim()) {
    setError(!outputDirectory.trim() ? "Choose a destination folder to continue." : "Select files and at least one file type.");
      return;
    }
    if (recoveryCommandInFlight.current) return;
    recoveryCommandInFlight.current = true;
    setBusy(true);
    const sourceGeneration = source.getGeneration();
    const catalogGeneration = getCatalogGeneration();
    if (!await ensureAdministrator()) {
      recoveryCommandInFlight.current = false;
      setBusy(false);
      return;
    }
    if (sourceGeneration !== source.getGeneration() || catalogGeneration !== getCatalogGeneration()) {
      recoveryCommandInFlight.current = false;
      setBusy(false);
      return;
    }
    setError("");
    setProgress(null);
    setStatus("Recovering the selected items…");
    setRecoveryResult(null);
    const operationId = beginOperation();
    try {
      const result = await recoveryService.recover({
        selectedNodeIds: [...selection.selectedIds], excludedNodeIds: [...selection.excludedIds],
        outputDirectory, extensions, minimumSizeKb, operationId,
      });
      if (sourceGeneration !== source.getGeneration() || catalogGeneration !== getCatalogGeneration()) return;
      setRecoveryResult(result);
      setStatus(`Completed: ${result.recoveredCount} files recovered.`);
      setProgress({ stage: "extract", completed: 1, total: 1, message: "Recovery completed." });
    } catch (cause) {
      if (sourceGeneration === source.getGeneration() && catalogGeneration === getCatalogGeneration()) {
        setError(cause instanceof Error ? cause.message : String(cause));
        setStatus("Recovery failed.");
      }
    } finally {
      if (sourceGeneration === source.getGeneration() && catalogGeneration === getCatalogGeneration()) setBusy(false);
      finishOperation(operationId);
      recoveryCommandInFlight.current = false;
    }
  }, [selection.selectedIds, selection.excludedIds, extensions, outputDirectory, minimumSizeKb,
    source.getGeneration, ensureAdministrator, setError, setBusy, setProgress, setStatus,
    beginOperation, finishOperation, getCatalogGeneration]);

  const setExtensionSelected = useCallback((extension: string, checked: boolean) => {
    setExtensions((current) => checked
      ? [...new Set([...current, extension])]
      : current.filter((item) => item !== extension));
  }, []);

  return {
    backendStatus, isAdministrator, busy, error, status, progress, catalogBuildActive,
    catalogCancellationRequested,
    disks: source.disks, selectedDiskNumber: source.selectedDiskNumber,
    volumes: source.volumes, selectedVolumeId: source.selectedVolumeId, partitionScanCanResume,
    catalog, preview, previewLoading, searchQuery, setSearchQuery, searchResult, searchingCatalog,
    childrenById, parentById, loadingFolderIds, expandedFolderIds, toggleFolder, previewFile,
    ...selection, availableExtensions, extensions, minimumSizeKb, outputDirectory, recoveryResult,
    refreshDisks: source.refreshDisks, selectDisk: source.selectDisk,
    findPartitions: source.findPartitions, selectVolume: source.selectVolume, buildCatalog,
    chooseOutputDirectory, recover, setExtensionSelected, setMinimumSizeKb, setOutputDirectory,
    ensureAdministrator, backendSessionGeneration, cancelCatalogBuild,
    expandedDiscoveryResult, expandedDiscoveryAttempted, partialExportResult, advancedOperationKind,
    runExpandedDiscovery, exportPartial,
    cancelAdvancedOperation,
  };
}
