import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react'
import { ACTIVE_IMAGE_URL, getActiveImageMetadata, resetActiveImage, uploadActiveImage } from '../services/api'

export interface LoadedImage {
  url: string
  imageSha256?: string
  name: string
  source: 'demo' | 'upload'
  size: number
  width: number | null
  height: number | null
}

interface InspectionContextType {
  image: LoadedImage | null
  setImage: React.Dispatch<React.SetStateAction<LoadedImage | null>>
  setImageBlob: (blob: Blob, name: string, source: LoadedImage['source']) => Promise<void>
  uploadActiveImageFile: (file: File) => Promise<void>
  reloadActiveImage: () => Promise<void>
  syncingActiveImage: boolean
  activeVersion: number
  imageLoading: boolean
  setImageLoading: React.Dispatch<React.SetStateAction<boolean>>
  error: string | null
  setError: React.Dispatch<React.SetStateAction<string | null>>
  handleReset: () => void
}

const InspectionContext = createContext<InspectionContextType | undefined>(undefined)

export function InspectionProvider({ children }: { children: React.ReactNode }) {
  const mutationInProgress = useRef(false)
  const imageGeneration = useRef(0)
  const objectUrlRef = useRef<string | null>(null)
  const [image, setImage] = useState<LoadedImage | null>(null)
  const [imageLoading, setImageLoading] = useState(false)
  const [syncingActiveImage, setSyncingActiveImage] = useState(false)
  const [activeVersion, setActiveVersion] = useState(1)
  const [error, setError] = useState<string | null>(null)

  const releaseObjectUrl = useCallback(() => {
    if (objectUrlRef.current) {
      URL.revokeObjectURL(objectUrlRef.current)
      objectUrlRef.current = null
    }
  }, [])

  const reloadActiveImage = useCallback(async () => {
    const generation = imageGeneration.current
    try {
      const meta = await getActiveImageMetadata()
      if (generation !== imageGeneration.current) return
      if (meta) {
        const version = Date.now()
        setImage({
          url: `${ACTIVE_IMAGE_URL}?v=${version}`,
          name: meta.filename,
          imageSha256: meta.image_sha256,
          source: meta.source,
          size: meta.size,
          width: meta.width,
          height: meta.height,
        })
        setActiveVersion(generation)
      } else {
        setImage(null)
      }
    } catch {
      // Silently ignore initialization error
    }
  }, [])

  useEffect(() => {
    void reloadActiveImage()
  }, [reloadActiveImage])

  useEffect(() => {
    return () => releaseObjectUrl()
  }, [releaseObjectUrl])


  const setImageBlob = useCallback(async (blob: Blob, name: string, source: LoadedImage['source']) => {
    if (mutationInProgress.current) return
    mutationInProgress.current = true
    const generation = ++imageGeneration.current
    releaseObjectUrl()
    const localUrl = URL.createObjectURL(blob)
    objectUrlRef.current = localUrl
    setImage({ url: localUrl, name, source, size: blob.size, width: null, height: null })
    setError(null)
    setSyncingActiveImage(true)

    try {
      if (source === 'upload') {
        const meta = await uploadActiveImage(blob, name)
        const version = Date.now()
        setImage({
          url: `${ACTIVE_IMAGE_URL}?v=${version}`,
          name: meta.filename,
          imageSha256: meta.image_sha256,
          source: 'upload',
          size: meta.size,
          width: meta.width,
          height: meta.height,
        })
        setActiveVersion(generation)
      } else {
        await resetActiveImage()
        const meta = await getActiveImageMetadata()
        const version = Date.now()
        setImage({
          url: `${ACTIVE_IMAGE_URL}?v=${version}`,
          name: meta?.filename ?? name,
          imageSha256: meta?.image_sha256,
          source: 'demo',
          size: meta?.size ?? blob.size,
          width: meta?.width ?? null,
          height: meta?.height ?? null,
        })
        setActiveVersion(generation)
      }
    } catch (err) {
      setImage(null)
      setError(err instanceof Error ? err.message : 'Failed to sync image to backend.')
    } finally {
      mutationInProgress.current = false
      setSyncingActiveImage(false)
    }
  }, [releaseObjectUrl])

  const uploadActiveImageFile = useCallback(async (file: File) => {
    await setImageBlob(file, file.name, 'upload')
  }, [setImageBlob])

  const handleReset = useCallback(() => {
    if (mutationInProgress.current) return
    mutationInProgress.current = true
    imageGeneration.current++
    releaseObjectUrl()
    setImage(null)
    setError(null)
    setImageLoading(false)
    setSyncingActiveImage(true)
    void resetActiveImage()
      .then(() => reloadActiveImage())
      .catch((err: unknown) => setError(err instanceof Error ? err.message : "Failed to reset image."))
      .finally(() => {
        mutationInProgress.current = false
        setSyncingActiveImage(false)
      })
  }, [releaseObjectUrl, reloadActiveImage])

  const value: InspectionContextType = {
    image,
    setImage,
    setImageBlob,
    uploadActiveImageFile,
    reloadActiveImage,
    syncingActiveImage,
    activeVersion,
    imageLoading,
    setImageLoading,
    error,
    setError,
    handleReset,
  }

  return (
    <InspectionContext.Provider value={value}>
      {children}
    </InspectionContext.Provider>
  )
}

export function useInspection(): InspectionContextType {
  const context = useContext(InspectionContext)
  if (!context) {
    throw new Error('useInspection must be used within an InspectionProvider')
  }
  return context
}
