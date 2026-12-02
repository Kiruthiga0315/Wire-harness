import { useEffect, useState } from 'react'
import { PageHeader } from '../components/PageHeader'
import { useSystemHealth } from '../hooks/useSystemHealth'
import { API_BASE_URL } from '../services/api'

interface VerdictRow {
  verdict_id: string
  part_no: string
  verdict: string
  operating_mode: string | null
}

export function ReportsPage({ history = false }: { history?: boolean }) {
  const { health } = useSystemHealth()
  const [rows, setRows] = useState<VerdictRow[] | null>(null)
  const [error, setError] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    void fetch(`${API_BASE_URL}/api/rules/verdicts`, { signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) throw new Error('Inspection history is unavailable')
        return await response.json() as VerdictRow[]
      })
      .then((data) => { if (!controller.signal.aborted) setRows(data) })
      .catch(() => { if (!controller.signal.aborted) setError(true) })
    return () => controller.abort()
  }, [])

  return (
    <>
      <PageHeader eyebrow={health?.operating_mode ?? 'INSPECTION'} title={history ? "Inspection History" : "Inspection Evidence"} description="View saved rule verdicts and download their evidence." />
      {error ? <p role="alert">Inspection history unavailable.</p> : rows === null ? <p>Loading evidence…</p> :
        rows.length === 0 ? <p>No saved verdicts.</p> : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Part</th><th>Mode</th><th>Rule verdict</th><th>Production release</th><th>Evidence</th></tr></thead>
              <tbody>{rows.map((row) => <tr key={row.verdict_id}>
                <td>{row.part_no}</td><td>{row.operating_mode ?? 'LEGACY · UNKNOWN'}</td><td>{row.verdict}</td><td>INELIGIBLE</td>
                <td><a href={`${API_BASE_URL}/api/reports/verdict/${row.verdict_id}.json`}>Download JSON</a></td>
              </tr>)}</tbody>
            </table>
          </div>
        )}
    </>
  )
}
