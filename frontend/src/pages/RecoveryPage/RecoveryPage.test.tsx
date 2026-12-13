// @vitest-environment jsdom
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import type { RecoveryResult } from "../../types/recovery";
import { RecoveryPage } from "./index";
import { RecoveryStep } from "./steps/RecoveryStep";
import { translate } from "../../i18n/translations";
import type { RecoveryStepProps } from "./steps/types";

const { recovery, treeRenderCount } = vi.hoisted(() => ({
  recovery: {
    backendStatus: "ready",
    isAdministrator: true,
    busy: false,
    catalogBuildActive: false,
    catalogCancellationRequested: false,
    cancelCatalogBuild: vi.fn(),
    cancelAdvancedOperation: vi.fn(),
    runExpandedDiscovery: vi.fn(),
    exportPartial: vi.fn(),
    advancedOperationKind: "" as "" | "discovery" | "partial" | "recovery",
    recoveryCancellationRequested: false,
    expandedDiscoveryResult: null as import("../../types/recovery").ExpandedDiscoveryResult | null,
    expandedDiscoveryAttempted: false,
    partialExportResult: null as import("../../types/recovery").PartialExportResult | null,
    error: "",
    status: "Catalog ready",
    progress: null,
    partitionScanCanResume: false,
    disks: [],
    selectedDiskNumber: "1",
    volumes: [],
    selectedVolumeId: "1:4096",
    catalog: {
      recordCount: 42,
      orphanedRecordCount: 0,
      contentCarvedCount: 0,
      orphanScanPerformed: true,
      availableExtensions: [],
      roots: [],
      diskValidation: {
        coverageStatus: "complete",
        assessment: "inconclusive",
        bytesRead: 100,
        sizeBytes: 100,
        readErrorCount: 0,
        partitionCount: 1,
        ntfsVolumeCount: 1,
        deletedMftRecordCount: 0,
        orphanedFileRecordCount: 10833,
        inconsistentMftRecordCount: 0,
        orphanRecordsByAllocationStatus: { free: 9910, allocated: 0, mixed: 2, unknown: 921 },
      },
      contentCarving: {
        filesFound: 0,
        bytesScanned: 168820736,
        scanLimitReached: false,
        candidateBytesRead: 536870912,
        candidateLimitReached: true,
        fileCountLimitReached: false,
        retainedBytesLimitReached: false,
        rangeCount: 1,
        rangeCollectionTruncated: false,
        filesFoundByExtension: { ".jpg": 0, ".png": 0, ".pdf": 0 },
        candidatesExaminedByExtension: { ".jpg": 12, ".png": 8, ".pdf": 1 },
        candidateBytesReadByExtension: { ".jpg": 536870912, ".png": 0, ".pdf": 0 },
        candidateLimitReachedByExtension: { ".jpg": true, ".png": false, ".pdf": false },
        fileSizeLimitReachedByExtension: { ".jpg": false, ".png": false, ".pdf": false },
        decodedDataLimitReachedByExtension: { ".jpg": false, ".png": false, ".pdf": false },
        candidateReadCapBytes: 805306368,
        candidateReadCapBytesPerFormat: 268435456,
        scanByteCap: 1073741824,
        maxFileBytes: 33554432,
        maxDecodedPngBytes: 134217728,
        retainedBytesCap: 134217728,
        fileCountCap: 256,
        formatsAttempted: [".jpg", ".png", ".pdf"],
        validationScope: "contiguous_structure_and_signature",
        stopReason: "range_collection_truncated",
        rangePage: {
          observedRangeCount: 3, retainedRangeCount: 1, pendingRangeCount: 2,
          collectionScopeComplete: false, scanScopeComplete: true, byteLimitReached: false,
        },
        allocationIndependentSearch: {
          status: "partial_window",
          allocationEvidence: "unknown",
          windowStartIndex: 2,
          windowEndIndex: 3,
          windowBytes: 1024,
          examinedBytes: 512,
          pendingWindowCount: 7,
          stopReason: "scan_budget",
          continuationSupported: true,
          candidateScope: "signatures_in_window_continuations_across_volume",
          historicalIntegrity: "unknown",
        },
        pngFragmentReconstruction: {
          enabled: true,
          strategy: "aligned_complete_idat_chunks",
          signaturesSeen: 2,
          signaturesExamined: 2,
          signatureDiscoveryComplete: true,
          candidatesFound: 1,
          structuralHypotheses: 1,
          signaturesRejected: 0,
          combinationsEvaluated: 8,
          bytesRead: 4096,
          elapsedSeconds: 0.25,
          retainedBytesEstimate: 1024,
          retainedMemoryDefinition: "Synthetic retained estimate",
          stopReason: "search_exhausted",
          searchScope: "complete aligned IDAT chunks",
          integrity: "unknown_without_independent_original_hash",
          hypothesesByStatus: { unique_hypothesis_in_scope: 1 },
          limits: {
            combinationsPerPass: 64, passes: 4, combinations: 256,
            bytesReadPerPass: 8388608, bytesRead: 33554432, candidateBytes: 2097152,
            secondsPerPass: 2, seconds: 8, retainedBytes: 16777216,
          },
        },
        jpegFragmentReconstruction: null as import("../../types/recovery").JPEGFragmentReconstructionSummary | null,
        pngPayloadFragmentReconstruction: {
          enabled: true,
          strategy: "single_cluster_aligned_idat_payload_cut",
          status: "complete",
          classification: "unique_structural_hypothesis_in_scope",
          stopReason: "search_exhausted",
          signaturesSeen: 2,
          signaturesExamined: 2,
          cutsConsidered: 6,
          continuationOffsetsConsidered: 12,
          combinationsEvaluated: 12,
          candidateEvaluations: 1,
          constraintRejections: 11,
          structuralRejections: 0,
          structuralHypotheses: 1,
          catalogCandidatesAdded: 1,
          pendingCombinations: 0,
          bytesRead: 4096,
          uniqueBytesRead: 4096,
          readOperations: 4,
          elapsedSeconds: 0.1,
          retainedBytesEstimate: 1024,
          retainedMemoryDefinition: "Synthetic estimate, not RSS",
          integrity: "unknown_without_independent_original_hash",
          searchScope: "single payload cut",
          limits: { combinations: 256 },
        },
      },
      lowConfidenceCarving: {
        bitmapUnobserved: {
          filesFound: 0, bytesScanned: 134217728, scanLimitReached: true,
          candidateBytesRead: 0, candidateLimitReached: false, fileCountLimitReached: false,
          retainedBytesLimitReached: false, rangeCount: 1, rangeCollectionTruncated: false,
          filesFoundByExtension: { ".jpg": 0 }, candidatesExaminedByExtension: { ".jpg": 2 },
          candidateBytesReadByExtension: { ".jpg": 0 }, formatsAttempted: [".jpg"],
          validationScope: "contiguous_structure_and_signature", confidence: "low",
          allocationStatus: "bitmap_unobserved", catalogItemsAdded: 0,
          candidateReadCapBytes: 50331648, candidateReadCapBytesPerFormat: 16777216,
          maxFileBytes: 16777216, maxDecodedPngBytes: 16777216,
          scanByteCap: 134217728, retainedBytesCap: 33554432, fileCountCap: 64,
          rangeBytesRetained: 4096, rangeCollectionCapBytes: 134217728,
        },
        possiblyReused: {
          filesFound: 0, bytesScanned: 0, scanLimitReached: false,
          candidateBytesRead: 0, candidateLimitReached: false, fileCountLimitReached: false,
          retainedBytesLimitReached: false, rangeCount: 0, rangeCollectionTruncated: false,
          filesFoundByExtension: { ".jpg": 0 }, candidatesExaminedByExtension: { ".jpg": 0 },
          candidateBytesReadByExtension: { ".jpg": 0 }, formatsAttempted: [".jpg"],
          validationScope: "contiguous_structure_and_signature", confidence: "low",
          allocationStatus: "possibly_reused", catalogItemsAdded: 0,
          candidateReadCapBytes: 50331648, candidateReadCapBytesPerFormat: 16777216,
          maxFileBytes: 16777216, maxDecodedPngBytes: 16777216,
          scanByteCap: 134217728, retainedBytesCap: 33554432, fileCountCap: 64,
          rangeBytesRetained: 0, rangeCollectionCapBytes: 134217728,
        },
      },
      recycleBinRecovery: {
        status: "inconclusive", inconclusive: true, indexCount: 3, aliasesAdded: 1,
        pairedCount: 2, missingContentCount: 1, ambiguousContentCount: 0,
        metadataMismatchCount: 0, invalidIndexCount: 0, readErrorCount: 0,
        limitedIndexCount: 0, incompleteContentCount: 0, unsupportedExtensionCount: 1,
        directoryContentCount: 0,
      },
      usnJournalEvidence: {
        status: "inconclusive", inconclusive: true, journalCount: 1, streamCount: 1,
        bytesRead: 1024, recordsExamined: 4, parsedRecords: 3, deletedEvents: 1,
        malformedRecords: 1, limitReached: true, errorCount: 0,
      },
      ntfsLogFileEvidence: {
        status: "inconclusive", inconclusive: true, logFileCount: 1,
        bytesRead: 8192, pagesExamined: 2, restartPages: 1, recordPages: 1,
        malformedPages: 0, currentLsns: ["0x0000000000010008"],
        limitReached: false, errorCount: 0, reason: null,
        recoveryClaim: "structural_evidence_only",
      },
    },
    preview: null,
    previewLoading: false,
    searchQuery: "",
    searchResult: null,
    searchingCatalog: false,
    childrenById: {},
    expandedFolderIds: new Set(),
    loadingFolderIds: new Set(),
    selectedIds: new Set(),
    extensions: [],
    availableExtensions: [],
    minimumSizeKb: 0,
    outputDirectory: "D:\\Recovered",
    recoveryResult: null as RecoveryResult | null,
    refreshDisks: vi.fn(),
    selectDisk: vi.fn(),
    findPartitions: vi.fn(),
    selectVolume: vi.fn(),
    buildCatalog: vi.fn(),
    setOutputDirectory: vi.fn(),
    chooseOutputDirectory: vi.fn(),
    setExtensionSelected: vi.fn(),
    setMinimumSizeKb: vi.fn(),
    selectAll: vi.fn(),
    clearSelection: vi.fn(),
    recover: vi.fn(),
    setSearchQuery: vi.fn(),
    toggleFolder: vi.fn(),
    isSelected: vi.fn(() => false),
    toggleSelection: vi.fn(),
    previewFile: vi.fn(),
    ensureAdministrator: vi.fn(),
  },
  treeRenderCount: { value: 0 },
}));

