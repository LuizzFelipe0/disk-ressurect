import type { DialogProps } from "belagio-styles-lib";
import { brandColors } from "../../brandColors";

export const auditDialogStyles: DialogProps["styles"] = {
  backdrop: {
    backgroundColor: "rgba(15, 23, 42, 0.58)",
    backdropFilter: "blur(3px)",
  },
  container: {
    width: "min(760px, 100%)",
    maxHeight: "min(82vh, 760px)",
    display: "flex",
    flexDirection: "column",
    overflow: "hidden",
    padding: 0,
    borderRadius: 14,
    backgroundColor: brandColors.surface,
    color: brandColors.ink,
    boxShadow: "0 24px 80px rgba(15, 23, 42, 0.3)",
  },
  header: {
    flex: "0 0 auto",
    alignItems: "center",
    padding: "16px 20px",
    borderBottom: `1px solid ${brandColors.border}`,
  },
  title: {
    margin: 0,
    color: brandColors.ink,
    fontSize: 18,
  },
  body: {
    display: "flex",
    minHeight: 0,
    flex: "1 1 auto",
    flexDirection: "column",
    gap: 12,
    overflow: "auto",
    marginTop: 0,
    padding: "18px 20px 22px",
    color: brandColors.textSecondary,
    fontSize: 13,
    lineHeight: 1.55,
  },
};
