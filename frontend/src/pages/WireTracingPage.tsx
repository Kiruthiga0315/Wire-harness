import {
  Activity,
  CheckCircle2,
  Download,
  GitBranch,
  ImagePlus,
  RefreshCw,
  Ruler,
  ScanLine,
  SlidersHorizontal,
  TriangleAlert,
} from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { PageHeader } from '../components/PageHeader'
import { StatusPill } from '../components/StatusPill'
import {
  analyzeStandaloneWireImage,
  buildGoldenWireDatabase,
  compareWireImageWithGolden,
  getGoldenWireDatabase,
  switchGoldenWirePreset,
  traceSpecificWirePair,
  updateGoldenWireCalibration,
} from '../services/api'
import type {
  GoldenWireDatabase,
  StandaloneWireAnalysis,
  TracedWireConnection,
  WireComparisonResponse,
} from '../types/wireTracing'

export function WireTracingPage() {
  const [goldenDb, setGoldenDb] = useState<GoldenWireDatabase | null>(null)
  const [comparison, setComparison] = useState<WireComparisonResponse | null>(null)
  const [standalone, setStandalone] = useState<StandaloneWireAnalysis | null>(null)
  const [mode, setMode] = useState<'compare' | 'standalone' | 'golden'>('compare')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // Calibration controls (never assume 1.961 px/mm blindly)
  const [customPpmInput, setCustomPpmInput] = useState<string>('')
  const [goldenPpmInput, setGoldenPpmInput] = useState<string>('')
  const [toleranceMm, setToleranceMm] = useState<number>(15)

  // Custom pair tracer
  const [pairFrom, setPairFrom] = useState<string>('')
  const [pairTo, setPairTo] = useState<string>('')
  const [pairResult, setPairResult] = useState<{
    conn: TracedWireConnection | null
    imageUrl: string
  } | null>(null)

  // Visual toggle
  const [visualView, setVisualView] = useState<'traced' | 'skeleton'>('traced')

  const loadGolden = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const db = await getGoldenWireDatabase()
      setGoldenDb(db)
      if (db.calibration.pixels_per_mm) {
        setGoldenPpmInput(String(db.calibration.pixels_per_mm))
      }
      if (db.terminals.length >= 2) {
        setPairFrom((prev) => prev || db.terminals[0].terminal_id)
        setPairTo((prev) => prev || db.terminals[1].terminal_id)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load Golden Reference database.')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadGolden()
  }, [loadGolden])

  const parsedCustomPpm = (): number | undefined => {
    const val = Number(customPpmInput)
    return Number.isFinite(val) && val > 0 ? val : undefined
  }

  const handleUploadNewGolden = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    if (!file) return
    setLoading(true)
    setError(null)
    try {
      const db = await buildGoldenWireDatabase({
        file,
        pixelsPerMm: parsedCustomPpm(),
      })
      setGoldenDb(db)
      setComparison(null)
      setPairResult(null)
      setMode('golden')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to set Golden Reference image.')
    } finally {
      setLoading(false)
      e.target.value = ''
    }
  }

  const handleSwitchPreset = async (preset: 'reference_board.jpg' | 'golden_harness.png') => {
    setLoading(true)
    setError(null)
    try {
      const db = await switchGoldenWirePreset(preset)
      setGoldenDb(db)
      setComparison(null)
      setPairResult(null)
      if (db.calibration.pixels_per_mm) {
        setGoldenPpmInput(String(db.calibration.pixels_per_mm))
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to switch preset.')
    } finally {
      setLoading(false)
    }
  }

  const handleApplyGoldenCalibration = async () => {
    const val = Number(goldenPpmInput)
    if (!Number.isFinite(val) || val <= 0) {
      setError('Enter a valid positive pixels/mm value for calibration.')
      return
    }
    setLoading(true)
    setError(null)
    try {
      const db = await updateGoldenWireCalibration({ pixelsPerMm: val })
      setGoldenDb(db)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update Golden calibration.')
    } finally {
      setLoading(false)
    }
  }

  const handleCompareUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    if (!file) return
    setLoading(true)
    setError(null)
    try {
      const res = await compareWireImageWithGolden({
        file,
        pixelsPerMm: parsedCustomPpm(),
        toleranceMm,
      })
      setComparison(res)
      setMode('compare')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Wire tracing comparison failed.')
    } finally {
      setLoading(false)
      e.target.value = ''
    }
  }

  const handleCompareActive = async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await compareWireImageWithGolden({
        useActiveImage: true,
        pixelsPerMm: parsedCustomPpm(),
        toleranceMm,
      })
      setComparison(res)
      setMode('compare')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Active image comparison failed.')
    } finally {
      setLoading(false)
    }
  }

  const handleStandaloneUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    if (!file) return
    setLoading(true)
    setError(null)
    try {
      const res = await analyzeStandaloneWireImage({
        file,
        pixelsPerMm: parsedCustomPpm(),
      })
      setStandalone(res)
      setMode('standalone')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Standalone wire tracing failed.')
    } finally {
      setLoading(false)
      e.target.value = ''
    }
  }

  const handleTraceCustomPair = async () => {
    if (!pairFrom || !pairTo || pairFrom === pairTo) {
      setError('Select two different terminal IDs to trace.')
      return
    }
    setLoading(true)
    setError(null)
    try {
      const res = await traceSpecificWirePair({
        fromTerminal: pairFrom,
        toTerminal: pairTo,
        target: 'golden',
      })
      setPairResult({
        conn: res.connections[0] ?? null,
        imageUrl: res.annotated_image_data_url,
      })
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Custom terminal pair trace failed.')
    } finally {
      setLoading(false)
    }
  }

  const exportComparisonCsv = () => {
    if (!comparison) return
    const headers = [
      'Connection',
      'Golden_px',
      'Golden_mm',
      'New_px',
      'New_mm',
      'Straight_px',
      'Difference_px',
      'Difference_mm',
      'Pct_Deviation',
      'Tolerance_mm',
      'Tortuosity',
      'Bends',
      'Status',
    ]
    const rows = comparison.comparison_table.map((r) => [
      r.connection_label,
      r.golden_length_px,
      r.golden_length_mm ?? 'UNAVAILABLE',
      r.new_length_px,
      r.new_length_mm ?? 'UNAVAILABLE',
      r.new_straight_px,
      r.difference_px ?? '',
      r.difference_mm ?? 'UNAVAILABLE',
      r.percentage_deviation ?? '',
      r.tolerance_mm ?? '',
      r.tortuosity ?? '',
      r.bend_count,
      r.status,
    ])
    const csv = [headers.join(','), ...rows.map((r) => r.join(','))].join('\n')
    const blob = new Blob([csv], { type: 'text/csv' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `wire_length_comparison_${Date.now()}.csv`
    a.click()
    URL.revokeObjectURL(url)
  }

  const overallTone: 'pass' | 'ng' | 'warning' =
    comparison?.overall_status === 'PASS'
      ? 'pass'
      : comparison?.overall_status === 'FAIL'
        ? 'ng'
        : 'warning'

  return (
    <>
      <PageHeader
        eyebrow="TERMINAL-TO-TERMINAL WIRE TRACING"
        title="Actual Wire Path Length & Golden Comparison"
        description="Traces real skeleton centreline routes across every bend, curve and turn (1 px ortho, √2 px diagonal) with validated per-image calibration."
        actions={
          <div className="button-group">
            <label className="button button--secondary" style={{ cursor: 'pointer' }}>
              <ImagePlus size={16} />
              Set Golden Image
              <input type="file" accept="image/*" onChange={handleUploadNewGolden} style={{ display: 'none' }} />
            </label>
            <label className="button button--primary" style={{ cursor: 'pointer' }}>
              <ScanLine size={16} />
              Upload & Compare Image
              <input type="file" accept="image/*" onChange={handleCompareUpload} style={{ display: 'none' }} />
            </label>
            <label className="button button--secondary" style={{ cursor: 'pointer' }}>
              <Activity size={16} />
              Trace Any Image (Standalone)
              <input type="file" accept="image/*" onChange={handleStandaloneUpload} style={{ display: 'none' }} />
            </label>
            <button
              className="button button--secondary"
              onClick={() => void handleCompareActive()}
              disabled={loading}
            >
              <RefreshCw size={16} className={loading ? 'spin' : ''} />
              Compare Active Image
            </button>
          </div>
        }
      />

      {error && (
        <div className="alert-banner" role="alert">
          <TriangleAlert size={20} />
          <div>
            <strong>Wire Tracing Notice</strong>
            <span>{error}</span>
          </div>
        </div>
      )}

      {/* Mode Switcher + Calibration & Reference Controls */}
      <section className="panel" style={{ padding: 14, marginBottom: 16 }}>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 14, alignItems: 'center', justifyContent: 'space-between' }}>
          <div style={{ display: 'flex', gap: 8 }}>
            <button
              className={`button ${mode === 'compare' ? 'button--primary' : 'button--secondary'}`}
              onClick={() => setMode('compare')}
              style={{ fontSize: 12, padding: '6px 12px' }}
            >
              <Ruler size={14} /> Golden vs New Comparison
            </button>
            <button
              className={`button ${mode === 'golden' ? 'button--primary' : 'button--secondary'}`}
              onClick={() => setMode('golden')}
              style={{ fontSize: 12, padding: '6px 12px' }}
            >
              <CheckCircle2 size={14} /> Golden Reference DB ({goldenDb?.connections.length ?? 0})
            </button>
            <button
              className={`button ${mode === 'standalone' ? 'button--primary' : 'button--secondary'}`}
              onClick={() => setMode('standalone')}
              style={{ fontSize: 12, padding: '6px 12px' }}
            >
              <GitBranch size={14} /> Standalone Image Trace
            </button>
          </div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center', fontSize: 11 }}>
            <span style={{ color: 'var(--slate-600)', fontWeight: 600 }}>Reference Preset:</span>
            <button
              className={`button ${goldenDb?.image_filename === 'reference_board.jpg' ? 'button--primary' : 'button--secondary'}`}
              style={{ padding: '4px 10px', fontSize: 11 }}
              onClick={() => void handleSwitchPreset('reference_board.jpg')}
              disabled={loading}
            >
              FA Board Ref (1024×325)
            </button>
            <button
              className={`button ${goldenDb?.image_filename === 'golden_harness.png' ? 'button--primary' : 'button--secondary'}`}
              style={{ padding: '4px 10px', fontSize: 11 }}
              onClick={() => void handleSwitchPreset('golden_harness.png')}
              disabled={loading}
            >
              Baseline Crop (1800×560)
            </button>

            <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginLeft: 8 }}>
              <SlidersHorizontal size={14} color="#475569" />
              <label style={{ color: 'var(--slate-600)' }}>Test Image px/mm (optional):</label>
              <input
                type="number"
                step="0.01"
                placeholder="Auto / Uncalibrated"
                value={customPpmInput}
                onChange={(e) => setCustomPpmInput(e.target.value)}
                style={{ width: 120, padding: '4px 6px', borderRadius: 4, border: '1px solid var(--slate-300)', fontSize: 11 }}
              />
              <label style={{ color: 'var(--slate-600)' }}>Tol (mm):</label>
              <input
                type="number"
                step="1"
                value={toleranceMm}
                onChange={(e) => setToleranceMm(Number(e.target.value) || 15)}
                style={{ width: 58, padding: '4px 6px', borderRadius: 4, border: '1px solid var(--slate-300)', fontSize: 11 }}
              />
            </div>
          </div>
        </div>
      </section>

      {/* Summary KPI Cards */}
      <section className="engineering-metrics" style={{ gridTemplateColumns: 'repeat(5, 1fr)', marginBottom: 16 }}>
        <article>
          <span>Golden Reference</span>
          <strong style={{ fontSize: 15 }}>{goldenDb?.image_filename ?? 'Loading...'}</strong>
          <small>{goldenDb ? `${goldenDb.image_width}×${goldenDb.image_height} px · ${goldenDb.terminals.length} terminals` : 'Initializing'}</small>
        </article>
        <article>
          <span>Golden Calibration</span>
          <strong style={{ color: goldenDb?.calibration.calibrated ? 'var(--green-600)' : 'var(--amber-600)' }}>
            {goldenDb?.calibration.calibrated && goldenDb.calibration.pixels_per_mm
              ? `${goldenDb.calibration.pixels_per_mm.toFixed(4)} px/mm`
              : 'Uncalibrated'}
          </strong>
          <small>{goldenDb?.calibration.method ?? 'pending'}</small>
        </article>
        <article>
          <span>Comparison Status</span>
          <strong style={{ color: overallTone === 'pass' ? 'var(--green-600)' : overallTone === 'ng' ? 'var(--red-600)' : 'var(--amber-600)' }}>
            {comparison ? comparison.overall_status : 'AWAITING TEST'}
          </strong>
          <small>{comparison ? `${comparison.summary.passed_count} pass / ${comparison.summary.failed_count} fail` : 'Upload or compare active image'}</small>
        </article>
        <article>
          <span>Registration Scale</span>
          <strong>
            {comparison
              ? `${comparison.registration.scale.toFixed(3)}×`
              : '—'}
          </strong>
          <small>{comparison ? `${comparison.registration.method} (${(comparison.registration.confidence * 100).toFixed(0)}%)` : 'Multi-scale SIFT + RANSAC'}</small>
        </article>
        <article>
          <span>Test Calibration</span>
          <strong style={{ color: comparison?.calibration.calibrated ? 'var(--green-600)' : 'var(--amber-600)' }}>
            {comparison
              ? comparison.calibration.calibrated && comparison.calibration.pixels_per_mm
                ? `${comparison.calibration.pixels_per_mm.toFixed(4)} px/mm`
                : 'mm Unavailable'
              : 'Per-Image Validated'}
          </strong>
          <small>{comparison ? comparison.calibration.method : 'Never assumes 1.961 blindly'}</small>
        </article>
      </section>

      {/* MODE 1: COMPARE GOLDEN VS NEW */}
      {mode === 'compare' && (
        <>
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 16, marginBottom: 18 }}>
            <article className="panel" style={{ overflow: 'hidden' }}>
              <div className="panel-header" style={{ padding: '10px 14px' }}>
                <div>
                  <p className="eyebrow">GOLDEN REFERENCE ROUTE</p>
                  <h3 style={{ margin: 0, fontSize: 14 }}>
                    {goldenDb?.image_filename ?? 'Golden Reference'} ({goldenDb?.connections.length ?? 0} traced routes)
                  </h3>
                </div>
                {goldenDb && (
                  <StatusPill tone={goldenDb.calibration.calibrated ? 'pass' : 'warning'}>
                    {goldenDb.calibration.calibrated ? 'CALIBRATED' : 'PX ONLY'}
                  </StatusPill>
                )}
              </div>
              <div style={{ height: 340, background: '#0d1520', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 10 }}>
                {goldenDb ? (
                  <img
                    src={visualView === 'traced' ? goldenDb.annotated_image_data_url : goldenDb.skeleton_image_data_url}
                    alt="Golden traced wire paths"
                    style={{ maxHeight: '100%', maxWidth: '100%', objectFit: 'contain' }}
                  />
                ) : (
                  <span style={{ color: '#64748b', fontSize: 12 }}>Loading Golden Reference...</span>
                )}
              </div>
            </article>

            <article className="panel" style={{ overflow: 'hidden' }}>
              <div className="panel-header" style={{ padding: '10px 14px' }}>
                <div>
                  <p className="eyebrow">NEW IMAGE TRACED ROUTE</p>
                  <h3 style={{ margin: 0, fontSize: 14 }}>
                    {comparison ? `${comparison.test_filename} (${comparison.test_image_width}×${comparison.test_image_height})` : 'No New Image Compared Yet'}
                  </h3>
                </div>
                <div style={{ display: 'flex', gap: 6 }}>
                  <button
                    className={`button ${visualView === 'traced' ? 'button--primary' : 'button--secondary'}`}
                    style={{ padding: '3px 8px', fontSize: 10 }}
                    onClick={() => setVisualView('traced')}
                  >
                    Traced Overlay
                  </button>
                  <button
                    className={`button ${visualView === 'skeleton' ? 'button--primary' : 'button--secondary'}`}
                    style={{ padding: '3px 8px', fontSize: 10 }}
                    onClick={() => setVisualView('skeleton')}
                  >
                    Skeleton
                  </button>
                </div>
              </div>
              <div style={{ height: 340, background: '#0d1520', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 10 }}>
                {comparison ? (
                  <img
                    src={visualView === 'traced' ? comparison.annotated_image_data_url : comparison.skeleton_image_data_url}
                    alt="New image traced wire paths"
                    style={{ maxHeight: '100%', maxWidth: '100%', objectFit: 'contain' }}
                  />
                ) : (
                  <div style={{ color: '#94a3b8', fontSize: 12, textAlign: 'center', maxWidth: 320 }}>
                    Click <strong>Upload &amp; Compare Image</strong> or <strong>Compare Active Image</strong> to trace actual wire paths and populate the comparison table.
                  </div>
                )}
              </div>
            </article>
          </div>

          {comparison && (
            <section className="panel" style={{ marginBottom: 20 }}>
              <div className="panel-header" style={{ padding: '12px 16px' }}>
                <div>
                  <p className="eyebrow">SECTION 7 — AUTOMATIC COMPARISON TABLE</p>
                  <h2>Golden Reference vs New Wire Length Comparison</h2>
                  <p style={{ margin: '4px 0 0', fontSize: 11, color: 'var(--slate-600)' }}>
                    {comparison.calibration.validation_note}
                  </p>
                </div>
                <button className="button button--secondary" onClick={exportComparisonCsv} style={{ fontSize: 11 }}>
                  <Download size={14} /> Export Comparison CSV
                </button>
              </div>
              <div style={{ overflowX: 'auto', maxHeight: 480 }}>
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 11 }}>
                  <thead>
                    <tr style={{ background: '#f8fafc', borderBottom: '1px solid var(--slate-200)', textAlign: 'left', color: 'var(--slate-600)' }}>
                      <th style={{ padding: '8px 12px' }}>Terminal Connection</th>
                      <th style={{ padding: '8px 10px' }}>Golden Traced (px)</th>
                      <th style={{ padding: '8px 10px' }}>Golden (mm)</th>
                      <th style={{ padding: '8px 10px' }}>New Traced (px)</th>
                      <th style={{ padding: '8px 10px' }}>New (mm)</th>
                      <th style={{ padding: '8px 10px' }}>Straight Dist (px)</th>
                      <th style={{ padding: '8px 10px' }}>Bends / Curve Ratio</th>
                      <th style={{ padding: '8px 10px' }}>Diff (mm / px)</th>
                      <th style={{ padding: '8px 10px' }}>% Dev</th>
                      <th style={{ padding: '8px 12px' }}>Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {comparison.comparison_table.map((row) => {
                      const badgeBg =
                        row.status === 'PASS'
                          ? '#dcfce7'
                          : row.status === 'FAIL' || row.status === 'MISSING_WIRE'
                            ? '#fee2e2'
                            : '#fef3c7'
                      const badgeFg =
                        row.status === 'PASS'
                          ? '#166534'
                          : row.status === 'FAIL' || row.status === 'MISSING_WIRE'
                            ? '#991b1b'
                            : '#92400e'
                      return (
                        <tr key={row.connection_id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                          <td style={{ padding: '8px 12px', fontWeight: 700, color: 'var(--navy-900)' }}>{row.connection_label}</td>
                          <td style={{ padding: '8px 10px' }}>{row.golden_length_px.toFixed(1)} px</td>
                          <td style={{ padding: '8px 10px', fontWeight: 600 }}>
                            {row.golden_length_mm !== null ? `${row.golden_length_mm.toFixed(1)} mm` : 'Unavailable'}
                          </td>
                          <td style={{ padding: '8px 10px', fontWeight: 700, color: '#0369a1' }}>{row.new_length_px.toFixed(1)} px</td>
                          <td style={{ padding: '8px 10px', fontWeight: 700 }}>
                            {row.new_length_mm !== null ? `${row.new_length_mm.toFixed(1)} mm` : 'Unavailable (Uncalibrated)'}
                          </td>
                          <td style={{ padding: '8px 10px', color: 'var(--slate-500)' }}>{row.new_straight_px.toFixed(1)} px</td>
                          <td style={{ padding: '8px 10px', color: 'var(--slate-600)' }}>
                            {row.bend_count} bends ({row.tortuosity ? `${row.tortuosity.toFixed(2)}×` : '—'})
                          </td>
                          <td style={{ padding: '8px 10px', fontWeight: 600 }}>
                            {row.difference_mm !== null
                              ? `${row.difference_mm > 0 ? '+' : ''}${row.difference_mm.toFixed(1)} mm`
                              : row.difference_px !== null
                                ? `${row.difference_px > 0 ? '+' : ''}${row.difference_px.toFixed(1)} px`
                                : '—'}
                          </td>
                          <td style={{ padding: '8px 10px' }}>
                            {row.percentage_deviation !== null ? `${row.percentage_deviation > 0 ? '+' : ''}${row.percentage_deviation.toFixed(1)}%` : '—'}
                          </td>
                          <td style={{ padding: '8px 12px' }}>
                            <span style={{ fontSize: 9, fontWeight: 700, padding: '2px 8px', borderRadius: 3, background: badgeBg, color: badgeFg }}>
                              {row.status}
                            </span>
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </>
      )}

      {/* MODE 2: GOLDEN REFERENCE DB & CUSTOM PAIR TRACER */}
      {mode === 'golden' && goldenDb && (
        <div style={{ display: 'grid', gap: 16 }}>
          <section className="panel" style={{ padding: 14 }}>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 14, alignItems: 'center', justifyContent: 'space-between' }}>
              <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                <strong style={{ fontSize: 12 }}>Golden Calibration (px/mm):</strong>
                <input
                  type="number"
                  step="0.001"
                  value={goldenPpmInput}
                  onChange={(e) => setGoldenPpmInput(e.target.value)}
                  style={{ width: 110, padding: '4px 8px', borderRadius: 4, border: '1px solid var(--slate-300)', fontSize: 12 }}
                />
                <button className="button button--primary" style={{ fontSize: 11, padding: '5px 10px' }} onClick={() => void handleApplyGoldenCalibration()}>
                  Update Calibration
                </button>
              </div>
              <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                <strong style={{ fontSize: 12 }}>Trace Any Pair:</strong>
                <select value={pairFrom} onChange={(e) => setPairFrom(e.target.value)} style={{ padding: '4px 8px', fontSize: 11 }}>
                  {goldenDb.terminals.map((t) => (
                    <option key={t.terminal_id} value={t.terminal_id}>{t.terminal_id}</option>
                  ))}
                </select>
                <span>→</span>
                <select value={pairTo} onChange={(e) => setPairTo(e.target.value)} style={{ padding: '4px 8px', fontSize: 11 }}>
                  {goldenDb.terminals.map((t) => (
                    <option key={t.terminal_id} value={t.terminal_id}>{t.terminal_id}</option>
                  ))}
                </select>
                <button className="button button--secondary" style={{ fontSize: 11, padding: '5px 10px' }} onClick={() => void handleTraceCustomPair()}>
                  Trace Route
                </button>
              </div>
            </div>
            <p style={{ margin: '8px 0 0', fontSize: 11, color: 'var(--slate-600)' }}>
              {goldenDb.calibration.validation_note}
            </p>
          </section>

          {pairResult && (
            <section className="panel" style={{ padding: 14 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 10 }}>
                <h3 style={{ margin: 0, fontSize: 14 }}>
                  Custom Traced Route: {pairFrom} → {pairTo}
                  {pairResult.conn && ` — ${pairResult.conn.actual_path_length_px} px (${pairResult.conn.actual_length_mm ?? 'mm unavailable'} mm, straight ${pairResult.conn.straight_distance_px} px, ${pairResult.conn.bend_count} bends)`}
                </h3>
              </div>
              <div style={{ height: 300, background: '#0d1520', display: 'flex', alignItems: 'center', justifyContent: 'center', borderRadius: 6 }}>
                <img src={pairResult.imageUrl} alt="Custom pair route" style={{ maxHeight: '100%', maxWidth: '100%', objectFit: 'contain' }} />
              </div>
            </section>
          )}

          <section className="panel">
            <div className="panel-header" style={{ padding: '10px 14px' }}>
              <div>
                <p className="eyebrow">GOLDEN REFERENCE WIRE LENGTH DATABASE</p>
                <h3>Traced Terminal-to-Terminal Connections ({goldenDb.connections.length})</h3>
              </div>
            </div>
            <div style={{ overflowX: 'auto', maxHeight: 420 }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 11 }}>
                <thead>
                  <tr style={{ background: '#f8fafc', borderBottom: '1px solid var(--slate-200)', textAlign: 'left', color: 'var(--slate-600)' }}>
                    <th style={{ padding: '8px 12px' }}>Connection</th>
                    <th style={{ padding: '8px 10px' }}>Traced Path (px)</th>
                    <th style={{ padding: '8px 10px' }}>Straight Line (px)</th>
                    <th style={{ padding: '8px 10px' }}>Tortuosity</th>
                    <th style={{ padding: '8px 10px' }}>Bends</th>
                    <th style={{ padding: '8px 10px' }}>Actual Length (mm)</th>
                    <th style={{ padding: '8px 10px' }}>Manual Ref (mm)</th>
                    <th style={{ padding: '8px 12px' }}>Status</th>
                  </tr>
                </thead>
                <tbody>
                  {goldenDb.connections.map((c) => (
                    <tr key={c.connection_id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                      <td style={{ padding: '8px 12px', fontWeight: 700 }}>{c.from_terminal} → {c.to_terminal}</td>
                      <td style={{ padding: '8px 10px', fontWeight: 700, color: '#0369a1' }}>{c.actual_path_length_px.toFixed(2)} px</td>
                      <td style={{ padding: '8px 10px', color: 'var(--slate-500)' }}>{c.straight_distance_px.toFixed(2)} px</td>
                      <td style={{ padding: '8px 10px' }}>{c.tortuosity.toFixed(3)}×</td>
                      <td style={{ padding: '8px 10px' }}>{c.bend_count}</td>
                      <td style={{ padding: '8px 10px', fontWeight: 700 }}>
                        {c.mm_available && c.actual_length_mm !== null ? `${c.actual_length_mm.toFixed(2)} mm` : 'Unavailable'}
                      </td>
                      <td style={{ padding: '8px 10px' }}>{c.confirmed_manual_mm !== null && c.confirmed_manual_mm !== undefined ? `${c.confirmed_manual_mm} mm` : '—'}</td>
                      <td style={{ padding: '8px 12px' }}>
                        <span style={{ fontSize: 9, fontWeight: 700, padding: '2px 8px', borderRadius: 3, background: c.needs_engineer_review ? '#fef3c7' : '#dcfce7', color: c.needs_engineer_review ? '#92400e' : '#166534' }}>
                          {c.status}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </div>
      )}

      {/* MODE 3: STANDALONE WIRE TRACING FOR ANY IMAGE */}
      {mode === 'standalone' && (
        <div style={{ display: 'grid', gap: 16 }}>
          {standalone ? (
            <>
              <section className="panel" style={{ padding: 14 }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
                  <div>
                    <p className="eyebrow">UNIVERSAL WIRE HARNESS PATH TRACER</p>
                    <h3 style={{ margin: 0 }}>{standalone.filename} — {standalone.terminals.length} Terminals, {standalone.connections.length} Traced Wires</h3>
                    <small style={{ color: 'var(--slate-600)' }}>{standalone.calibration.validation_note}</small>
                  </div>
                  <StatusPill tone={standalone.calibration.calibrated ? 'pass' : 'warning'}>
                    {standalone.calibration.calibrated ? `${standalone.calibration.pixels_per_mm} px/mm` : 'UNCALIBRATED (PX ONLY)'}
                  </StatusPill>
                </div>
                <div style={{ height: 380, background: '#0d1520', display: 'flex', alignItems: 'center', justifyContent: 'center', borderRadius: 6 }}>
                  <img src={standalone.annotated_image_data_url} alt="Standalone wire trace" style={{ maxHeight: '100%', maxWidth: '100%', objectFit: 'contain' }} />
                </div>
              </section>

              <section className="panel">
                <div style={{ overflowX: 'auto', maxHeight: 400 }}>
                  <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 11 }}>
                    <thead>
                      <tr style={{ background: '#f8fafc', borderBottom: '1px solid var(--slate-200)', textAlign: 'left', color: 'var(--slate-600)' }}>
                        <th style={{ padding: '8px 12px' }}>Connection</th>
                        <th style={{ padding: '8px 10px' }}>Actual Traced Path (px)</th>
                        <th style={{ padding: '8px 10px' }}>Straight Euclidean (px)</th>
                        <th style={{ padding: '8px 10px' }}>Curve Ratio</th>
                        <th style={{ padding: '8px 10px' }}>Bends</th>
                        <th style={{ padding: '8px 12px' }}>Actual Length (mm)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {standalone.connections.map((c) => (
                        <tr key={c.connection_id} style={{ borderBottom: '1px solid #f1f5f9' }}>
                          <td style={{ padding: '8px 12px', fontWeight: 700 }}>{c.from_terminal} → {c.to_terminal}</td>
                          <td style={{ padding: '8px 10px', fontWeight: 700, color: '#0369a1' }}>{c.actual_path_length_px.toFixed(2)} px</td>
                          <td style={{ padding: '8px 10px', color: 'var(--slate-500)' }}>{c.straight_distance_px.toFixed(2)} px</td>
                          <td style={{ padding: '8px 10px' }}>{c.tortuosity.toFixed(3)}×</td>
                          <td style={{ padding: '8px 10px' }}>{c.bend_count}</td>
                          <td style={{ padding: '8px 12px', fontWeight: 700 }}>
                            {c.mm_available && c.actual_length_mm !== null ? `${c.actual_length_mm.toFixed(2)} mm` : 'Unavailable (Calibration required)'}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            </>
          ) : (
            <section className="panel" style={{ padding: 32, textAlign: 'center', color: 'var(--slate-600)' }}>
              Click <strong>Trace Any Image (Standalone)</strong> above to upload any wire harness image and automatically identify terminals and trace actual curved wire paths.
            </section>
          )}
        </div>
      )}
    </>
  )
}
