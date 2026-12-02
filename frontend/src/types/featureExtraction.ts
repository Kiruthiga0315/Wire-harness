export interface ImageDimensions {
  width: number
  height: number
  channels: number
}

export interface BoundingBox {
  x: number
  y: number
  width: number
  height: number
}

export interface EdgeStatistics {
  total_edge_pixels: number
  edge_density: number
  boundary_edge_pixels: number
  filtered_background_edges: number
}

export interface ContourDescriptor {
  contour_id: number
  area: number
  perimeter: number
  bounding_box: BoundingBox
  aspect_ratio: number
  solidity: number
  extent: number
  is_internal: boolean
  hierarchy_level: number
}

export interface MainHarnessContour {
  area: number
  perimeter: number
  bounding_box: BoundingBox
  aspect_ratio: number
  solidity: number
  extent: number
  center_x: number
  center_y: number
}

export interface ContourInformation {
  total_contours: number
  external_contours_count: number
  internal_contours_count: number
  main_harness_contour?: MainHarnessContour | null
  significant_contours: ContourDescriptor[]
}

export interface EndpointCandidate {
  id: string
  x: number
  y: number
  tangent_angle_deg: number
  connection_degree: number
}

export interface JunctionCandidate {
  id: string
  x: number
  y: number
  branch_count: number
  is_simple_crossing: boolean
  is_uncertain?: boolean
  branch_angles_deg: number[]
}

export interface BranchFeature {
  branch_id: string
  start_node: string
  end_node: string
  path_length_pixels: number
  straight_distance_pixels: number
  straightness_ratio: number
  orientation_deg: number
  mean_curvature: number
  max_bend_angle_deg: number
  estimated_width_pixels?: number
  compact_path: number[][]
}

export interface SkeletonFeatures {
  total_wire_length_pixels: number
  uncalibrated: boolean
  skeleton_pixel_count: number
  endpoint_candidates: EndpointCandidate[]
  junction_candidates: JunctionCandidate[]
  branches: BranchFeature[]
}

export interface CandidateRegionForPartId {
  candidate_type: 'TERMINAL_CANDIDATE' | 'JOINT_CANDIDATE' | 'CONNECTOR_CANDIDATE'
  associated_node_id: string
  bounding_box: BoundingBox
  local_area: number
  local_aspect_ratio: number
  note: string
}

export interface PairwiseDistance {
  from_node: string
  to_node: string
  distance_pixels: number
}

export interface GeometricFeatures {
  mean_branch_straightness: number
  max_bend_angle_deg: number
  total_detected_joints: number
  total_detected_terminals: number
  mean_estimated_wire_width_pixels?: number
  pairwise_feature_distances: PairwiseDistance[]
}

export interface FeatureVisualizations {
  computational_skeleton?: string
  // 10 Diagnostic Engineering Views
  original_image?: string | null
  preprocessed_image?: string | null
  segmentation_overlay?: string | null
  binary_mask?: string | null
  isolated_harness?: string | null
  contour_visualization?: string | null
  skeleton_visualization?: string | null
  endpoints_junctions_visualization?: string | null
  branch_paths_visualization?: string | null
  feature_extraction_results?: string | null

  // Backward compatibility
  original_preprocessed?: string | null
  edge_map?: string | null
  keypoint_junction_visualization?: string | null
  combined_overlay?: string | null
}

export interface QualityControlSummary {
  quality_status: 'PASS' | 'REVIEW' | 'REJECT'
  segmentation_confidence: number | null
  image_quality_status: string
  detected_components_count: number
  endpoints_count: number
  junction_candidates_count: number
  branches_count: number
  uncertain_junctions_count: number
  extraction_warnings: string[]
  reasons_for_review_or_reject: string[]
}

export interface FeatureExtractionResponse {
  mask_sha256?: string
  wire_colors: { name: string; pixel_count: number; status: string }[]
  analysis_id: string
  image_sha256: string
  source_filename: string
  acquisition_source: string
  operating_mode: string
  processing_version: string
  model_identity: string | null
  reference_revision: string | null
  measurement_uncertainty: number | null
  processing_state: 'FAILED' | 'REVIEW_REQUIRED' | 'COMPLETED'
  production_release_eligible: false
  calibration_status: string
  checkpoint_projection_status: string
  rotation_applied_deg: number
  image_dimensions: ImageDimensions
  edge_statistics: EdgeStatistics
  contour_information: ContourInformation
  skeleton_features: SkeletonFeatures
  candidate_regions_for_part_id: CandidateRegionForPartId[]
  geometric_features: GeometricFeatures
  visualizations?: FeatureVisualizations | null
  quality_control?: QualityControlSummary | null
  model_status?: string
  processing_time_ms: number
  warnings: string[]
  errors: string[]
}
