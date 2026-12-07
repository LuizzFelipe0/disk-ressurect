import { useEffect, useState } from "react";
import type { WorkflowStep } from "../../components/WorkflowSteps";

export function useRecoverySteps(hasVolume: boolean, hasCatalog: boolean, selectionCount: number) {
  const [activeStep, setActiveStep] = useState<WorkflowStep>(1);
  const [catalogStepVisited, setCatalogStepVisited] = useState(false);

  // Keep the catalog mounted after its first visit so returning preserves the tree.
  useEffect(() => {
    if (activeStep === 3) setCatalogStepVisited(true);
  }, [activeStep]);

  const highestAvailableStep: WorkflowStep = hasCatalog
    ? selectionCount ? 4 : 3
    : hasVolume ? 2 : 1;
  return { activeStep, setActiveStep, catalogStepVisited, highestAvailableStep };
}
