/**
 * telegram-web-app.js is loaded by an inline script in index.html on Mini App paths only
 * (it stores a never-rejecting promise in `window.__telegramWebAppScript`).
 * Resolves immediately when there is no such promise (regular portal pages).
 */
export function waitForTelegramScript(): Promise<void> {
  const pending = typeof window !== 'undefined' ? window.__telegramWebAppScript : undefined
  if (!pending) return Promise.resolve()
  // Defensive: even if the promise rejects, rendering must go on.
  return pending.then(
    () => undefined,
    () => undefined,
  )
}
