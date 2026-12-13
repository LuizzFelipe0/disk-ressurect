import React from "react";
import { Button, Card, spacing } from "belagio-styles-lib";
import type { SiteLanguage } from "belagio-styles-lib";
import styled from "styled-components";
import type { ExpandedDiscoveryResult } from "../../types/recovery";
import { translate, type TranslationKey } from "../../i18n/translations";
import { brandColors } from "../../brandColors";

interface Props {
  language: SiteLanguage;
  result: ExpandedDiscoveryResult | null;
  busy: boolean;
  attempted: boolean;
  running: boolean;
  onRun: (authorized: boolean) => void;
  onCancel: () => void;
}

type TierValues = Record<string, number | string | boolean>;

export interface TierCoverage {
  selectedBytes: number;
  examinedBytes: number;
  pendingSelectedBytes: number;
  deferredBytes: number;
  potentialBytes: number;
  consistent: boolean;
}

const allocationLabels: Record<string, TranslationKey> = {
  trusted_free: "discoveryAllocationTrustedFree",
  bitmap_unobserved: "discoveryAllocationBitmapUnobserved",
  possibly_reused: "discoveryAllocationPossiblyReused",
  unknown_allocation: "discoveryAllocationUnknown",
  currently_allocated: "discoveryAllocationCurrentlyAllocated",
};

const stopReasonLabels: Record<string, TranslationKey> = {
  scope_complete: "discoveryStopComplete",
  no_eligible_ranges: "discoveryStopNoRanges",
  time_budget: "discoveryStopLimit",
  scan_budget: "discoveryStopLimit",
  candidate_budget: "discoveryStopLimit",
  range_budget: "discoveryStopLimit",
  source_read_budget: "discoveryStopLimit",
  read_operation_budget: "discoveryStopLimit",
  read_error: "discoveryStopError",
  source_identity_changed: "discoveryStopSafety",
  source_identity_error: "discoveryStopSafety",
  source_identity_unverified: "discoveryStopSafety",
  cancelled: "discoveryStopCancelled",
  disabled: "discoveryStopUnknown",
};

const tierOrder = [
  "trusted_free", "bitmap_unobserved", "possibly_reused", "unknown_allocation",
  "currently_allocated",
];

function validCount(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? value
    : null;
}

export function getTierCoverage(tier: TierValues, maxBytes = Number.POSITIVE_INFINITY): TierCoverage {
  const selectedBytes = validCount(tier.eligibleBytes);
  const examinedBytes = validCount(tier.scannedBytes);
  const pendingBytes = validCount(tier.pendingBytes);
  if (selectedBytes === null || examinedBytes === null || pendingBytes === null) {
    return {
      selectedBytes: selectedBytes ?? 0,
      examinedBytes: examinedBytes ?? 0,
      pendingSelectedBytes: 0,
      deferredBytes: 0,
      potentialBytes: 0,
      consistent: false,
    };
  }

  const pendingSelectedBytes = selectedBytes - examinedBytes;
  const deferredBytes = pendingBytes - pendingSelectedBytes;
  if (pendingSelectedBytes < 0 || deferredBytes < 0 || selectedBytes + deferredBytes > maxBytes) {
    return {
      selectedBytes,
      examinedBytes,
      pendingSelectedBytes: 0,
      deferredBytes: 0,
      potentialBytes: 0,
      consistent: false,
    };
  }
  return {
    selectedBytes,
    examinedBytes,
    pendingSelectedBytes,
    deferredBytes,
    potentialBytes: selectedBytes + deferredBytes,
    consistent: true,
  };
}