vi.mock("../../hooks/useRecoveryController", () => ({
  useRecoveryController: () => recovery,
}));

vi.mock("../../components/RecoveryTree", async () => {
  const React = await import("react");
  const MockRecoveryTree = React.memo(() => {
    treeRenderCount.value += 1;
    return React.createElement("div", { "data-testid": "recovery-tree" });
  });
  return { RecoveryTree: MockRecoveryTree };
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  window.location.hash = "#/";
});

const renderRecoveryPage = (initialEntry = "/recovery") => {
  const router = createMemoryRouter([
    { path: "/", element: <h1>Home</h1> },
    { path: "/recovery", element: <RecoveryPage /> },
    { path: "*", element: <h1>Unknown route</h1> },
  ], { initialEntries: [initialEntry] });
  return { ...render(<RouterProvider router={router} />), router };
};
const goToCatalog = () => fireEvent.click(screen.getByRole("button", { name: "4 Catálogo" }));
const goToScan = () => fireEvent.click(screen.getByRole("button", { name: "3 Varredura" }));

describe("RecoveryPage audit details", () => {
  it("keeps recovery status outside the scrolling workflow content", () => {
    renderRecoveryPage();
    const content = document.getElementById("recovery-page-content");
    const status = screen.getByLabelText("Status da recuperação");
    expect(content).toBeTruthy();
    expect(content?.contains(status)).toBe(false);
  });

  it("offers cancellation while a catalog scan is running", () => {
    recovery.catalogBuildActive = true;
    recovery.catalogCancellationRequested = false;
    recovery.cancelCatalogBuild = vi.fn();
    renderRecoveryPage();
    fireEvent.click(screen.getByRole("button", { name: /Continuar/ }));
    fireEvent.click(screen.getByRole("button", { name: "Cancelar varredura" }));
    expect(recovery.cancelCatalogBuild).toHaveBeenCalledOnce();
    recovery.catalogBuildActive = false;
  });

  it("connects the visible scan, catalog and recovery steps to backend operations", async () => {
    recovery.selectedIds.add("candidate-1" as never);
    recovery.extensions.push(".jpg" as never);
    recovery.buildCatalog = vi.fn().mockResolvedValue(true);
    recovery.recover = vi.fn();
    renderRecoveryPage();

    fireEvent.click(screen.getByRole("button", { name: /Continuar/ }));
    expect(screen.getByRole("heading", { name: "Configure a varredura" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Iniciar varredura" }));
    await screen.findByRole("heading", { name: "Arquivos encontrados" });
    expect(recovery.buildCatalog).toHaveBeenCalledOnce();

    fireEvent.click(screen.getByRole("button", { name: /Continuar/ }));
    expect(screen.getByRole("heading", { name: "Recuperar selecionados" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Recuperar selecionados" }));
    expect(recovery.recover).toHaveBeenCalledOnce();

    recovery.selectedIds.clear();
    recovery.extensions.length = 0;
    recovery.buildCatalog = vi.fn();
    recovery.recover = vi.fn();
  });

  it("exposes cancellation while selected-file extraction is active", async () => {
    const cancel = vi.fn();
    const recoveryState = {
      ...recovery, selectedIds: new Set(), outputDirectory: "C:\\Recovered", busy: true,
      advancedOperationKind: "recovery", recoveryCancellationRequested: false,
      recoveryResult: null, cancelAdvancedOperation: cancel,
    } as unknown as RecoveryStepProps["recovery"];
    render(<RecoveryStep recovery={recoveryState} language="pt-BR"
      t={(key, values) => translate("pt-BR", key, values)} onBack={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Cancelar recuperação" }));
    expect(cancel).toHaveBeenCalledOnce();
  });

  it("shows bounded per-file recovery outcomes in a separate overlay", async () => {
    recovery.recoveryResult = {
      selectedCount: 1, candidateCount: 2, recoveredCount: 1, rejectedCount: 1,
      resultsTruncated: false, statusCounts: { recovered: 1, signature_mismatch: 1 },
      results: [
        { name: "photo.jpg", path: "Photos/photo.jpg", status: "recovered", reason: "", bytesWritten: 1024 },
        { name: "broken.jpg", path: "Photos/broken.jpg", status: "signature_mismatch", reason: "Header mismatch", bytesWritten: 0 },
      ],
    };
    renderRecoveryPage();
    fireEvent.click(screen.getByRole("button", { name: "Resultados da recuperação" }));
    const dialog = await screen.findByRole("dialog", { name: "Resultados da recuperação" });
    expect(within(dialog).getByText(/Selecionados: 1; tentativas: 2; recuperados: 1; rejeitados ou com falha: 1/)).toBeTruthy();
    expect(within(dialog).getByText("broken.jpg")).toBeTruthy();
    recovery.recoveryResult = null;
  });

  it("does not allow opening the catalog before it has been built", () => {
    const catalog = recovery.catalog;
    recovery.catalog = null as never;
    renderRecoveryPage();
    recovery.catalog = catalog;
    expect((screen.getByRole("button", { name: "4 Catálogo" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("opens the filter drawer with file type, size and selection controls", async () => {
    renderRecoveryPage();
    goToCatalog();

    const filterTrigger = screen.getByRole("button", { name: "Filtros" });
    expect(filterTrigger.closest("header")).not.toBeNull();
    fireEvent.click(filterTrigger);
    const dialog = await screen.findByRole("dialog", { name: "Filtros" });
    expect(within(dialog).queryByRole("navigation")).toBeNull();
    expect(within(dialog).getAllByText("Tipos de arquivo")).toHaveLength(1);
    expect(within(dialog).getAllByText("Tamanho mínimo")).toHaveLength(1);
    expect(within(dialog).queryByRole("button", { name: "Recuperar selecionados" })).toBeNull();
    expect(screen.getByRole("button", { name: /Varredura/ })).toBeTruthy();

    fireEvent.click(within(dialog).getByRole("button", { name: "Fechar" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Filtros" })).toBeNull());
  });

  it("uses the controlled Belagio selection for all and clear actions", () => {
    const previousAvailable = recovery.availableExtensions;
    const previousSelected = recovery.extensions;
    recovery.availableExtensions = [".jpg", ".png"] as never;
    recovery.extensions = [] as never;
    recovery.setExtensionSelected.mockClear();

    try {
      const view = renderRecoveryPage();
      goToCatalog();
      fireEvent.click(screen.getByRole("button", { name: "Filtros" }));
      fireEvent.click(screen.getByRole("button", { name: /Tipos de arquivo/ }));
      fireEvent.click(screen.getByRole("checkbox", { name: /Todos os tipos/ }));
      expect(recovery.setExtensionSelected).toHaveBeenCalledWith(".jpg", true);
      expect(recovery.setExtensionSelected).toHaveBeenCalledWith(".png", true);

      view.unmount();
      recovery.extensions = [".jpg", ".png"] as never;
      recovery.setExtensionSelected.mockClear();
      renderRecoveryPage();
      goToCatalog();
      fireEvent.click(screen.getByRole("button", { name: "Filtros" }));
      fireEvent.click(screen.getByRole("button", { name: /Tipos de arquivo/ }));
      fireEvent.click(within(screen.getByRole("group", { name: "Tipos de arquivo" }))
        .getByRole("button", { name: /Limpar/ }));
      expect(recovery.setExtensionSelected).toHaveBeenCalledWith(".jpg", false);
      expect(recovery.setExtensionSelected).toHaveBeenCalledWith(".png", false);
    } finally {
      recovery.availableExtensions = previousAvailable;
      recovery.extensions = previousSelected;
    }
  });

  it("keeps the catalog tree mounted once filters open or change", async () => {
    const originalRoots = recovery.catalog.roots;
    const originalAvailableExtensions = recovery.availableExtensions;
    const originalExtensions = recovery.extensions;
    recovery.catalog.roots = [{
      id: "root-folder", name: "Photos", path: "Photos", isDirectory: true,
      sizeBytes: 0, hasChildren: true,
    }] as never;
    recovery.availableExtensions = [".jpg"] as never;
    recovery.extensions = [] as never;
    treeRenderCount.value = 0;

    try {
      const { router } = renderRecoveryPage();
      goToCatalog();
      expect(screen.getByTestId("recovery-tree")).toBeTruthy();
      expect(treeRenderCount.value).toBe(1);

      fireEvent.click(screen.getByRole("button", { name: "Filtros" }));
      fireEvent.click(screen.getByRole("button", { name: /Tipos de arquivo/ }));
      fireEvent.click(screen.getByRole("checkbox", { name: ".jpg" }));
      expect(recovery.setExtensionSelected).toHaveBeenCalledWith(".jpg", true);

      recovery.extensions = [".jpg"] as never;
      await router.navigate("/recovery?filter=changed");
      expect(treeRenderCount.value).toBe(1);
    } finally {
      recovery.catalog.roots = originalRoots;
      recovery.availableExtensions = originalAvailableExtensions;
      recovery.extensions = originalExtensions;
    }
  });

  it("measures filter interactions with a reproducible 100k-item catalog", () => {
    const originalRoots = recovery.catalog.roots;
    const originalAvailableExtensions = recovery.availableExtensions;
    const originalExtensions = recovery.extensions;
    const itemCount = 100_000;
    recovery.catalog.roots = Array.from({ length: itemCount }, (_, index) => ({
      id: `perf-${index}`,
      name: `file-${String(index).padStart(6, "0")}.jpg`,
      path: `fixture/${String(index).padStart(6, "0")}.jpg`,
      isDirectory: false,
      sizeBytes: 1024 + index,
      hasChildren: false,
    })) as never;
    recovery.availableExtensions = [".jpg", ".png", ".pdf"] as never;
    recovery.extensions = [] as never;
    treeRenderCount.value = 0;

    try {
      renderRecoveryPage();
      goToCatalog();
      const openFiltersStarted = performance.now();
      fireEvent.click(screen.getByRole("button", { name: "Filtros" }));
      const filterOpenMs = performance.now() - openFiltersStarted;

      const openTypesStarted = performance.now();
      fireEvent.click(screen.getByRole("button", { name: /Tipos de arquivo/ }));
      const typeMenuOpenMs = performance.now() - openTypesStarted;

      const selectTypeStarted = performance.now();
      fireEvent.click(screen.getByRole("checkbox", { name: ".jpg" }));
      const typeSelectionMs = performance.now() - selectTypeStarted;
      expect(treeRenderCount.value).toBe(1);
      console.info("[catalog-perf]", JSON.stringify({
        fixtureItems: itemCount,
        filterOpenMs: Number(filterOpenMs.toFixed(2)),
        typeMenuOpenMs: Number(typeMenuOpenMs.toFixed(2)),
        typeSelectionMs: Number(typeSelectionMs.toFixed(2)),
        treeRenders: treeRenderCount.value,
        virtualizedRowsLimit: 50,
      }));
    } finally {
      recovery.catalog.roots = originalRoots;
      recovery.availableExtensions = originalAvailableExtensions;
      recovery.extensions = originalExtensions;
    }
  });

  it("keeps the existing catalog visible while a search is pending", () => {
    const originalRoots = recovery.catalog.roots;
    const originalSearchQuery = recovery.searchQuery;
    const originalSearchingCatalog = recovery.searchingCatalog;
    recovery.catalog.roots = [{
      id: "root-folder", name: "Photos", path: "Photos", isDirectory: true,
      sizeBytes: 0, hasChildren: true,
    }] as never;
    recovery.searchQuery = "photo";
    recovery.searchingCatalog = true;

    try {
      renderRecoveryPage();
      goToCatalog();

      expect(screen.getByTestId("recovery-tree")).toBeTruthy();
      expect(screen.getByText("Buscando no catálogo…")).toBeTruthy();
    } finally {
      recovery.catalog.roots = originalRoots;
      recovery.searchQuery = originalSearchQuery;
      recovery.searchingCatalog = originalSearchingCatalog;
    }
  });

  it("keeps the catalog tree mounted when moving to recovery and back", () => {
    const originalRoots = recovery.catalog.roots;
    const originalSelectedIds = recovery.selectedIds;
    recovery.catalog.roots = [{
      id: "root-folder", name: "Photos", path: "Photos", isDirectory: true,
      sizeBytes: 0, hasChildren: true,
    }] as never;
    recovery.selectedIds = new Set(["file-1"]) as never;
    treeRenderCount.value = 0;

    try {
      renderRecoveryPage();
      goToCatalog();
      expect(treeRenderCount.value).toBe(1);

      fireEvent.click(screen.getByRole("button", { name: /Continuar/ }));
      expect(screen.getByRole("heading", { name: "Recuperar selecionados" })).toBeTruthy();
      expect(screen.getByTestId("recovery-tree").closest("[hidden]")).toBeTruthy();

      fireEvent.click(screen.getByRole("button", { name: /Voltar/ }));
      expect(screen.getByTestId("recovery-tree").closest("[hidden]")).toBeNull();
      expect(treeRenderCount.value).toBe(1);
    } finally {
      recovery.catalog.roots = originalRoots;
      recovery.selectedIds = originalSelectedIds;
    }
  });

  it("blocks route changes while an operation is active", async () => {
    const wasBusy = recovery.busy;
    recovery.busy = true;
    try {
      const { router } = renderRecoveryPage();
      await router.navigate("/");
      await waitFor(() => expect(router.state.location.pathname).toBe("/recovery"));
      expect(screen.getByRole("heading", { name: "Selecione uma origem" })).toBeTruthy();
    } finally {
      recovery.busy = wasBusy;
    }
  });

  it("warns before closing during an operation and removes the listener on unmount", () => {
    const wasBusy = recovery.busy;
    recovery.busy = true;
    try {
      const page = renderRecoveryPage();
      const closeAttempt = new Event("beforeunload", { cancelable: true });
      expect(window.dispatchEvent(closeAttempt)).toBe(false);
      expect(closeAttempt.defaultPrevented).toBe(true);

      page.unmount();
      const laterCloseAttempt = new Event("beforeunload", { cancelable: true });
      expect(window.dispatchEvent(laterCloseAttempt)).toBe(true);
      expect(laterCloseAttempt.defaultPrevented).toBe(false);
    } finally {
      recovery.busy = wasBusy;
    }
  });

  it("defaults to the basic level and sends the selected recovery profile", () => {
    renderRecoveryPage();
    goToScan();

    expect((screen.getByRole("radio", { name: /Básico/ }) as HTMLInputElement).checked).toBe(true);
    expect(screen.getByRole("radio", { name: /Intermediário/ })).toBeTruthy();
    expect(screen.getByRole("radio", { name: /Avançado/ })).toBeTruthy();
    fireEvent.click(screen.getByRole("radio", { name: /Avançado/ }));
    fireEvent.click(screen.getByRole("button", { name: "Iniciar varredura" }));

    expect(recovery.buildCatalog).toHaveBeenCalledWith(false, undefined, true, "advanced", false);
  });

  it("requires explicit consent before Advanced searches unknown allocation", async () => {
    renderRecoveryPage();
    goToScan();
    fireEvent.click(screen.getByRole("radio", { name: /Avançado/ }));
    const consent = screen.getByRole("checkbox", { name: /arquivos atuais/ });
    fireEvent.click(consent);
    fireEvent.click(screen.getByRole("button", { name: "Iniciar varredura" }));

    await waitFor(() => expect(recovery.buildCatalog).toHaveBeenCalledWith(
      false, undefined, true, "advanced", true,
    ));
  });

  it("clears unknown-allocation consent when the selected recovery level changes", () => {
    renderRecoveryPage();
    goToScan();
    fireEvent.click(screen.getByRole("radio", { name: /Avançado/ }));
    const consent = screen.getByRole("checkbox", { name: /arquivos atuais/ });
    fireEvent.click(consent);
    fireEvent.click(screen.getByRole("radio", { name: /Intermediário/ }));
    fireEvent.click(screen.getByRole("radio", { name: /Avançado/ }));
    expect((screen.getByRole("checkbox", {
      name: /arquivos atuais/,
    }) as HTMLInputElement).checked).toBe(false);
  });

  it("clears unknown-allocation consent when the selected volume changes", async () => {
    const selectedVolumeId = recovery.selectedVolumeId;
    const { router } = renderRecoveryPage();
    goToScan();
    fireEvent.click(screen.getByRole("radio", { name: /Avançado/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /arquivos atuais/ }));
    recovery.selectedVolumeId = "different-volume" as never;
    await router.navigate("/recovery?volume=changed");
    await waitFor(() => expect((screen.getByRole("checkbox", {
      name: /arquivos atuais/,
    }) as HTMLInputElement).checked).toBe(false));
    recovery.selectedVolumeId = selectedVolumeId;
  });

  it("shows JPEG ambiguity, resource counts and integrity limits from the backend summary", () => {
    recovery.catalog.contentCarving.jpegFragmentReconstruction = {
      enabled: true,
      status: "complete",
      classification: "ambiguous",
      stopReason: "ambiguous",
      scopeComplete: true,
      signatureDiscoveryComplete: true,
      eligibleSignatures: 2,
      signaturesExamined: 2,
      unexaminedSignatures: 0,
      twoExtentHypotheses: 1,
      threeExtentHypotheses: 2,
      unsupportedCandidates: 0,
      structuralHypotheses: 2,
      catalogCandidatesAdded: 0,
      bytesRead: 8192,
      readOperations: 12,
      candidateWorkUnits: 20,
      elapsedSeconds: 0.5,
      retainedBytesEstimate: 1024,
      retainedMemoryDefinition: "retained estimate, not RSS",
      integrity: "unknown",
      historicalAttribution: "unknown",
      limits: { candidateWorkUnits: 256 },
      thumbnailOutcomes: [],
    };
    renderRecoveryPage();
    goToCatalog();
    fireEvent.click(screen.getByRole("button", { name: "Detalhes da auditoria do disco" }));
    expect(screen.getByRole("heading", { name: "Resumo da reconstrução JPEG" })).toBeTruthy();
    expect(within(screen.getByRole("region", { name: "Resumo da reconstrução JPEG" }))
      .getByRole("status").textContent).toContain("ambiguous");
    expect(within(screen.getByRole("region", { name: "Resumo da reconstrução JPEG" }))
      .getByRole("status").textContent).toContain("0 candidatos de modo não suportado");
    expect(screen.getByText(/não comprova a identidade histórica/i)).toBeTruthy();
  });

  it("renders older JPEG summaries without thumbnail outcomes", () => {
    recovery.catalog.contentCarving.jpegFragmentReconstruction = {
      enabled: true,
      status: "complete",
      classification: "no_hypothesis",
      stopReason: "search_exhausted",
      scopeComplete: true,
      signatureDiscoveryComplete: true,
      eligibleSignatures: 0,
      signaturesExamined: 0,
      unexaminedSignatures: 0,
      twoExtentHypotheses: 0,
      threeExtentHypotheses: 0,
      unsupportedCandidates: 0,
      structuralHypotheses: 0,
      catalogCandidatesAdded: 0,
      bytesRead: 0,
      readOperations: 0,
      candidateWorkUnits: 0,
      elapsedSeconds: 0,
      retainedBytesEstimate: 0,
      retainedMemoryDefinition: "legacy summary",
      integrity: "unknown",
      historicalAttribution: "unknown",
      limits: {},
    };
    renderRecoveryPage();
    goToCatalog();
    fireEvent.click(screen.getByRole("button", { name: "Detalhes da auditoria do disco" }));

    const status = within(screen.getByRole("region", { name: "Resumo da reconstrução JPEG" }))
      .getByRole("status");
    expect(status.textContent).toContain("no_hypothesis");
    expect(status.textContent).toContain("— miniatura(s) EXIF");
  });

  it("does not expose partial PNG recovery controls or results", () => {
    renderRecoveryPage();
    goToScan();
    expect(screen.queryByRole("checkbox", { name: /recortes parciais.*PNG/i })).toBeNull();
    goToCatalog();
    expect(screen.queryByRole("heading", { name: /parcial.*PNG/i })).toBeNull();
  });

  it("requires explicit unknown-allocation consent before expanded discovery", () => {
    recovery.runExpandedDiscovery = vi.fn();
    recovery.advancedOperationKind = "discovery";
    renderRecoveryPage();
    goToCatalog();
    fireEvent.click(screen.getByText("Descoberta física expandida"));
    expect(screen.getByText(/descoberta expandida está em execução/).getAttribute("role")).toBe("status");
    const run = screen.getByRole("button", { name: "Executar descoberta limitada" });
    expect((run as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox", {
      name: /Autorizo a busca limitada de dados desconhecidos neste volume/,
    }));
    fireEvent.click(run);
    expect(recovery.runExpandedDiscovery).toHaveBeenCalledWith(true);
    recovery.advancedOperationKind = "";
  });

  it("keeps an incomplete expanded search and its candidates explicitly uncertain", () => {
    recovery.expandedDiscoveryResult = {
      status: "stopped", stopReason: "candidate_budget", sourceIdentity: "synthetic-source",
      volumeStart: 4096, volumeEnd: 8192, allocationEvidence: "unavailable_or_invalid",
      tiers: { unknown_allocation: {
        eligibleBytes: 100, scannedBytes: 10, pendingBytes: 90, stopReason: "candidate_budget",
      } },
      candidates: [{ offset: 4100, extension: ".png", sizeBytes: 32, sha256: "a".repeat(64),
        allocationStatuses: ["unknown_allocation"], structuralStatus: "format_structure_valid",
        historicalAttribution: "unverified" }],
      sourceReadBytes: 20, requestedSourceBytes: 20, sourceReadOperations: 2,
      uniqueSourceBytes: 20, scanBytes: 10, candidateValidationBytes: 32,
      peakCandidateBufferBytes: 32, pendingRangeBytes: 90, elapsedSeconds: 0.1,
    };
    renderRecoveryPage();
    goToCatalog();
    fireEvent.click(screen.getByText("Descoberta física expandida"));
    expect(screen.getByText("Evidências adicionais")).toBeTruthy();
    expect(screen.getAllByText(/Interrompida por limite de recursos/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/não comprova exclusão, origem histórica ou integridade original/)).toBeTruthy();
    expect(screen.getByText("Detalhes técnicos").closest("details")?.open).toBe(false);
    fireEvent.click(screen.getByText("Detalhes técnicos"));
    expect(screen.getByText("synthetic-source")).toBeTruthy();
    recovery.expandedDiscoveryResult = null;
  });

  it("shows partial export as uncertain and distinct from complete recovery", () => {
    recovery.selectedIds = new Set(["selected-file"]);
    recovery.advancedOperationKind = "partial";
    recovery.partialExportResult = {
      status: "partial_exported", availableBytes: 4096, unavailableBytes: 4096,
      stopReason: "partial_content_with_unavailable_ranges", outputPath: "C:\\safe\\file.partial.zip",
      reason: "", declaredSizeBytes: 8192, uncertainBytes: 4096, missingIntervals: [],
      requestedSourceBytes: 4096, returnedSourceBytes: 4096, uniquePhysicalCoverageBytes: 4096,
      readOperations: 2, retainedBytesEstimate: 128, outputBytes: 8192, elapsedSeconds: 0.01,
      completeOriginal: false, originalIntegrity: "unknown",
    };
    renderRecoveryPage();
    fireEvent.click(screen.getByRole("button", { name: "5 Recuperação" }));
    expect(screen.getByText(/Lendo as extensões selecionadas/).getAttribute("role")).toBe("status");
    expect(screen.getByText(/A origem histórica dos bytes legíveis é incerta/)).toBeTruthy();
    expect(screen.getByText(/4.096 bytes legíveis; 4.096 indisponíveis/)).toBeTruthy();
    recovery.selectedIds = new Set();
    recovery.partialExportResult = null;
    recovery.advancedOperationKind = "";
  });

  it("keeps audit results out of Found Files until the report overlay is opened and restores trigger focus", async () => {
    renderRecoveryPage();
    goToCatalog();

    const foundFiles = screen.getByRole("heading", { name: "Arquivos encontrados" }).parentElement;
    expect(foundFiles).toBeTruthy();
    expect(within(foundFiles!).queryByText(/A auditoria do disco inteiro é inconclusiva/)).toBeNull();
    expect(within(foundFiles!).queryByText(/Registros órfãos por status de alocação/)).toBeNull();
    expect(within(foundFiles!).queryByText(/O carving encontrou/)).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();

    const trigger = screen.getByRole("button", { name: "Detalhes da auditoria do disco" });
    fireEvent.click(trigger);
    const dialog = await screen.findByRole("dialog", { name: "Detalhes da auditoria do disco" });
    expect(within(dialog).getByText(/A auditoria do disco inteiro é inconclusiva/)).toBeTruthy();
    expect(within(dialog).getByText(/Registros órfãos por status de alocação/)).toBeTruthy();
    expect(within(dialog).getByText(/O carving encontrou/)).toBeTruthy();
    expect(within(dialog).queryByText(/faixas elegíveis/)).toBeNull();
    expect(within(dialog).getByText(/Janela de alocação desconhecida 3–3: janela examinada parcialmente \(512 de 1\.024 bytes nesta janela\); 512 de 1\.024 bytes autorizados examinados \(orçamento de varredura: 1\.024\); restam 7 janela\(s\)/)).toBeTruthy();
    expect(within(dialog).queryByText(/faixas elegíveis/)).toBeNull();
    expect(within(dialog).getByText(/\.jpg: 0 candidato\(s\) encontrado\(s\), 12 candidato\(s\) examinado\(s\)/)).toBeTruthy();
    expect(within(dialog).getByText(/Limites atingidos neste formato: leitura de candidatos/)).toBeTruthy();
    expect(within(dialog).getByRole("heading", { name: "Resumo da reconstrução PNG" })).toBeTruthy();
    expect(within(dialog).getByText(/Assinaturas examinadas: 2\/2/)).toBeTruthy();
    expect(within(dialog).getByText(/validação estrutural não comprova/)).toBeTruthy();
    expect(within(dialog).getByRole("heading", { name: "Reconstrução do conteúdo IDAT PNG" })).toBeTruthy();
    expect(within(dialog).getByText(/Busca unique_structural_hypothesis_in_scope; 1 hipóteses estruturais/)).toBeTruthy();
    expect(within(dialog).getByText(/continua sem confirmação de que seja o arquivo original/)).toBeTruthy();
    expect(within(dialog).getByText(/Candidatos encontrados por carving de baixa confiança/)).toBeTruthy();
    expect(within(dialog).getByRole("heading", { name: "Recuperação pela Lixeira do Windows" })).toBeTruthy();
    expect(within(dialog).getByText(/1 atalho\(s\) de recuperação adicionado/)).toBeTruthy();
    expect(within(dialog).getByRole("heading", { name: "Evidências do diário USN do NTFS" })).toBeTruthy();
    expect(within(dialog).getByText(/1 eventos de exclusão/)).toBeTruthy();
    expect(within(dialog).getByRole("heading", { name: "Evidências estruturais do $LogFile NTFS" })).toBeTruthy();
    expect(within(dialog).getByText(/0x0000000000010008/)).toBeTruthy();
    expect(within(dialog).getByText(/não recupera conteúdo de arquivos/)).toBeTruthy();
    expect(within(dialog).getByRole("heading", { name: "Bitmap não observado; os dados podem ser atuais" })).toBeTruthy();
    expect(within(dialog).getAllByText(/lê até 16\.777\.216 bytes de candidatos por formato e 50\.331\.648 no total/)).toHaveLength(2);

    fireEvent.click(within(dialog).getByRole("button", { name: "Fechar" }));
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("labels reused read coverage as a historical snapshot", async () => {
    const diskValidation = recovery.catalog.diskValidation;
    Object.assign(diskValidation, {
      coverageStatus: "cached_snapshot",
      evidenceFreshness: "cached_snapshot",
      evidenceScannedAt: "2026-11-23T12:00:00+00:00",
    });
    renderRecoveryPage();
    goToCatalog();

    fireEvent.click(screen.getByRole("button", { name: "Detalhes da auditoria do disco" }));
    const dialog = await screen.findByRole("dialog", { name: "Detalhes da auditoria do disco" });
    expect(within(dialog).getByText(/A cobertura de leitura é um registro histórico de 2026-11-23/))
      .toBeTruthy();
    expect(within(dialog).queryByText(/A auditoria do disco inteiro é inconclusiva/)).toBeNull();
    Object.assign(diskValidation, {
      coverageStatus: "complete",
      evidenceFreshness: "fresh",
      evidenceScannedAt: undefined,
    });
  });
});
