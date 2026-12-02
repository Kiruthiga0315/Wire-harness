import { useEffect, useRef, useState } from 'react'
import { API_BASE_URL, inspectReferenceRevision, listReferenceRevisions, referenceRevisionPath, type ReferenceIdentity } from '../services/api'
import { useSystemHealth } from '../hooks/useSystemHealth'
import type { HarnessVerdict } from '../types/rules'

const tones = { ACCEPT: 'green', HOLD: '#865b00', REJECT: '#aa2222', PASS: 'green', FAIL: '#aa2222', REVIEW: '#865b00', NOT_EVALUATED: '#475569', NOT_APPLICABLE: '#475569', WAIVED: '#475569' }

export function RuleEngineVerdictPanel() {
  const { health } = useSystemHealth()
  const [loadingRevisions, setLoadingRevisions] = useState(true)
  const [revisions, setRevisions] = useState<ReferenceIdentity[]>([])
  const [selection, setSelection] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [demo, setDemo] = useState(false)
  const [captureMetadata, setCaptureMetadata] = useState('')
  const [editorToken, setEditorToken] = useState('')
  const [verdict, setVerdict] = useState<HarnessVerdict | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const jobId = useRef<string | null>(null)
  const pending = useRef(false)
  const selected = revisions.find(revision => referenceRevisionPath(revision) === selection)

  useEffect(() => {
    const controller = new AbortController()
    void listReferenceRevisions(controller.signal).then(setRevisions)
      .catch(error => { if (!controller.signal.aborted) setError(error.message) })
      .finally(() => { if (!controller.signal.aborted) setLoadingRevisions(false) })
    return () => controller.abort()
  }, [])

  function reset() {
    jobId.current = null
    setVerdict(null)
    setError('')
  }

  async function evaluate() {
    if (!selected || (!file && !demo) || pending.current || verdict) return
    pending.current = true
    setBusy(true)
    setError('')
    try {
      jobId.current ??= crypto.randomUUID()
      setVerdict(await inspectReferenceRevision(selected, jobId.current, demo ? null : file,
        captureMetadata.trim() && !demo ? { metadata: captureMetadata, editorToken } : undefined))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Inspection unavailable')
    } finally {
      pending.current = false
      setBusy(false)
    }
  }

  return <section className="panel recipe-panel">
    {loadingRevisions ? <p>Loading recipes…</p> : !revisions.length && <p>No revisions are available in Models / Recipes.</p>}
    <fieldset className="recipe-fields" disabled={busy || loadingRevisions}>
      <div className="recipe-input"><label htmlFor="inspection-recipe">Recipe and golden reference</label><select id="inspection-recipe" value={selection} onChange={event => { setSelection(event.target.value); setCaptureMetadata(''); setEditorToken(''); reset() }}>
        <option value="">Select an immutable revision</option>
        {revisions.map(revision => <option key={referenceRevisionPath(revision)} value={referenceRevisionPath(revision)}>
          {revision.reference_revision} · {revision.part_number} · {revision.drawing_revision}
        </option>)}
      </select></div>
      {selected && <p>Reference {selected.approval_state} · <a href={API_BASE_URL + selection + '/image'}>View reference image</a></p>}
      {health?.operating_mode === 'DEMO' && <label><input type="checkbox" checked={demo}
        onChange={event => { setDemo(event.target.checked); reset() }} /> Use demonstration image</label>}
      <label>Workpiece capture <input type="file" accept="image/png,image/jpeg,image/bmp" disabled={demo}
        onChange={event => { setFile(event.target.files?.[0] ?? null); setCaptureMetadata(''); setEditorToken(''); reset() }} /></label>
      {file && health?.operating_mode === 'ENGINEERING' && <details>
        <summary>Capture registration metadata</summary>
        <label>Capture metadata JSON<textarea value={captureMetadata}
          onChange={event => { setCaptureMetadata(event.target.value); reset() }} /></label>
        {captureMetadata.trim() && <label>Editor token for manual controls <input type="password" autoComplete="off" value={editorToken}
          onChange={event => { setEditorToken(event.target.value); reset() }} /></label>}
      </details>}
      <button className="button button--primary" disabled={!selected || (!file && !demo) || busy || Boolean(verdict)} onClick={() => void evaluate()}>
        {busy ? 'Inspecting…' : 'Evaluate capture'}
      </button>
    </fieldset>
    {error && <p role="alert">{error}</p>}
    {verdict && <>
      <h3 style={{ color: tones[verdict.verdict] }}>{verdict.verdict}</h3>
      <p>{verdict.variant} · {verdict.verdict_id} · {verdict.persistence_status}</p>
      <p>{verdict.production_release_eligible ? 'Release eligible' : 'Production release ineligible'}</p>
      <p>{verdict.reaction_plan}</p>
      {verdict.checkpoint_evidence && <>
        <p>Registration {verdict.checkpoint_evidence.registration === 'registered' ? 'validated for this capture' : 'unavailable'}</p>
        {verdict.checkpoint_evidence.transformation && <p>Method {verdict.checkpoint_evidence.transformation.method.replaceAll('_', ' ')}</p>}
        {verdict.checkpoint_evidence.calibration && <p>Metric calibration {verdict.checkpoint_evidence.calibration.status.toLowerCase().replaceAll('_', ' ')}</p>}
        {verdict.checkpoint_evidence.projection_rejections?.map(item =>
          <p key={item.checkpoint_id}>{item.checkpoint_id} · {item.reason}</p>)}
        {verdict.checkpoint_evidence.mask_occupied_percentage != null && <p>
          Workpiece geometry · {verdict.checkpoint_evidence.branches.length} branch candidates · {verdict.checkpoint_evidence.mask_occupied_percentage}% mask occupancy
        </p>}
        {verdict.checkpoint_evidence.notes.map(note => <p key={note}>{note}</p>)}
        {verdict.checkpoint_evidence.marked_image && <img alt="Projected checkpoints on the workpiece" src={verdict.checkpoint_evidence.marked_image} style={{ maxWidth: '100%', maxHeight: 480 }} />}
        {verdict.checkpoint_evidence.observations.length > 0 && <div className="table-wrap"><table>
          <caption>Projected checkpoint observations</caption>
          <thead><tr><th>Checkpoint</th><th>Expected</th><th>Observed</th><th>Status</th><th>Evidence</th></tr></thead>
          <tbody>{verdict.checkpoint_evidence.observations.map(item => <tr key={item.checkpoint_id}>
            <th>{item.checkpoint_id}</th><td>{item.expected_value == null ? 'Unavailable' : `${item.expected_value} ${item.unit}`}</td>
            <td>{item.pixel_observation
              ? typeof item.pixel_observation.value === 'boolean' ? 'Visible wire candidate' : `${item.pixel_observation.value} px`
              : item.detected_value ?? 'Dimension unavailable'}
              {item.foreground_pixels != null && <><br />{item.foreground_pixels} foreground pixels in ROI</>}
            </td><td>{item.status}</td><td>{item.message}</td>
          </tr>)}</tbody>
        </table></div>}
      </>}
      <div className="table-wrap"><table><caption>Dimensional inspection (mm)</caption>
        <thead><tr>{['Checkpoint','Category','Nominal','Actual','Lower limit','Upper limit','Deviation','Uncertainty','Result','Tolerance source and evidence'].map(label => <th key={label}>{label}</th>)}</tr></thead>
        <tbody>{verdict.rule_results.map(rule => {
          const d = rule.dimension
          if (!d) return null
          return <tr key={rule.rule_id}><th>{d.checkpoint_id}</th>
            {[d.measurement_category,d.nominal_mm,d.actual_mm,d.effective_lower_limit_mm,d.upper_limit_mm,d.deviation_mm,d.measurement_uncertainty].map((v,i) => <td key={i}>{v ?? '—'}</td>)}
            <td style={{color:tones[rule.status]}}>{rule.status}</td><td>{d.tolerance_source} {d.source_revision} · {d.calibration_method} ({d.calibration_validity ? 'verified' : 'unverified'}) · {d.evidence_status}<br/>{d.applicable_additional_constraints} {rule.reason}</td></tr>
        })}</tbody></table></div>
      <details><summary>Inspection checks and required actions ({verdict.rule_results.length})</summary>
        <table><thead><tr><th>Checkpoint</th><th>Result</th><th>Finding</th><th>Action</th></tr></thead>
        <tbody>{verdict.rule_results.map(rule => <tr key={rule.rule_id}><th>{rule.name}</th><td style={{color:tones[rule.status]}}>{rule.status}</td><td>{rule.reason}</td><td>{rule.reaction_plan}</td></tr>)}</tbody></table>
      </details>
    </>}
  </section>
}
