import { PageHeader } from '../components/PageHeader'
import { StatusPill } from '../components/StatusPill'
import { useSystemHealth } from '../hooks/useSystemHealth'

export function DashboardPage() {
  const { health, loading, error } = useSystemHealth()
  return (
    <>
      <PageHeader eyebrow={health?.operating_mode ?? 'INSPECTION'} title="Inspection Dashboard"
        description="Service availability and production release status." />
      <section className="panel">
        <div className="readiness-list">
          <div><span>Backend API</span><StatusPill tone="neutral">{loading ? 'CHECKING' : health ? 'ONLINE' : 'UNAVAILABLE'}</StatusPill></div>
          <div><span>Inspection database</span><StatusPill tone="neutral">{health?.database ?? 'UNAVAILABLE'}</StatusPill></div>
          <div><span>Camera acquisition</span><StatusPill tone="neutral">{health?.camera_mode ?? 'UNAVAILABLE'}</StatusPill></div>
          <div><span>Production inspection metrics</span><StatusPill tone="neutral">UNAVAILABLE</StatusPill></div>
          <div><span>Production release</span><StatusPill tone="warning">UNAVAILABLE</StatusPill></div>
        </div>
        {error && <p role="alert">{error}</p>}
      </section>
    </>
  )
}
