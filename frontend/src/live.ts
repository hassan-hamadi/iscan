import { useCallback, useEffect, useState } from 'react'
import { request } from './api'

export type StreamName = 'review-events' | 'evidence-events'

export function useProjectStream(projectId: number, stream: StreamName) {
  const [tick, setTick] = useState(0)
  const [offline, setOffline] = useState(false)

  useEffect(() => {
    let timer: number | undefined
    const bump = () => setTick(t => t + 1)
    const events = new EventSource(`/api/projects/${projectId}/${stream}`)
    events.onmessage = () => {
      window.clearInterval(timer)
      timer = undefined
      setOffline(false)
      bump()
    }
    events.onerror = () => {
      setOffline(true)
      if (timer === undefined) {
        bump()
        timer = window.setInterval(bump, 5000)
      }
    }
    return () => {
      events.close()
      window.clearInterval(timer)
    }
  }, [projectId, stream])

  const refresh = useCallback(() => setTick(t => t + 1), [])
  return {tick, offline, refresh}
}

export function useLiveResource<T>(path: string, projectId: number, stream: StreamName) {
  const {tick, offline} = useProjectStream(projectId, stream)
  const [data, setData] = useState<T>()
  const [error, setError] = useState('')

  useEffect(() => {
    if (tick === 0) return
    let cancelled = false
    request<T>(path)
      .then(payload => {
        if (!cancelled) {
          setData(payload)
          setError('')
        }
      })
      .catch(err => {
        if (!cancelled) {
          setData(undefined)
          setError((err as Error).message)
        }
      })
    return () => { cancelled = true }
  }, [path, tick])

  return {path, data, error, offline}
}
