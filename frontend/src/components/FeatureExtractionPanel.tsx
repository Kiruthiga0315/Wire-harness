import {
  Activity,
  AlertTriangle,
  Beaker,
  Boxes,
  CheckCircle2,
  Columns,
  Eye,
  GitBranch,
  Layers,
  Network,
  Play,
  RotateCcw,
  ShieldCheck,
  Sparkles,
  TriangleAlert,
  XCircle,
} from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { useInspection } from '../context/InspectionContext'
import { runFeatureExtraction } from '../services/api'
import type { FeatureExtractionResponse, FeatureVisualizations } from '../types/featureExtraction'

type VisTab = keyof FeatureVisualizations

const VIS_TABS: { key: VisTab; label: string; number: string; icon: typeof Boxes; description: string }[] = [
  {
    key: 'feature_extraction_results',
    number: '8',
    label: 'Combined Output',
    icon: Layers,
    description: 'Final combined feature extraction output: Terminals (T#), Connectors (C#), Trunk & Branches (TRUNK, B#), Endpoints (E#), and Junctions (J#)',
  },
  {
    key: 'original_image',
    number: '1',
    label: 'Original Harness',
    icon: Eye,
    description: 'Original uploaded wire-harness image',
  },
  {
    key: 'cleaned_input_visualization',
    number: '2',
    label: 'Cleaned Input',
    icon: Sparkles,
    description: 'Cleaned feature extraction input (removed background noise highlighted in red; preserved uncertain fragments in amber)',
  },
  {
    key: 'terminal_detection_visualization',
    number: '3',
    label: 'Terminals & Pins',
    icon: ShieldCheck,
    description: 'Detected terminals and individual visible terminal pins (T1, T2, T3...) with center markers and review flags',
  },
  {
    key: 'connector_detection_visualization',
    number: '4',
    label: 'Connectors',
    icon: Boxes,
    description: 'Detected connector housings (C1, C2, C3...) with visible interior/protruding terminal-pin regions',
  },
  {
    key: 'branch_paths_visualization',
    number: '5',
    label: 'Trunk & Branches',
    icon: GitBranch,
    description: 'Main wire trunk (TRUNK) and individual wire branches (B1, B2, B3...) traced from the skeleton',
  },
  {
    key: 'endpoint_detection_visualization',
    number: '6',
    label: 'Endpoints',
    icon: Activity,
    description: 'Actual wire endpoints (E1, E2, E3...) identified from skeleton connectivity',
  },
  {
    key: 'junction_detection_visualization',
    number: '7',
    label: 'Junctions',
    icon: Network,
    description: 'Wire branching junctions (J1, J2, J3...), visual crossings (X), and ambiguous connections marked for review',
  },
]

const LEGEND_ITEMS = [
  { label: 'Terminals / Pins (T1, T2…)', color: '#00d23c' },
  { label: 'Connectors (C1, C2…)', color: '#0078dc' },
  { label: 'Main Wire Trunk (TRUNK)', color: '#ffd700' },
  { label: 'Wire Branches (B1, B2…)', color: '#ff6347' },
  { label: 'Endpoints (E1, E2…)', color: '#00b428' },
  { label: 'Junctions (J1, J2…)', color: '#dc0000' },
  { label: 'Needs Review / Crossing', color: '#ffa500' },
]