export function formatBinaryBytes(bytes: number, language: SiteLanguage): string {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  if (!Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${new Intl.NumberFormat(language, { maximumFractionDigits: 0 }).format(bytes)} B`;
  const power = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  const amount = bytes / (1024 ** power);
  return `${new Intl.NumberFormat(language, { maximumFractionDigits: 1 }).format(amount)} ${units[power]}`;
}

function metric(value: number, language: SiteLanguage): string {
  return formatBinaryBytes(value, language);
}

function translatedReason(reason: string, language: SiteLanguage): string {
  const key = stopReasonLabels[reason];
  return translate(language, key ?? "discoveryStopUnknown");
}

function tierLabel(tier: string, language: SiteLanguage): string {
  const key = allocationLabels[tier];
  return translate(language, key ?? "discoveryAllocationOther");
}

const DiscoveryDetails = styled.details`
  > summary {
    cursor: pointer;
    list-style: none;
    padding: ${spacing[3]};
    border-radius: 4px;
    &:focus-visible { outline: 2px solid ${brandColors.revive}; outline-offset: 2px; }
    &::-webkit-details-marker { display: none; }
  }
`;

const DiscoveryTitle = styled.div`
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: ${spacing[2]};
  color: ${brandColors.ink};
  font-size: 15px;
  font-weight: 700;
`;

const SecondaryLabel = styled.span`
  flex: 0 0 auto;
  padding: 3px 7px;
  border-radius: 12px;
  background: ${brandColors.infoSurface};
  color: ${brandColors.textSecondary};
  font-size: 10px;
  font-weight: 600;
`;

const SummaryText = styled.p`
  margin: ${spacing[2]} 0 0;
  color: ${brandColors.textSecondary};
  font-size: 12px;
  line-height: 1.5;
`;

const DiscoveryBody = styled.div`
  display: grid;
  gap: ${spacing[3]};
  padding: 0 ${spacing[3]} ${spacing[3]};
  color: ${brandColors.textSecondary};
  font-size: 12px;
  line-height: 1.5;
  p { margin: 0; }
`;

const Notice = styled.p`
  padding: ${spacing[2]} ${spacing[3]};
  border-left: 3px solid ${brandColors.warning};
  background: ${brandColors.warningSurface};
`;

const Consent = styled.label`
  display: flex;
  align-items: flex-start;
  gap: ${spacing[2]};
  input { flex: 0 0 auto; margin-top: 3px; accent-color: ${brandColors.revive}; }
`;

const ActionRow = styled.div`
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: ${spacing[2]};
`;

const ResultSection = styled.section`
  display: grid;
  gap: ${spacing[3]};
  padding-top: ${spacing[3]};
  border-top: 1px solid ${brandColors.border};
  h3 { margin: 0; color: ${brandColors.ink}; font-size: 14px; }
`;

const ResultMetrics = styled.dl`
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
  gap: ${spacing[2]};
  margin: 0;
`;

const MetricCard = styled.div`
  min-width: 0;
  padding: ${spacing[2]} ${spacing[3]};
  border: 1px solid ${brandColors.border};
  border-radius: 4px;
  background: ${brandColors.surface};
  dt { color: ${brandColors.textTertiary}; font-size: 10px; }
  dd { margin: 3px 0 0; color: ${brandColors.ink}; font-size: 14px; font-weight: 650; overflow-wrap: anywhere; }
`;

const TierList = styled.ul`
  display: grid;
  gap: ${spacing[2]};
  margin: 0;
  padding: 0;
  list-style: none;
`;

const TierCard = styled.li`
  padding: ${spacing[2]} ${spacing[3]};
  border: 1px solid ${brandColors.border};
  border-radius: 4px;
  h4 { margin: 0 0 ${spacing[2]}; color: ${brandColors.ink}; font-size: 12px; }
  dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(125px, 1fr)); gap: ${spacing[2]}; margin: 0; }
  dt { color: ${brandColors.textTertiary}; font-size: 10px; }
  dd { margin: 2px 0 0; overflow-wrap: anywhere; }
`;

const CandidateList = styled.ul`
  display: grid;
  gap: ${spacing[1]};
  margin: 0;
  padding-left: 20px;
  li { overflow-wrap: anywhere; }
`;

const TechnicalDetails = styled.details`
  padding-top: ${spacing[2]};
  border-top: 1px solid ${brandColors.border};
  summary { cursor: pointer; color: ${brandColors.textSecondary}; }
  summary:focus-visible { outline: 2px solid ${brandColors.revive}; outline-offset: 2px; }
  dl { display: grid; grid-template-columns: minmax(150px, 1fr) 2fr; gap: 4px 12px; overflow-wrap: anywhere; }
  dt { color: ${brandColors.textTertiary}; }
  dd { margin: 0; }
`;

const RawTechnicalValue = styled.code`
  font-size: 10px;
  overflow-wrap: anywhere;
`;

const EmptyEvidence = styled.p`
  color: ${brandColors.textTertiary};
