import React from "react";
import { Button, Card, FormField, InfoButton, Input } from "belagio-styles-lib";
import type { RecoveryStepProps } from "./types";
import { DestinationInput, DestinationRow, Eyebrow, PageIntro, StepActions } from "../style";

interface RecoveryStageProps extends RecoveryStepProps {
  onBack: () => void;
}

export const RecoveryStep: React.FC<RecoveryStageProps> = ({ recovery, language, t, onBack }) => <>
  <PageIntro><Eyebrow>{t("recoveryStep")}</Eyebrow><h1>{t("recoverSelected")}</h1>
    <p>{t("chooseDestinationDescription")}</p></PageIntro>
  <Card size="sm" variant="flat">
    <div><strong>{t("selectedItems")}: {recovery.selectedIds.size}</strong></div>
    {recovery.recoveryResult?.cancelled && <p role="status">{t("recoveryCancelled")}</p>}
    <DestinationRow>
      <DestinationInput><FormField label={t("saveFiles")}><Input type="text" aria-label={t("saveFiles")}
        value={recovery.outputDirectory} disabled={recovery.busy} placeholder={t("chooseFolderPlaceholder")}
        onChange={recovery.setOutputDirectory} /></FormField></DestinationInput>
      <Button className="brand-button--ghost" variant="ghost" size="md" disabled={recovery.busy}
        onClick={() => void recovery.chooseOutputDirectory()}>{t("chooseFolder")}</Button>
      <InfoButton description={t("physicalDestinationNotice")} label={t("moreInfo")} />
    </DestinationRow>
    <Button className="brand-button--ghost" variant="ghost" size="md"
      disabled={recovery.busy || recovery.selectedIds.size !== 1 || !recovery.outputDirectory.trim()}
      onClick={() => void recovery.exportPartial()}>{t("partialExport")}</Button>
    {recovery.advancedOperationKind === "partial" && <p role="status">{t("partialExportRunning")}</p>}
    {recovery.advancedOperationKind === "partial" && <Button className="brand-button--ghost"
      variant="ghost" size="md" onClick={() => void recovery.cancelAdvancedOperation()}>
      {t("cancelAdvanced")}</Button>}
    {recovery.advancedOperationKind === "recovery" && <>
      {recovery.recoveryCancellationRequested && <p role="status">{t("cancelRequested")}</p>}
      <Button className="brand-button--ghost" variant="ghost" size="md"
        disabled={recovery.recoveryCancellationRequested}
        onClick={() => void recovery.cancelAdvancedOperation()}>
        {t(recovery.recoveryCancellationRequested ? "cancelRequested" : "cancelRecovery")}</Button>
    </>}
    {recovery.partialExportResult && <div aria-live="polite">
      <p>{t("partialResultSummary", {
        status: recovery.partialExportResult.status,
        available: recovery.partialExportResult.availableBytes.toLocaleString(),
        unavailable: recovery.partialExportResult.unavailableBytes.toLocaleString(),
        stop: recovery.partialExportResult.stopReason,
      })}</p>
      <p>{t("partialIntegrityNotice")}</p>
      {recovery.partialExportResult.outputPath && <p>{recovery.partialExportResult.outputPath}</p>}
      <ul>{recovery.partialExportResult.missingIntervals.map((interval, index) => <li key={`${interval.logicalStart}:${index}`}>
        {t("missingInterval", {
          start: interval.logicalStart.toLocaleString(language),
          end: (interval.logicalStart + interval.length).toLocaleString(language),
          reason: interval.reason,
        })}
      </li>)}</ul>
    </div>}
  </Card>
  <StepActions>
    <Button className="brand-button--ghost" variant="ghost" size="md" disabled={recovery.busy}
      onClick={onBack}>← {t("back")}</Button>
    <Button className="brand-button--success" variant="success" size="md"
      disabled={recovery.busy || !recovery.outputDirectory.trim()
        || (recovery.selectedIds.size > 0 && !recovery.extensions.length)
        || !recovery.selectedIds.size}
      onClick={() => void recovery.recover()}>{recovery.busy ? t("recovering") : t("recoverSelected")}</Button>
  </StepActions>
</>;
