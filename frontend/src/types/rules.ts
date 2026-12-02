export type RuleSeverity = 'CRITICAL' | 'MAJOR' | 'MINOR' | 'UNCLASSIFIED'
export type RuleStatus = 'PASS' | 'FAIL' | 'REVIEW' | 'NOT_EVALUATED' | 'NOT_APPLICABLE' | 'WAIVED'
export type HarnessVerdictType = 'ACCEPT' | 'REJECT' | 'HOLD'
export type CheckSheetItemState = 'OK' | 'NG' | 'CORRECTED'
export type BranchType = 'W' | 'X' | 'T' | 'Y' | 'V'

export interface EvidenceRef {
  name: string
  value: unknown
  source: string
  timestamp?: string
  confidence?: number
  bounding_box?: [number, number, number, number]
  metadata?: Record<string, unknown>
}

export interface RuleResult {
  rule_id: string
  family: string
  name: string
  source_doc: string
  severity: RuleSeverity
  status: RuleStatus
  mandatory: boolean
  expected?: unknown
  actual?: unknown
  tolerance?: unknown
  deviation?: unknown
  dimension?: {
    checkpoint_id: string
    measurement_category: string | null
    nominal_mm: number | null
    actual_mm: number | null
    effective_lower_limit_mm: number | null
    upper_limit_mm: number | null
    deviation_mm: number | null
    measurement_uncertainty: number | null
    tolerance_source: string
    source_revision: string | null
    calibration_method: string
    calibration_validity: boolean
    evidence_status: string
    applicable_additional_constraints: string | null
  }
  evidence_refs: EvidenceRef[]
  reason: string
  reaction_plan?: string
}

export interface CheckSheetEntry {
  first_piece: CheckSheetItemState
  last_piece: CheckSheetItemState
  notes?: string
}

export interface FinalAssemblyCheckSheetInput {
  shift: string
  date: string
  part_no: string
  associate_name: string
  e_code: string
  total_production_qty: number
  label_serial_from: number
  label_serial_to: number
  label_serial_scrapped: number
  checks: Record<string, CheckSheetEntry>
}

export interface BranchTapingInput {
  branch_id: string
  branch_type: BranchType
  laps?: number
  cycle_time_seconds?: number
  cross_taping_present: boolean
  excess_taping: boolean
  loose_taping: boolean
  step_laps?: number
  completion_laps?: number
  extension_mm?: number
}

export interface OperatorAttestation {
  user_id: string
  user_name: string
  timestamp: string
  attested: boolean
  notes: string
}

export interface OperatorInput {
  check_sheet?: FinalAssemblyCheckSheetInput
  branch_taping?: BranchTapingInput[]
  master_sample_status?: 'OK' | 'NG' | 'EXPIRED'
  attestations?: Record<string, OperatorAttestation>
  dsi_test_result?: Record<string, unknown>
}

export interface HarnessVerdict {
  persistence_status: string
  production_release_eligible: boolean
  checkpoint_evidence?: {
    registration: string
    transformation?: { method: string } | null
    calibration?: { status: string } | null
    projection_rejections?: { checkpoint_id: string; reason: string }[]
    registration_diagnostics?: { attempts: { method: string | null; reasons: string[] }[] } | null
    marked_image: string | null
    notes: string[]
    branches: { branch_id: string; path_length_pixels: number }[]
    mask_occupied_percentage: number | null
    observations: {
      checkpoint_id: string
      expected_value: number | null
      detected_value: number | null
      unit: string
      status: string
      message: string
      foreground_pixels: number | null
      pixel_observation?: { kind: string; value: number | boolean; units: string } | null
    }[]
  }
  verdict_id: string
  timestamp: string
  verdict: HarnessVerdictType
  variant: string
  part_no: string
  rule_pack_version: string
  calibration_provenance: string
  image_hash: string
  rule_results: RuleResult[]
  summary: {
    PASS: number
    FAIL: number
    REVIEW: number
    NOT_EVALUATED: number
    WAIVED: number
    TOTAL: number
    CRITICAL_FAIL?: number
    MAJOR_FAIL?: number
    MINOR_FAIL?: number
  }
  reaction_plan: string
  reasons: string[]
}

export interface RuleEvaluationRequest {
  variant: string
  part_no: string
  use_active_image: boolean
  image_base64?: string
  operator_input?: OperatorInput
}
