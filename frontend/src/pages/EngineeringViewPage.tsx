import { useRef } from 'react'
import { FeatureExtractionPanel } from '../components/FeatureExtractionPanel'
import { PageHeader } from '../components/PageHeader'
import { useInspection } from '../context/InspectionContext'
import { useSystemHealth } from '../hooks/useSystemHealth'

export function EngineeringViewPage() {
  const { image, error, syncingActiveImage, activeVersion, uploadActiveImageFile, handleReset } = useInspection()
  const { health } = useSystemHealth()
  const input = useRef<HTMLInputElement>(null)

  return (
    <>
      <PageHeader
        eyebrow={health?.operating_mode ?? 'ENGINEERING'}
        title="Engineering View"
        description="Inspect the workpiece image, segmentation, and extracted geometry."
        actions={<>
          <input ref={input} hidden type="file" accept="image/jpeg,image/png,image/bmp" onChange={(event) => {
            const file = event.currentTarget.files?.[0]
            event.currentTarget.value = ''
            if (file) void uploadActiveImageFile(file)
          }} />
          <button type="button" className="button button--primary" disabled={syncingActiveImage || health?.operating_mode === 'PRODUCTION'} onClick={() => input.current?.click()}>
            Upload workpiece
          </button>
          {health?.operating_mode === 'DEMO' && <button type="button" className="button" disabled={syncingActiveImage} onClick={handleReset}>Load demo image</button>}
        </>}
      />
      {error && <p role="alert">{error}</p>}
      {syncingActiveImage && <p role="status">Uploading workpiece…</p>}
      {!syncingActiveImage && image?.imageSha256 && (
        <FeatureExtractionPanel key={activeVersion} sourceFilename={image.name} imageHash={image.imageSha256} />
      )}
      {!syncingActiveImage && !image?.imageSha256 && <p>No workpiece image is available.</p>}
    </>
  )
}
