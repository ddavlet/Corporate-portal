import { afterEach, describe, expect, it } from 'vitest'
import { waitForTelegramScript } from './telegramScript'

afterEach(() => {
  delete window.__telegramWebAppScript
})

describe('waitForTelegramScript', () => {
  it('resolves immediately when the script was not requested', async () => {
    await expect(waitForTelegramScript()).resolves.toBeUndefined()
  })

  it('waits for the script promise', async () => {
    let release!: () => void
    window.__telegramWebAppScript = new Promise<void>((resolve) => {
      release = resolve
    })
    let done = false
    const waiting = waitForTelegramScript().then(() => {
      done = true
    })
    await Promise.resolve()
    await Promise.resolve()
    expect(done).toBe(false)
    release()
    await waiting
    expect(done).toBe(true)
  })

  it('does not fail when the script promise rejects', async () => {
    window.__telegramWebAppScript = Promise.reject(new Error('network'))
    await expect(waitForTelegramScript()).resolves.toBeUndefined()
  })
})
