import { afterEach, describe, expect, it } from 'vitest'
import { resetStartParamRouteForTests, resolveStartParamRoute, takeStartParamRoute } from './tgStartParamRoute'

describe('resolveStartParamRoute', () => {
  it('maps autoreq_<id> to the review screen', () => {
    expect(resolveStartParamRoute('autoreq_5821')).toBe('/tg/card-auto-request?request_id=5821')
  })

  it('ignores unknown or empty params', () => {
    expect(resolveStartParamRoute('')).toBeNull()
    expect(resolveStartParamRoute('req_5')).toBeNull()
    expect(resolveStartParamRoute('autoreq_0')).toBeNull()
  })
})

describe('takeStartParamRoute', () => {
  afterEach(() => {
    resetStartParamRouteForTests()
    delete (window as { Telegram?: unknown }).Telegram
  })

  it('returns the deep link only once per launch', () => {
    ;(window as { Telegram?: unknown }).Telegram = { WebApp: { initDataUnsafe: { start_param: 'autoreq_7' } } }
    expect(takeStartParamRoute()).toBe('/tg/card-auto-request?request_id=7')
    expect(takeStartParamRoute()).toBeNull()
  })
})
