// The backend rejects state-changing requests without this header, which blocks cross-site form posts.
export const APP_HEADERS = {'X-Iscan-Request': '1'}

export async function request<T = void>(
  path: string, method = 'GET', data?: object,
  fallback = 'Could not complete the request. Check your settings and try again.',
): Promise<T> {
  const response = await fetch('/api/' + path, {
    method, cache: 'no-store',
    headers: data ? {...APP_HEADERS, 'Content-Type': 'application/json'} : APP_HEADERS,
    body: data ? JSON.stringify(data) : undefined,
  })
  if (!response.ok) {
    const error = await response.json().catch(() => null)
    const detail = typeof error?.detail === 'string' ? error.detail : ''
    throw new Error(detail || fallback)
  }
  if (response.status === 204) return undefined as T
  return response.json()
}

export function formatPrice(value: number | null) {
  if (value === null) return 'Cost unavailable'
  if (value > 0 && value < 0.000001) return 'Est. < $0.000001'
  return 'Est. $' + value.toFixed(6)
}