export function FeatureExtractionPanel() {
  const { image, activeVersion, syncingActiveImage } = useInspection()
  const [result, setResult] = useState<FeatureExtractionResponse | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [activeVisTab, setActiveVisTab] = useState<VisTab>('feature_extraction_results')
  const [sideBySide, setSideBySide] = useState<boolean>(false)

  const handleRunExtraction = useCallback(async (signal?: AbortSignal) => {
    setLoading(true)
    setError(null)
    try {
      const data = await runFeatureExtraction(
        {
          canny_low_threshold: 50,
          canny_high_threshold: 150,
          min_contour_area: 30.0,
          curvature_window: 7,
          generate_visualizations: true,
        },
        signal,
      )
      setResult(data)
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return
      setError(err instanceof Error ? err.message : 'Feature extraction failed.')
    } finally {
      setLoading(false)
    }
  }, [])

  // Clear stale results immediately when a new image is uploaded or reset, then auto-process
  useEffect(() => {
    setResult(null)
    setError(null)
    if (syncingActiveImage) return
    const controller = new AbortController()
    void handleRunExtraction(controller.signal)
    return () => controller.abort()
  }, [activeVersion, syncingActiveImage, handleRunExtraction])

  const currentImageSrc =
    result?.visualizations?.[activeVisTab] || result?.visualizations?.combined_overlay || ''
  const originalImageSrc =
    result?.visualizations?.original_image || result?.visualizations?.original_preprocessed || ''

  const qc = result?.quality_control
  const qcStatus = qc?.quality_status || 'PASS'

  return (
    <section className="panel" style={{ marginTop: '24px' }}>
      <div
        className="panel-header"
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: '12px',
        }}
      >
        <div>
          <p className="eyebrow" style={{ color: '#0284c7', display: 'flex', alignItems: 'center', gap: '6px' }}>
            <Beaker size={14} /> FEATURE EXTRACTION
          </p>
          <h2 style={{ margin: 0, fontSize: '18px' }}>Wire Harness Visual Feature Extraction</h2>
          <small style={{ color: '#64748b', fontSize: '12px' }}>
            Active input: {image ? image.name : 'harness_sample_01.jpeg'} — Terminals, pins, connectors, trunk, branches, endpoints, and junctions
          </small>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
          <button
            type="button"
            className="button button--primary"
            onClick={() => void handleRunExtraction()}
            disabled={loading || syncingActiveImage}
            style={{ display: 'inline-flex', alignItems: 'center', gap: '8px' }}
          >
            {loading || syncingActiveImage ? <RotateCcw size={16} className="spin" /> : <Play size={16} />}
            {syncingActiveImage ? 'Syncing Image…' : loading ? 'Extracting Features…' : 'Run Feature Extraction'}
          </button>
        </div>
      </div>

      {/* YOLO Availability Banner */}
      {result?.yolo_status && (
        <div
          style={{
            margin: '12px 0',
            padding: '8px 12px',
            background: result.yolo_available ? '#ecfdf5' : '#f8fafc',
            border: `1px solid ${result.yolo_available ? '#bbf7d0' : '#cbd5e1'}`,
            borderRadius: '6px',
            fontSize: '12px',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexWrap: 'wrap',
            gap: '8px',
          }}
        >
          <span style={{ color: result.yolo_available ? '#166534' : '#334155', fontWeight: 500 }}>
            <strong>Model Status:</strong> {result.yolo_status}
          </span>
          <span style={{ color: '#64748b', fontSize: '11px' }}>
            Classes: {(result.yolo_classes ?? ['wire_trunk', 'wire_branch', 'connector', 'terminal_pin', 'tape_wrap']).join(', ')}
          </span>
        </div>
      )}

      {error && (
        <div className="alert-banner" role="alert" style={{ margin: '16px 0' }}>
          <TriangleAlert size={18} />
          <div>
            <strong>Feature Extraction Error</strong>
            <span>{error}</span>
          </div>
        </div>
      )}

      {result && (
        <>
          {/* Image Quality / Suitability Warning */}
          {(qcStatus !== 'PASS' || result.image_suitability_warning || result.errors.length > 0) && (
            <div
              style={{
                margin: '12px 0',
                padding: '10px 14px',
                borderRadius: '8px',
                border: '1px solid',
                borderColor: qcStatus === 'REJECT' || result.errors.length > 0 ? '#fca5a5' : '#fde047',
                background: qcStatus === 'REJECT' || result.errors.length > 0 ? '#fef2f2' : '#fefce8',
                display: 'flex',
                flexDirection: 'column',
                gap: '4px',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                {qcStatus === 'REJECT' || result.errors.length > 0 ? (
                  <XCircle size={18} color="#dc2626" />
                ) : (
                  <AlertTriangle size={18} color="#ca8a04" />
                )}
                <strong style={{ fontSize: '13px', color: qcStatus === 'REJECT' ? '#991b1b' : '#854d0e' }}>
                  {qcStatus === 'REJECT' ? 'Image Unsuitable / Rejected' : 'Inspection Review Recommended'}
                </strong>
              </div>
              {result.image_suitability_warning && (
                <div style={{ fontSize: '12px', color: '#78350f' }}>{result.image_suitability_warning}</div>
              )}
              {result.errors.length > 0 && (
                <div style={{ fontSize: '12px', color: '#991b1b' }}>{result.errors.join(' • ')}</div>
              )}
            </div>
          )}

          {qcStatus === 'PASS' && !result.image_suitability_warning && (
            <div
              style={{
                margin: '10px 0',
                padding: '8px 12px',
                borderRadius: '6px',
                border: '1px solid #86efac',
                background: '#f0fdf4',
                display: 'flex',
                alignItems: 'center',
                gap: '8px',
                fontSize: '12px',
                color: '#166534',
              }}
            >
              <CheckCircle2 size={16} color="#16a34a" />
              <span>Visual feature extraction complete on current harness image.</span>
            </div>
          )}

          {/* Simple Visual Legend */}
          <div
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              gap: '12px',
              padding: '8px 12px',
              margin: '10px 0 14px',
              background: '#f8fafc',
              border: '1px solid #e2e8f0',
              borderRadius: '6px',
              fontSize: '12px',
              color: '#334155',
            }}
          >
            <strong style={{ marginRight: '4px' }}>Legend:</strong>
            {LEGEND_ITEMS.map((item) => (
              <span key={item.label} style={{ display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
                <span
                  style={{
                    width: '10px',
                    height: '10px',
                    borderRadius: '2px',
                    background: item.color,
                    display: 'inline-block',
                  }}
                />
                {item.label}
              </span>
            ))}
          </div>

          {/* Visualization Controls Header with Side-by-Side Toggle */}
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
            <span style={{ fontSize: '13px', fontWeight: 600, color: '#334155' }}>
              Feature Extraction Visual Outputs:
            </span>
            <button
              type="button"
              className="button button--secondary"
              onClick={() => setSideBySide(!sideBySide)}
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: '6px',
                fontSize: '12px',
                padding: '4px 10px',
                background: sideBySide ? '#e0f2fe' : '#f8fafc',
                borderColor: sideBySide ? '#0284c7' : '#cbd5e1',
                color: sideBySide ? '#0369a1' : '#334155',
              }}
            >
              <Columns size={14} />
              {sideBySide ? 'Side-by-Side Active' : 'Compare with Original'}
            </button>
          </div>

          {/* 8 Feature Extraction Visual Layer Tabs */}
          <div
            style={{
              borderBottom: '1px solid #cbd5e1',
              marginBottom: '14px',
              display: 'flex',
              gap: '4px',
              overflowX: 'auto',
              paddingBottom: '2px',
            }}
          >
            {VIS_TABS.map((tab) => {
              const Icon = tab.icon
              const isSelected = activeVisTab === tab.key
              return (
                <button
                  key={tab.key}
                  type="button"
                  onClick={() => setActiveVisTab(tab.key)}
                  style={{
                    padding: '8px 12px',
                    fontSize: '12px',
                    fontWeight: isSelected ? 600 : 500,
                    color: isSelected ? '#0284c7' : '#475569',
                    borderBottom: isSelected ? '2px solid #0284c7' : '2px solid transparent',
                    background: isSelected ? '#f0f9ff' : 'none',
                    borderRadius: '4px 4px 0 0',
                    borderTop: 'none',
                    borderLeft: 'none',
                    borderRight: 'none',
                    cursor: 'pointer',
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: '6px',
                    whiteSpace: 'nowrap',
                  }}
                >
                  <span
                    style={{
                      fontSize: '10px',
                      background: isSelected ? '#0284c7' : '#e2e8f0',
                      color: isSelected ? '#fff' : '#64748b',
                      padding: '1px 5px',
                      borderRadius: '10px',
                      fontWeight: 700,
                    }}
                  >
                    {tab.number}
                  </span>
                  <Icon size={14} />
                  {tab.label}
                </button>
              )
            })}
          </div>

          {/* Main Visual Display (Single or Side-by-Side) */}
          <div
            style={{
              background: '#0f172a',
              borderRadius: '6px',
              padding: '14px',
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'center',
              position: 'relative',
            }}
          >
            <div style={{ alignSelf: 'flex-start', color: '#94a3b8', fontSize: '12px', marginBottom: '10px' }}>
              {VIS_TABS.find((t) => t.key === activeVisTab)?.description}
            </div>

            {sideBySide ? (
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '14px', width: '100%' }}>
                <div style={{ textAlign: 'center' }}>
                  <div style={{ color: '#38bdf8', fontSize: '11px', fontWeight: 600, marginBottom: '6px' }}>
                    ORIGINAL HARNESS IMAGE
                  </div>
                  {originalImageSrc ? (
                    <img
                      src={originalImageSrc}
                      alt="Original harness"
                      style={{
                        width: '100%',
                        maxHeight: '520px',
                        objectFit: 'contain',
                        borderRadius: '4px',
                        border: '1px solid #334155',
                      }}
                    />
                  ) : (
                    <div style={{ color: '#64748b', padding: '40px 0' }}>Original image unavailable</div>
                  )}
                </div>

                <div style={{ textAlign: 'center' }}>
                  <div style={{ color: '#38bdf8', fontSize: '11px', fontWeight: 600, marginBottom: '6px' }}>
                    {VIS_TABS.find((t) => t.key === activeVisTab)?.label.toUpperCase()}
                  </div>
                  {currentImageSrc ? (
                    <img
                      src={currentImageSrc}
                      alt={activeVisTab}
                      style={{
                        width: '100%',
                        maxHeight: '520px',
                        objectFit: 'contain',
                        borderRadius: '4px',
                        border: '1px solid #334155',
                      }}
                    />
                  ) : (
                    <div style={{ color: '#64748b', padding: '40px 0' }}>Visualization unavailable</div>
                  )}
                </div>
              </div>
            ) : currentImageSrc ? (
              <img
                src={currentImageSrc}
                alt={activeVisTab}
                style={{
                  maxWidth: '100%',
                  maxHeight: '560px',
                  objectFit: 'contain',
                  borderRadius: '4px',
                  border: '1px solid #334155',
                }}
              />
            ) : (
              <div style={{ color: '#64748b', padding: '40px 0' }}>Visualization unavailable for this layer.</div>
            )}
          </div>
        </>
      )}

      {!result && !loading && !syncingActiveImage && !error && (
        <div style={{ textAlign: 'center', padding: '36px 0', color: '#64748b' }}>
          <Boxes size={36} style={{ color: '#cbd5e1', marginBottom: '10px' }} />
          <p style={{ margin: 0, fontSize: '14px', fontWeight: 500 }}>Feature Extraction Ready</p>
          <small style={{ fontSize: '12px' }}>
            Upload a wire-harness image or click <strong>"Run Feature Extraction"</strong> to inspect extracted features.
          </small>
        </div>
      )}
    </section>
  )
}
