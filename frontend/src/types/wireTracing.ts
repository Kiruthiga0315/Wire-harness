export interface WireCalibrationInfo {
  calibrated: boolean
  mm_available: boolean
  pixels_per_mm: number | null
  method: string
  validated: boolean
  validation_note: string
}

export interface WireRegistrationInfo {
  method: string
  confidence: number
  scale: number
  inliers: number
}

export interface TracedTerminal {
  terminal_id: string
  centre_x: number
  centre_y: number
  snapped_skeleton_x: number
  snapped_skeleton_y: number
  source: string
  confidence: number
  connected_terminals: string[]
  connected_wire_ids: string[]
  golden_terminal_id?: string | null
  golden_x?: number | null
  golden_y?: number | null
}

export interface TracedWireConnection {
  connection_id: string
  from_terminal: string
  to_terminal: string
  actual_path_length_px: number
  straight_distance_px: number
  tortuosity: number
  bend_count: number
  actual_length_mm: number | null
  mm_available: boolean
  bridged: boolean
  bridge_gap_px: number
  path_points: number[][]
  confirmed_manual_mm?: number | null
  manual_disagreement_mm?: number | null
  needs_engineer_review?: boolean
  status: string
}

export interface WireGraphMetrics {
  total_wire_length_pixels: number
  terminal_count: number
  connection_count: number
  traced_connection_count: number
  junction_count: number
  branch_count: number
  endpoint_count: number
  occupied_percentage: number
}

export interface GoldenWireDatabase {
  database_version: string
  generated_at: string
  image_filename: string
  stored_image_file: string
  image_width: number
  image_height: number
  image_sha256: string
  calibration: WireCalibrationInfo
  graph_metrics: WireGraphMetrics
  terminals: TracedTerminal[]
  connections: TracedWireConnection[]
  preserved_manual_measurements?: Array<{
    terminal_id: string
    node_id: string | null
    confirmed_manual_mm: number
    tolerance_mm: number | null
    status: string
  }>
  annotated_image_data_url: string
  skeleton_image_data_url: string
}

export interface StandaloneWireAnalysis {
  filename: string
  image_width: number
  image_height: number
  image_sha256: string
  calibration: WireCalibrationInfo
  registration: WireRegistrationInfo
  graph_metrics: WireGraphMetrics
  terminals: TracedTerminal[]
  connections: TracedWireConnection[]
  annotated_image_data_url: string
  skeleton_image_data_url: string
  mask_image_data_url: string
}

export interface WireComparisonRow {
  connection_id: string
  connection_label: string
  from_terminal: string
  to_terminal: string
  golden_length_px: number
  golden_length_mm: number | null
  golden_straight_px: number
  new_length_px: number
  new_length_mm: number | null
  new_straight_px: number
  difference_px: number | null
  difference_mm: number | null
  percentage_deviation: number | null
  tolerance_mm: number | null
  mm_available: boolean
  tortuosity: number | null
  bend_count: number
  bridged: boolean
  status: 'PASS' | 'FAIL' | 'MISSING_WIRE' | 'UNCALIBRATED' | 'REVIEW' | string
}

export interface WireComparisonResponse {
  comparison_id: string
  timestamp: string
  overall_status: string
  test_filename: string
  test_image_width: number
  test_image_height: number
  golden_filename: string
  golden_image_width: number
  golden_image_height: number
  calibration: WireCalibrationInfo
  golden_calibration: WireCalibrationInfo
  registration: WireRegistrationInfo
  summary: {
    total_connections: number
    passed_count: number
    failed_count: number
    review_or_uncalibrated_count: number
    detected_terminals_count: number
    golden_terminals_count: number
  }
  comparison_table: WireComparisonRow[]
  test_terminals: TracedTerminal[]
  test_connections: TracedWireConnection[]
  graph_metrics: WireGraphMetrics
  annotated_image_data_url: string
  golden_annotated_image_data_url: string
  skeleton_image_data_url: string
  mask_image_data_url: string
}
