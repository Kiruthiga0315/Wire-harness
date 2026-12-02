import { useEffect, useState } from 'react'
import { PageHeader } from '../components/PageHeader'
import { ReferenceRevisionForm } from '../components/ReferenceRevisionForm'
import { API_BASE_URL, listReferenceRevisions, readReferenceRevision, referenceRevisionPath, type ReferenceIdentity } from '../services/api'

export function ModelsPage() {
  const [revisions, setRevisions] = useState<ReferenceIdentity[]>([])
  const [selection, setSelection] = useState('')
  const [configuration, setConfiguration] = useState<Record<string, unknown> | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [revisionCount, setRevisionCount] = useState(0)
  const selected = revisions.find(revision => referenceRevisionPath(revision) === selection)
  const legacy = configuration?.legacy_configuration as Record<string, unknown> | undefined
  const specification = legacy ?? configuration
  const checkpoints = Array.isArray(specification?.checkpoints) ? specification.checkpoints : []

  useEffect(() => {
    const controller = new AbortController()
    void listReferenceRevisions(controller.signal).then(setRevisions)
      .catch(error => { if (!controller.signal.aborted) setError(error.message) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [revisionCount])

  useEffect(() => {
    if (!selected) return
    const controller = new AbortController()
    void readReferenceRevision(selected, controller.signal)
      .then(result => { if (!controller.signal.aborted) setConfiguration(result.configuration) })
      .catch(error => { if (!controller.signal.aborted) setError(error.message) })
    return () => controller.abort()
  }, [selected])

  return <>
    <PageHeader eyebrow="Recipes" title="Models / Recipes" description="Author and review immutable golden reference revisions." />
    {error && <p role="alert">{error}</p>}
    <section className="panel recipe-panel">
      <h2>Reference revisions</h2>
      {loading ? <p>Loading recipes…</p> : revisions.length === 0 ? <p>No reference revisions available.</p> :
        <div className="recipe-input"><label htmlFor="recipe-revision">Reference revision</label><select id="recipe-revision" value={selection} onChange={event => {
          setConfiguration(null)
          setError('')
          setSelection(event.target.value)
        }}>
          <option value="">Select a revision</option>
          {revisions.map(revision => <option key={referenceRevisionPath(revision)} value={referenceRevisionPath(revision)}>
            {revision.reference_revision} · {revision.part_number} · {revision.drawing_revision}
          </option>)}
        </select></div>}
      {selected && <>
        <p>{selected.product} · {selected.part_number} · Drawing {selected.drawing_revision} · Approval {selected.approval_state}</p>
        <img alt="Golden harness reference" src={API_BASE_URL + selection + '/image'} className="reference-preview" />
        {configuration && <>
          <p>Calibration {legacy ? 'unvalidated legacy record' : configuration.calibration_record ? 'recorded, pending validation' : 'unavailable'}</p>
          <p>Tolerance source {String(configuration.tolerance_source ?? legacy?.measurement_sheet ?? 'Unspecified')}</p>
          <div className="table-wrap"><table>
            <caption>Reference checkpoints</caption>
            <thead><tr><th>Checkpoint</th><th>Reference x, y (px)</th><th>Expected dimension</th><th>Recorded tolerance</th></tr></thead>
            <tbody>{checkpoints.map(checkpoint => {
              const values = checkpoint.specification ?? checkpoint
              return <tr key={checkpoint.checkpoint_id}>
                <th>{checkpoint.checkpoint_id}</th><td>{checkpoint.reference_x}, {checkpoint.reference_y}</td>
                <td>{values.expected_value == null ? 'Unavailable' : `${values.expected_value} ${values.unit ?? ''}`}</td>
                <td>{values.tolerance == null ? 'Unavailable' : `${values.tolerance} ${values.unit ?? ''}`}</td>
              </tr>
            })}</tbody>
          </table></div>
          <details>
            <summary>Original specification record</summary>
            <pre className="recipe-record">{JSON.stringify(
              Object.fromEntries(Object.entries(configuration).filter(([key]) => key !== 'legacy_configuration_text')), null, 2)}</pre>
          </details>
        </>}
      </>}
    </section>
    <ReferenceRevisionForm onSaved={() => setRevisionCount(value => value + 1)} />
  </>
}
