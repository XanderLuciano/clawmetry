import { z } from 'zod'

/**
 * Error thrown when an API response fails Zod validation.
 *
 * We throw (rather than silently returning raw data) so that schema drift
 * between the Flask backend and the frontend is never swallowed — a feature
 * page gets a typed, inspectable error it can render as a "data shape
 * changed" banner.
 */
export class ApiValidationError extends Error {
  readonly path: string
  readonly issues: readonly z.ZodIssue[]

  constructor(path: string, error: z.ZodError) {
    super(`API response for "${path}" failed schema validation`)
    this.name = 'ApiValidationError'
    this.path = path
    this.issues = error.issues
  }
}

export interface UseApiRequestOptions {
  query?: Record<string, string | number | boolean | undefined>
  headers?: Record<string, string>
  signal?: AbortSignal
}

export interface UseApi {
  /** Base URL for API calls (from runtimeConfig.public.apiBase). */
  apiBase: string
  /**
   * GET a path and parse the response body through the provided Zod schema.
   * Returns the typed, validated data or throws `ApiValidationError` (or the
   * underlying `$fetch` error for network/HTTP failures).
   */
  get: <S extends z.ZodType>(
    path: string,
    schema: S,
    options?: UseApiRequestOptions
  ) => Promise<z.infer<S>>
}

/**
 * Parse an `unknown` payload through a schema, returning the narrowed type or
 * throwing a typed `ApiValidationError`. Shared by `useApi` and callable
 * directly where a page receives raw JSON (e.g. SSE frames) and wants the same
 * guarantee.
 */
export function parseOrThrow<S extends z.ZodType>(
  path: string,
  schema: S,
  raw: unknown
): z.infer<S> {
  const result = schema.safeParse(raw)
  if (!result.success) {
    throw new ApiValidationError(path, result.error)
  }
  return result.data
}

export function useApi(): UseApi {
  const config = useRuntimeConfig()
  const apiBase: string = config.public.apiBase

  async function get<S extends z.ZodType>(
    path: string,
    schema: S,
    options: UseApiRequestOptions = {}
  ): Promise<z.infer<S>> {
    // `$fetch<unknown>`: the wire value is treated as `unknown` until the Zod
    // schema narrows it — no `any` passes through this boundary.
    const raw: unknown = await $fetch<unknown>(path, {
      baseURL: apiBase,
      query: options.query,
      headers: options.headers,
      signal: options.signal
    })
    return parseOrThrow(path, schema, raw)
  }

  return { apiBase, get }
}
