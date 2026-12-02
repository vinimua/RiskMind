import { Investigations } from "../../../features/workspace";

export default async function CasePage({ params }: { params: Promise<{ caseId: string }> }) {
  return <Investigations caseId={(await params).caseId} />;
}
