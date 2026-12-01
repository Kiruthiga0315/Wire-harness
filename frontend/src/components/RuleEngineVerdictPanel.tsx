import { useState } from 'react'
import { API_BASE_URL } from '../services/api'
import type { HarnessVerdict } from '../types/rules'

const tones = { ACCEPT: 'green', HOLD: '#865b00', REJECT: '#aa2222', PASS: 'green', FAIL: '#aa2222', REVIEW: '#865b00', NOT_EVALUATED: '#475569', NOT_APPLICABLE: '#475569', WAIVED: '#475569' }

export function RuleEngineVerdictPanel() {
  const [file, setFile] = useState<File | null>(null)
  const [verdict, setVerdict] = useState<HarnessVerdict | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function evaluate() {
    if (!file) return
    setBusy(true)
    setVerdict(null)
    setError('')
    try {
      const body = new FormData()
      body.append('file', file)
      const response = await fetch(`${API_BASE_URL}/api/rules/evaluate/upload`, { method: 'POST', body })
      const result = await response.json()
      if (!response.ok) throw new Error(result.detail?.message || (typeof result.detail === 'string' ? result.detail : 'Inspection request failed'))
      setVerdict(result)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Inspection unavailable')
    } finally {
      setBusy(false)
    }
  }
  return <section className="panel">
    <div className="panel-header"><h2>Factory inspection</h2></div>
    <label>Inspection capture <input type="file" accept="image/png,image/jpeg,image/bmp" disabled={busy}
      onChange={event => { setFile(event.target.files?.[0] || null); setVerdict(null); setError('') }} /></label>
    <button className="button button--primary" disabled={!file || busy} onClick={evaluate}>{busy ? 'Inspecting…' : 'Evaluate capture'}</button>
    {error && <p role="alert">{error}</p>}
    {verdict && <>
      <h3 style={{ color: tones[verdict.verdict] }}>{verdict.verdict}</h3>
      <p>{verdict.variant} · {verdict.verdict_id} · {verdict.persistence_status}</p>
      <p>{verdict.reaction_plan}</p>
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
