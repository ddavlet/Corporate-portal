import { getTelegramWebAppStartParam } from './tgPaymentApprovalId'

/** One start_param format → Mini App path. Add a resolver here for a new deep link; callers stay as they are. */
type StartParamResolver = (startParam: string) => string | null

const RESOLVERS: StartParamResolver[] = [
  (sp) => {
    const m = /^autoreq[_-]?(\d+)$/i.exec(sp)
    return m && Number(m[1]) > 0 ? `/tg/card-auto-request?request_id=${Number(m[1])}` : null
  },
]

export function resolveStartParamRoute(startParam: string): string | null {
  const sp = (startParam || '').trim()
  if (!sp) return null
  for (const resolve of RESOLVERS) {
    const path = resolve(sp)
    if (path) return path
  }
  return null
}

let consumed = false

/** Deep-link path for this Mini App launch, returned once: going back to the home screen stays there. */
export function takeStartParamRoute(): string | null {
  if (consumed) return null
  consumed = true
  return resolveStartParamRoute(getTelegramWebAppStartParam())
}

export function resetStartParamRouteForTests(): void {
  consumed = false
}
