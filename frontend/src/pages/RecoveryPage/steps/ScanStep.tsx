import React from "react";
import { Button, Card } from "belagio-styles-lib";
import type { RecoveryLevel } from "../../../types/recovery";
import { sanitizeDisplayText } from "../../../utils/sanitizeDisplayText";
import type { RecoveryStepProps } from "./types";
import {
  Eyebrow, PageIntro, RecoveryLevelOption, RecoveryLevelOptions, StepActions,
} from "../style";

interface ScanStepProps extends RecoveryStepProps {
  recoveryLevel: RecoveryLevel;
  setRecoveryLevel: (value: RecoveryLevel) => void;
  onBack: () => void;
  onStart: () => void;
}

export const ScanStep: React.FC<ScanStepProps> = ({
  recovery, t, recoveryLevel, setRecoveryLevel, onBack, onStart,
}) => {
  const sourceName = recovery.disks.find((disk) =>
    String(disk.number) === recovery.selectedDiskNumber)?.displayName ?? "";
  const volumeName = recovery.volumes.find((volume) => volume.id === recovery.selectedVolumeId)?.name;
  const levels = [
    { value: "basic", title: t("recoveryLevelBasic"), description: t("recoveryLevelBasicDescription") },
    { value: "intermediate", title: t("recoveryLevelIntermediate"), description: t("recoveryLevelIntermediateDescription") },
    { value: "advanced", title: t("recoveryLevelAdvanced"), description: t("recoveryLevelAdvancedDescription") },
  ] as const;

  return <>
    <PageIntro><Eyebrow>{t("scanStep")}</Eyebrow><h1>{t("configureScanHeading")}</h1>
      <p>{t("configureScanDescription")}</p></PageIntro>
    <Card size="sm" variant="flat">
      <p>{sanitizeDisplayText(sourceName)}{volumeName && <> · <span>{sanitizeDisplayText(volumeName)}</span></>}</p>
      <RecoveryLevelOptions aria-label={t("recoveryLevelLabel")}>
        <legend>{t("recoveryLevelLabel")}</legend>
        {levels.map((level) => (
          <RecoveryLevelOption key={level.value} $selected={recoveryLevel === level.value}>
            <input type="radio" name="recovery-level" value={level.value} checked={recoveryLevel === level.value}
              disabled={recovery.busy} onChange={() => setRecoveryLevel(level.value)} />
            <div><strong>{level.title}</strong><span>{level.description}</span></div>
          </RecoveryLevelOption>
        ))}
      </RecoveryLevelOptions>
    </Card>
    <StepActions>
      <Button className="brand-button--ghost" variant="ghost" size="md" disabled={recovery.busy}
        onClick={onBack}>← {t("back")}</Button>
      {recovery.catalogBuildActive && <Button className="brand-button--ghost" variant="ghost" size="md"
        disabled={recovery.catalogCancellationRequested}
        onClick={() => void recovery.cancelCatalogBuild()}>
        {t(recovery.catalogCancellationRequested ? "cancelRequested" : "cancelScan")}</Button>}
      <Button className="brand-button--primary" variant="primary" size="md" disabled={recovery.busy}
        onClick={onStart}>{recovery.busy ? t("scanInProgress") : t("startScan")}</Button>
    </StepActions>
  </>;
};
