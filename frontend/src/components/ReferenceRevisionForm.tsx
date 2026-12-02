import { useState, type FormEvent } from 'react'
import { useInspection } from '../context/InspectionContext'
import { useSystemHealth } from '../hooks/useSystemHealth'
import { API_BASE_URL } from '../services/api'

interface DraftFields {
  product: string
  part_number: string
  drawing_revision: string
  reference_revision: string
  tolerance_source: string
  checkpoints: string
  calibration_record: string
  board_registration: string
}

interface Preview {
  preview_sha256: string
  checkpoint_count: number
  image_width: number
  image_height: number
  approval_state: string
}

const emptyDraft: DraftFields = {
  product: '',
  part_number: '',
  drawing_revision: '',
  reference_revision: '',
  tolerance_source: '',
  checkpoints: '',
  calibration_record: '',
  board_registration: '',
}

export function ReferenceRevisionForm({ onSaved }: { onSaved: () => void }) {
  const { health } = useSystemHealth()
  const { image, activeVersion, syncingActiveImage, uploadActiveImageFile, error } = useInspection()
  if (health?.operating_mode !== 'ENGINEERING') return null
  return <section className="panel recipe-panel">
    <label>Golden reference image <input type="file" accept="image/png,image/jpeg,image/bmp" disabled={syncingActiveImage}
      onChange={event => {
        const file = event.target.files?.[0]
        if (file) void uploadActiveImageFile(file)
      }} /></label>
    {error && <p role="alert">{error}</p>}
    <ReferenceRevisionDraft key={activeVersion} onSaved={onSaved} imageHash={syncingActiveImage ? undefined : image?.imageSha256}
      imageName={image?.source === 'upload' ? image.name : undefined} imageUrl={image?.url} />
  </section>
}

function ReferenceRevisionDraft({ imageHash, imageName, imageUrl, onSaved }: { imageHash?: string; imageName?: string; imageUrl?: string; onSaved: () => void }) {
  const [draft, setDraft] = useState(emptyDraft)
  const [token, setToken] = useState('')
  const [preview, setPreview] = useState<Preview | null>(null)
  const [busy, setBusy] = useState(false)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState<string | null>(null)

  function change(field: keyof DraftFields, value: string) {
    setDraft((previous) => ({ ...previous, [field]: value }))
    setPreview(null)
    setSaved(false)
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!imageHash || !imageName || busy || saved) return
    setBusy(true)
    setError(null)
    try {
      const isPreview = preview === null
      const board = draft.board_registration.trim() ? JSON.parse(draft.board_registration) : null
      if (board) board.reference_sha256 ??= imageHash
      const response = await fetch(`${API_BASE_URL}/api/reference-revisions${isPreview ? '/preview' : ''}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify({
          ...draft,
          checkpoints: JSON.parse(draft.checkpoints),
          calibration_record: draft.calibration_record ? JSON.parse(draft.calibration_record) : null,
          board_registration: board,
          image_sha256: imageHash,
          ...(preview && { preview_sha256: preview.preview_sha256 }),
        }),
      })
      const payload = await response.json()
      if (!response.ok) {
        throw new Error(typeof payload.detail === 'string' ? payload.detail : 'Check the revision identity and checkpoint coordinates.')
      }
      if (isPreview) setPreview(payload as Preview)
      else {
        setSaved(true)
        setToken('')
        onSaved()
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Reference revision request failed.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <details className="recipe-authoring">
      <summary>Create New Reference Revision</summary>
      {!imageHash || !imageName ? <p>Upload a golden reference image to start a revision.</p> :
        <form onSubmit={(event) => void submit(event)}>
          <p>Selected source {imageName}</p>
          {imageUrl && <img className="reference-preview" src={imageUrl} alt="Golden reference draft" />}
          <p>The new revision is saved pending approval. Checkpoint coordinates use decoded source pixels.</p>
          <fieldset className="recipe-fields" disabled={busy}>
            <label>Product <input required value={draft.product} onChange={(e) => change('product', e.target.value)} /></label>
            <label>Part number <input required value={draft.part_number} onChange={(e) => change('part_number', e.target.value)} /></label>
            <label>Drawing revision <input required value={draft.drawing_revision} onChange={(e) => change('drawing_revision', e.target.value)} /></label>
            <label>Reference revision <input required value={draft.reference_revision} onChange={(e) => change('reference_revision', e.target.value)} /></label>
            <label>Tolerance source <input required value={draft.tolerance_source} onChange={(e) => change('tolerance_source', e.target.value)} /></label>
            <label>Calibration record JSON <textarea value={draft.calibration_record} onChange={e => change('calibration_record', e.target.value)} /></label>
            <label>Checkpoint configuration and expected dimensions JSON
              <textarea required value={draft.checkpoints} onChange={(e) => change('checkpoints', e.target.value)}
                placeholder='[{"checkpoint_id":"CP-1","reference_x":0,"reference_y":0,"specification":{}}]' />
            </label>
            <label>Board registration JSON (optional)
              <textarea value={draft.board_registration} onChange={e => change('board_registration', e.target.value)} />
            </label>
            <label>Editor token <input required type="password" autoComplete="off" value={token} onChange={(e) => setToken(e.target.value)} /></label>
          </fieldset>
          {error && <p role="alert">{error}</p>}
          {preview && <p>Preview verified · {preview.image_width} × {preview.image_height} pixels · {preview.checkpoint_count} checkpoints</p>}
          {saved ? <p role="status">Revision saved · {preview?.approval_state}</p> :
            <button type="submit" className="button button--primary" disabled={busy}>
              {busy ? 'Working…' : preview ? 'Save pending revision' : 'Validate and preview'}
            </button>}
        </form>}
    </details>
  )
}