`;

export const ExpandedPhysicalDiscoveryPanel: React.FC<Props> = ({
  language, result, busy, attempted, running, onRun, onCancel,
}) => {
  const [authorized, setAuthorized] = React.useState(false);
  React.useEffect(() => setAuthorized(false), [attempted]);
  const t = (key: TranslationKey, values?: Record<string, string | number>) => translate(language, key, values);
  const disabledReason = running || busy
    ? t("discoveryDisabledRunning")
    : !authorized
      ? t("discoveryDisabledConsent")
      : attempted
        ? t("discoveryDisabledUsed")
        : "";

  return (
    <Card size="sm" variant="flat">
      <DiscoveryDetails>
        <summary>
          <DiscoveryTitle>
            <span>{t("advancedDiscoveryTitle")}</span>
            <SecondaryLabel>{t("advancedDiscoveryEvidenceOnly")}</SecondaryLabel>
          </DiscoveryTitle>
          <SummaryText>{t("advancedDiscoveryDescription")}</SummaryText>
        </summary>
        <DiscoveryBody>
          <Notice>{t("advancedDiscoveryWarning")}</Notice>
          <Consent>
            <input type="checkbox" checked={authorized} disabled={busy}
              onChange={(event) => setAuthorized(event.target.checked)} />
            <span>{t("authorizeUnknownAllocation")}</span>
          </Consent>
          <ActionRow>
            <Button className="brand-button--ghost" variant="ghost" size="md"
              disabled={busy || !authorized || attempted}
              onClick={() => onRun(authorized)}>
              {t("runExpandedDiscovery")}
            </Button>
            {running && <Button className="brand-button--ghost" variant="ghost" size="md"
              onClick={onCancel}>{t("cancelAdvanced")}</Button>}
          </ActionRow>
          {disabledReason && !running && <p>{disabledReason}</p>}
          {running && <p role="status">{t("advancedDiscoveryRunning")}</p>}
          {result && <DiscoveryResultView result={result} language={language} />}
        </DiscoveryBody>
      </DiscoveryDetails>
    </Card>
  );
};

const DiscoveryResultView: React.FC<{ result: ExpandedDiscoveryResult; language: SiteLanguage }> = ({
  result, language,
}) => {
  const t = (key: TranslationKey, values?: Record<string, string | number>) => translate(language, key, values);
  const volumeBytes = result.volumeEnd - result.volumeStart;
  const displayedTiers = tierOrder
    .filter((key) => Object.prototype.hasOwnProperty.call(result.tiers, key))
    .map((key) => [key, result.tiers[key]] as const);
  const visibleTiers = displayedTiers.filter(([key, values]) => {
    const coverage = getTierCoverage(values, volumeBytes);
    return !coverage.consistent || coverage.potentialBytes > 0 || Number(values.candidateCount ?? 0) > 0
      || (values.stopReason !== "no_eligible_ranges" && values.stopReason !== "not_started");
  });
  const extraTiers = Object.entries(result.tiers)
    .filter(([key]) => !tierOrder.includes(key))
    .sort(([left], [right]) => left.localeCompare(right));

  return (
    <ResultSection aria-live="polite" aria-labelledby="expanded-discovery-result-heading">
      <h3 id="expanded-discovery-result-heading">{t("advancedDiscoveryResultHeading")}</h3>
      <Notice>{t(result.status === "complete" ? "discoveryStateComplete" : "discoveryStateStopped")}: {translatedReason(result.stopReason, language)}</Notice>
      <ResultMetrics>
        <MetricCard><dt>{t("discoveryVolumeScope")}</dt><dd>{metric(volumeBytes, language)}</dd></MetricCard>
        <MetricCard><dt>{t("discoveryCandidatesFound")}</dt><dd>{result.candidates.length.toLocaleString(language)}</dd></MetricCard>
        <MetricCard><dt>{t("discoveryRangeScanWork")}</dt><dd>{metric(result.scanBytes, language)}</dd></MetricCard>
        <MetricCard><dt>{t("discoveryUniqueBytesRead")}</dt><dd>{metric(result.uniqueSourceBytes, language)}</dd></MetricCard>
        <MetricCard><dt>{t("discoverySourceReadTraffic")}</dt><dd>{metric(result.sourceReadBytes, language)}</dd></MetricCard>
        <MetricCard><dt>{t("discoveryElapsed")}</dt><dd>{t("discoverySeconds", { seconds: result.elapsedSeconds.toFixed(2) })}</dd></MetricCard>
      </ResultMetrics>
      {result.candidates.length > 0 ? <>
        <p>{t("advancedCandidateWarning")}</p>
        <CandidateList>{result.candidates.map((candidate) => <li key={`${candidate.offset}:${candidate.sha256}`}>
          {candidate.extension} · {metric(candidate.sizeBytes, language)} · {t("discoveryStructuralMatch")} · {t("discoveryAttributionUnknown")}
          {candidate.allocationStatuses.length > 0 && <span> · {candidate.allocationStatuses.map((status) => tierLabel(status, language)).join(", ")}</span>}
        </li>)}</CandidateList>
      </> : <EmptyEvidence>{t(result.scanBytes > 0
        ? "discoveryNoCandidates" : "discoveryNoRangesExamined")}</EmptyEvidence>}
      <p>{t("discoveryCategoriesMayOverlap")}</p>
      <TierList>
        {visibleTiers.map(([key, values]) => <TierCoverageCard key={key} tier={key} values={values} language={language} volumeBytes={volumeBytes} />)}
        {extraTiers.map(([key, values]) => <TierCoverageCard key={key} tier={key} values={values} language={language} volumeBytes={volumeBytes} />)}
      </TierList>
      <TechnicalDetails>
        <summary>{t("discoveryTechnicalDetails")}</summary>
        <p>{t("discoveryCategoriesMayOverlap")}</p>
        <dl>
          <dt>{t("discoveryAllocationEvidence")}</dt><dd>{t(result.allocationEvidence === "complete_valid"
            ? "discoveryBitmapValid" : "discoveryBitmapUnavailable")}</dd>
          <dt>{t("discoveryRequestedReadBytes")}</dt><dd>{metric(result.requestedSourceBytes, language)}</dd>
          <dt>{t("discoveryReturnedReadBytes")}</dt><dd>{metric(result.sourceReadBytes, language)}</dd>
          <dt>{t("discoveryReadOperations")}</dt><dd>{result.sourceReadOperations.toLocaleString(language)}</dd>
          {typeof result.scanElapsedSeconds === "number" && <>
            <dt>{t("discoveryScanElapsed")}</dt><dd>{t("discoverySeconds", { seconds: result.scanElapsedSeconds.toFixed(2) })}</dd>
            <dt>{t("discoveryPreparationElapsed")}</dt><dd>{t("discoverySeconds", { seconds: (result.preparationElapsedSeconds ?? 0).toFixed(2) })}</dd>
          </>}
          <dt>{t("discoveryCandidateValidationBytes")}</dt><dd>{metric(result.candidateValidationBytes, language)}</dd>
          <dt>{t("discoveryCandidateBufferEstimate")}</dt><dd>{metric(result.peakCandidateBufferBytes, language)}</dd>
          <dt>{t("discoveryPendingCategoryWork")}</dt><dd>{metric(result.pendingRangeBytes, language)}</dd>
          <dt>{t("discoverySourceIdentity")}</dt><dd><RawTechnicalValue>{result.sourceIdentity}</RawTechnicalValue></dd>
          <dt>{t("discoveryVolumeOffsets")}</dt><dd><RawTechnicalValue>{result.volumeStart}–{result.volumeEnd}</RawTechnicalValue></dd>
          <dt>{t("discoveryStopCode")}</dt><dd><RawTechnicalValue>{result.stopReason}</RawTechnicalValue></dd>
          {displayedTiers.map(([key, values]) => <React.Fragment key={`technical-${key}`}>
            <dt>{t("discoveryTierCode")}</dt><dd><RawTechnicalValue>{key}</RawTechnicalValue></dd>
            <dt>{t("discoveryTierStopCode")}</dt><dd><RawTechnicalValue>{String(values.stopReason ?? "unknown")}</RawTechnicalValue></dd>
            <dt>{t("discoveryTierRangeTruncated")}</dt><dd>{t(values.rangeTruncated ? "discoveryYes" : "discoveryNo")}</dd>
          </React.Fragment>)}
        </dl>
      </TechnicalDetails>
    </ResultSection>
  );
};

const TierCoverageCard: React.FC<{ tier: string; values: TierValues; language: SiteLanguage; volumeBytes: number }> = ({
  tier, values, language, volumeBytes,
}) => {
  const t = (key: TranslationKey) => translate(language, key);
  const coverage = getTierCoverage(values, volumeBytes);
  return <TierCard>
    <h4>{tierLabel(tier, language)}</h4>
    {coverage.consistent ? <dl>
      <div><dt>{t("discoveryPotentialRangeScope")}</dt><dd>{metric(coverage.potentialBytes, language)}</dd></div>
      <div><dt>{t("discoverySelectedScope")}</dt><dd>{metric(coverage.selectedBytes, language)}</dd></div>
      <div><dt>{t("discoveryExaminedCoverage")}</dt><dd>{metric(coverage.examinedBytes, language)}</dd></div>
      <div><dt>{t("discoveryPendingSelectedScope")}</dt><dd>{metric(coverage.pendingSelectedBytes, language)}</dd></div>
      <div><dt>{t("discoveryDeferredByRangeCap")}</dt><dd>{metric(coverage.deferredBytes, language)}</dd></div>
    </dl> : <p role="alert">{t("discoveryMetricInconsistent")}</p>}
    <p>{translatedReason(String(values.stopReason ?? "unknown"), language)}</p>
  </TierCard>;
};
