import type { HealthResponse } from '../types/system'
import type { FeatureExtractionResponse } from '../types/featureExtraction'
import type { HarnessVerdict } from '../types/rules'

export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? ''

export const ACTIVE_IMAGE_URL = `${API_BASE_URL}/api/test-images/active`

export interface ActiveImageMetadata {
  image_sha256: string
  filename: string
  content_type: string
  width: number
  height: number
  size: number
  source: 'demo' | 'upload'
}

export async function uploadActiveImage(file: File | Blob, filename?: string): Promise<ActiveImageMetadata> {
  try {
    const formData = new FormData()
    const name = filename || (file instanceof File ? file.name : 'upload.png')
    formData.append('file', file, name)

    const response = await fetch(`${API_BASE_URL}/api/test-images/active`, {
      method: 'POST',
      body: formData,
    })
    if (!response.ok) {
      let message = 'Image upload failed.'
      try {
        const errorData = await response.json() as { detail?: string }
        if (errorData.detail) message = errorData.detail
      } catch {
        // Fallback message
      }
      throw new ApiError(message, response.status)
    }
    return (await response.json()) as ActiveImageMetadata
  } catch (error) {
    if (error instanceof ApiError) throw error
    throw new ApiError('Failed to upload test image to inspection server.')
  }
}

export async function resetActiveImage(): Promise<void> {
  try {
    await fetch(`${API_BASE_URL}/api/test-images/active`, { method: 'DELETE' })
  } catch {
    // Graceful fallback
  }
}

export async function getActiveImageMetadata(signal?: AbortSignal): Promise<ActiveImageMetadata | null> {
  try {
    const response = await fetch(`${API_BASE_URL}/api/test-images/active/metadata`, { signal })
    if (!response.ok) return null
    return (await response.json()) as ActiveImageMetadata
  } catch {
    return null
  }
}

export class ApiError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message)
    this.name = 'ApiError'
  }
}

export async function getHealth(signal?: AbortSignal): Promise<HealthResponse> {
  try {
    const response = await fetch(`${API_BASE_URL}/api/health`, { signal })
    if (!response.ok) {
      throw new ApiError('The inspection server returned an unexpected response.', response.status)
    }
    return (await response.json()) as HealthResponse
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    if (error instanceof ApiError) throw error
    throw new ApiError('Inspection server unavailable. Check that the backend is running.')
  }
}

export async function runFeatureExtraction(imageHash: string, signal: AbortSignal): Promise<FeatureExtractionResponse> {
  try {
    const response = await fetch(`${API_BASE_URL}/api/engineering/feature-extraction?expected_image_sha256=${encodeURIComponent(imageHash)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
      signal,
    })
    if (!response.ok) {
      throw new ApiError('Feature extraction failed.', response.status)
    }
    return (await response.json()) as FeatureExtractionResponse
  } catch (error) {
    if (error instanceof ApiError) throw error
    throw new ApiError('Failed to execute feature extraction pipeline.')
  }
}

export interface ReferenceIdentity {
  product: string
  part_number: string
  drawing_revision: string
  reference_revision: string
  approval_state: string
}

export function referenceRevisionPath(reference: ReferenceIdentity): string {
  return '/api/reference-revisions/' + [reference.product, reference.part_number, reference.drawing_revision, reference.reference_revision].map(encodeURIComponent).join('/')
}

export async function listReferenceRevisions(signal?: AbortSignal): Promise<ReferenceIdentity[]> {
  const response = await fetch(`${API_BASE_URL}/api/reference-revisions`, { signal })
  if (!response.ok) throw new Error('Recipe catalogue unavailable.')
  return response.json()
}

export async function readReferenceRevision(reference: ReferenceIdentity, signal?: AbortSignal): Promise<{ configuration: Record<string, unknown> }> {
  const response = await fetch(API_BASE_URL + referenceRevisionPath(reference), { signal })
  if (!response.ok) throw new Error('Reference revision unavailable.')
  return response.json()
}

export async function inspectReferenceRevision(reference: ReferenceIdentity, jobId: string, file: File | null,
  capture?: { metadata: string; editorToken: string },
): Promise<HarnessVerdict> {
  const body = new FormData()
  body.set('registry_product', reference.product)
  body.set('registry_part', reference.part_number)
  body.set('registry_drawing', reference.drawing_revision)
  body.set('registry_revision', reference.reference_revision)
  body.set('job_id', jobId)
  if (file) body.set('file', file)
  else body.set('demo_sample', 'true')
  if (capture && file) {
    const metadata = JSON.parse(capture.metadata)
    const imageHash = await crypto.subtle.digest('SHA-256', await file.arrayBuffer())
    metadata.image_sha256 ??= Array.from(new Uint8Array(imageHash), byte => byte.toString(16).padStart(2, '0')).join('')
    body.append('capture_registration_json', JSON.stringify(metadata))
  }
  const response = await fetch(`${API_BASE_URL}/api/rules/evaluate/upload`, { method: 'POST', body, headers: capture?.editorToken ? { Authorization: `Bearer ${capture.editorToken}` } : undefined })
  const payload = await response.json()
  if (!response.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : payload.detail?.message ?? 'Inspection unavailable.')
  return payload
}
