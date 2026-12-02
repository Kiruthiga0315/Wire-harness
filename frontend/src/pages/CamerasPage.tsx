import { PageHeader } from '../components/PageHeader'
import { useSystemHealth } from '../hooks/useSystemHealth'

export function CamerasPage() {
  const { health, loading } = useSystemHealth()
  return (
    <>
      <PageHeader eyebrow={health?.operating_mode ?? 'ACQUISITION'} title="Camera Setup"
        description="Authenticated camera acquisition status." />
      <p role="status">{loading ? 'Checking acquisition availability…' : health?.camera_mode ?? 'UNAVAILABLE'}</p>
    </>
  )
}
