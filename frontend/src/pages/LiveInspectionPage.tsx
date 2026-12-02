import { PageHeader } from '../components/PageHeader'
import { RuleEngineVerdictPanel } from '../components/RuleEngineVerdictPanel'

export function LiveInspectionPage() {
  return <>
    <PageHeader eyebrow="Workpiece" title="Inspection" description="Select a recipe revision and inspect a workpiece capture." />
    <RuleEngineVerdictPanel />
  </>
}
