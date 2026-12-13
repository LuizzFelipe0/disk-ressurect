import { useCallback, useRef, useState, type RefObject } from "react";
import { recoveryService } from "../services/recoveryService";
import type { CarvingOptions, RecoveryLevel } from "../types/recovery";
import type { useCatalogBrowser } from "./useCatalogBrowser";
import type { useRecoveryOperationState } from "./useRecoveryOperationState";

export function useCatalogBuild(
  selectedVolumeId: string,
  browser: ReturnType<typeof useCatalogBrowser>,
  operation: ReturnType<typeof useRecoveryOperationState>,
  clearCatalog: () => void,
  recoveryCommandInFlight: RefObject<boolean>,
) {
  const { setCatalog, setRootParents, getGeneration: getCatalogGeneration } = browser;
  const { beginOperation, finishOperation, ensureAdministrator, setBusy, setError, setProgress, setStatus } = operation;
  const catalogBuildRequest = useRef(0);
  const activeCatalogOperationId = useRef<string | null>(null);
  const [catalogBuildActive, setCatalogBuildActive] = useState(false);
  const [catalogCancellationRequested, setCatalogCancellationRequested] = useState(false);

  const buildCatalog = useCallback(async (
    includeOrphaned = false,
    carvingOptions?: CarvingOptions,
    forceFreshValidation = false,
    recoveryLevel?: RecoveryLevel,
    authorizeUnknownAllocation = false,
  ): Promise<boolean> => {
    if (!selectedVolumeId || recoveryCommandInFlight.current) return false;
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
    const searchesAdditional = recoveryLevel ? recoveryLevel !== "basic" : includeOrphaned;
    setStatus(searchesAdditional
      ? "Reading MFT metadata and searching for orphaned entries…"
      : "Reading metadata and building the catalog…");
    try {
      const result = recoveryLevel
        ? await recoveryService.scanCatalog(
          selectedVolumeId, false, undefined, true, operationId, recoveryLevel,
          authorizeUnknownAllocation,
        )
        : includeOrphaned
        ? await recoveryService.scanCatalog(
          selectedVolumeId, true, carvingOptions, forceFreshValidation, operationId,
        )
        : await recoveryService.scanCatalog(selectedVolumeId, false, undefined, false, operationId);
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
  }, [selectedVolumeId, ensureAdministrator, clearCatalog, beginOperation,
    finishOperation, getCatalogGeneration, setCatalog, setRootParents, setBusy, setError, setProgress, setStatus, recoveryCommandInFlight]);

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
  }, [setError]);

  return { buildCatalog, cancelCatalogBuild, catalogBuildActive, catalogCancellationRequested };
}
