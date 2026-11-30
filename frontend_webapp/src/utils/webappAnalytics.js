const STORAGE_KEY = 'kp_webapp_analytics_session'
const MAX_BATCH = 20

function getSessionId() {
  try {
    let id = sessionStorage.getItem(STORAGE_KEY)
    if (!id) {
      id = crypto.randomUUID()
      sessionStorage.setItem(STORAGE_KEY, id)
    }
    return id
  } catch (_) {
    return crypto.randomUUID()
  }
}

export function startWebAppAnalytics(router, initData = '') {
  if (window.IS_ADMIN_DASHBOARD || window.__webappAnalytics) return () => {}

  const sessionId = getSessionId()
  const queue = []
  let currentRoute = router.currentRoute.value.path
  let routeStartedAt = performance.now()
  let activeSince = document.visibilityState === 'visible' ? performance.now() : null
  let activeMs = 0
  let flushTimer
  let ended = false

  const push = (event) => {
    if (ended) return
    queue.push({ ...event, route: String(event.route || currentRoute).slice(0, 255) })
    if (queue.length >= MAX_BATCH) flush()
    else if (!flushTimer) flushTimer = setTimeout(flush, 5000)
  }

  const body = (events) => JSON.stringify({ session_id: sessionId, init_data: initData, events })
  const flush = (useBeacon = false) => {
    clearTimeout(flushTimer)
    flushTimer = null
    if (!queue.length) return
    if (useBeacon && navigator.sendBeacon) {
      while (queue.length) {
        const events = queue.splice(0, MAX_BATCH)
        navigator.sendBeacon('/api/webapp/analytics/', new Blob([body(events)], { type: 'application/json' }))
      }
      return
    }
    const events = queue.splice(0, MAX_BATCH)
    const payload = body(events)
    fetch('/api/webapp/analytics/', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...(initData ? { Authorization: `Bearer ${initData}` } : {}) },
      body: payload,
      keepalive: true
    }).catch(() => { queue.unshift(...events) })
  }

  const markRoute = (to, from) => {
    const now = performance.now()
    if (from && from !== to) {
      push({ type: 'screen_view', route: from, duration_ms: Math.round(now - routeStartedAt) })
    }
    currentRoute = to
    routeStartedAt = now
    push({ type: 'screen_view', route: to })
  }
  const removeRouteHook = router.afterEach((to, from) => markRoute(to.path, from.path))
  const onClick = (event) => {
    const el = event.target?.closest?.('button, a, [role="button"], .clickable, .li-clickable, .tab, .grid-item-wrap, .hist-item, .person-pill, .genre-pill, .btn-primary, .theme-btn, .share-btn, .wl-edit-btn, .vt-btn, .bn-btn, .legend-item, .bar-item-wrap')
    if (!el) return
    const tag = el.tagName?.toLowerCase() || 'element'
    const id = el.getAttribute('data-analytics') || el.id || ''
    const classes = typeof el.className === 'string' ? el.className.split(/\s+/).filter(Boolean).slice(0, 2).join('.') : ''
    push({ type: 'click', target: `${tag}${id ? `#${id}` : ''}${classes ? `.${classes}` : ''}`.slice(0, 100) })
  }
  const onVisibility = () => {
    const now = performance.now()
    if (document.visibilityState === 'hidden' && activeSince !== null) {
      activeMs += now - activeSince
      activeSince = null
      push({ type: 'screen_view', route: currentRoute, duration_ms: Math.round(now - routeStartedAt) })
      flush(true)
    } else if (document.visibilityState === 'visible' && activeSince === null) {
      activeSince = now
      routeStartedAt = now
    }
  }
  const onPageHide = () => {
    if (activeSince !== null) activeMs += performance.now() - activeSince
    push({ type: 'session_end', duration_ms: Math.round(activeMs) })
    ended = true
    flush(true)
  }

  push({ type: 'app_open' })
  push({ type: 'screen_view', route: currentRoute })
  document.addEventListener('click', onClick, true)
  document.addEventListener('visibilitychange', onVisibility)
  window.addEventListener('pagehide', onPageHide)

  const trackApi = (method, endpoint, durationMs, status, ok) => {
    const safeEndpoint = String(endpoint).split('?')[0].replace(/\/\d+(?=\/|$)/g, '/:id').slice(0, 160)
    push({ type: 'api_request', target: safeEndpoint, metadata: { method, duration_ms: Math.round(durationMs), status, ok } })
  }
  const uiStarted = new Map()
  const trackUi = (target, opened) => {
    const safeTarget = String(target).slice(0, 100)
    if (opened) {
      uiStarted.set(safeTarget, performance.now())
      push({ type: 'ui_open', target: safeTarget })
    } else {
      const startedAt = uiStarted.get(safeTarget)
      uiStarted.delete(safeTarget)
      push({ type: 'ui_close', target: safeTarget, duration_ms: startedAt === undefined ? null : Math.round(performance.now() - startedAt) })
    }
  }
  window.__webappAnalytics = { trackApi, trackUi }
  const initialModal = router.currentRoute.value.query.modal
  if (initialModal) trackUi(`modal:${String(initialModal).slice(0, 70)}`, true)

  return () => {
    removeRouteHook()
    document.removeEventListener('click', onClick, true)
    document.removeEventListener('visibilitychange', onVisibility)
    window.removeEventListener('pagehide', onPageHide)
    clearTimeout(flushTimer)
    delete window.__webappAnalytics
  }
}
