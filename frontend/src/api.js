export async function api(path, options = {}) {
  const res = await fetch(path, {
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    ...options
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    // 会话过期 / 未登录时给出明确引导；登录、注册接口的 401 是「密码错误」，
    // 保留后端返回的具体原因。
    if (res.status === 401 && !path.includes('/auth/')) {
      throw new Error('登录已过期，请重新登录')
    }
    throw new Error(data.detail || `HTTP ${res.status}`)
  }
  return data
}

// Browser speech is lazy and inconsistent: Chromium loads the voice list
// asynchronously, `cancel()` immediately followed by `speak()` can drop the
// utterance, and a paused engine queues speech silently. Keep all of that in
// one place and report failure instead of leaving a dead button.
const speech = typeof window !== 'undefined' && 'speechSynthesis' in window
  ? window.speechSynthesis : null

// Kick off voice loading at import time so the list is usually ready by the
// first click. Every call re-reads getVoices(), so no listener is needed.
if (speech) {
  try { speech.getVoices() } catch { /* browser without speech support */ }
}

function englishVoice() {
  if (!speech) return null
  let voices = []
  try { voices = speech.getVoices() || [] } catch { return null }
  if (!voices.length) return null
  const en = voices.filter((v) => /^en([-_]|$)/i.test(v.lang || ''))
  if (!en.length) return null
  return en.find((v) => /^en[-_]?us$/i.test(v.lang) && v.localService)
    || en.find((v) => /^en[-_]?us$/i.test(v.lang))
    || en.find((v) => /^en[-_]?gb$/i.test(v.lang))
    || en[0]
}

/**
 * Speak one English word. `onState(state, message)` receives
 * 'playing' -> 'idle' on success, or 'error' with a Chinese explanation.
 */
export function playWord(text, onState) {
  const emit = (state, message = '') => {
    if (typeof onState === 'function') onState(state, message)
  }
  if (!text || !speech || typeof SpeechSynthesisUtterance === 'undefined') {
    emit('error', '当前浏览器不支持语音朗读，请用 Chrome 或 Edge 打开')
    return
  }

  const voice = englishVoice()
  let voices = []
  try { voices = speech.getVoices() || [] } catch { /* ignored */ }
  if (!voice && voices.length) {
    emit('error', '本机没有英文语音包，请在系统设置里安装英语语音后重试')
    return
  }

  if (speech.paused) speech.resume()

  const utter = new SpeechSynthesisUtterance(String(text))
  utter.lang = 'en-US'
  utter.rate = 0.9
  if (voice) utter.voice = voice

  let settled = false
  let startWatch = null
  let endWatch = null
  const finish = (state, message = '') => {
    if (settled) return
    settled = true
    clearTimeout(startWatch)
    clearTimeout(endWatch)
    emit(state, message)
  }
  utter.onstart = () => {
    clearTimeout(startWatch)
    endWatch = setTimeout(() => finish('error', '朗读超时，请重试'), 15000)
  }
  utter.onend = () => finish('idle')
  utter.onerror = (e) => {
    const reason = e && e.error
    const message = reason === 'not-allowed'
      ? '浏览器拦截了朗读，请再点一次按钮'
      : reason === 'no-speech' || reason === 'audio-capture'
        ? '没有检测到语音输出，请检查系统音量或语音包'
        : '朗读失败，请重试'
    finish('error', message)
  }

  emit('playing')
  const speak = () => {
    try { speech.speak(utter) }
    catch { finish('error', '朗读启动失败，请重试') }
  }
  // Only cancel when something is actually queued, and defer that case one
  // frame -- Chromium drops an utterance spoken in the same tick as cancel().
  if (speech.speaking || speech.pending) {
    speech.cancel()
    setTimeout(speak, 30)
  } else {
    speak()
  }
  startWatch = setTimeout(() => finish('error', '朗读没有启动，请检查浏览器语音设置'), 2500)
}

export const stageLabel = {
  learning: '学习中',
  memorized: '已学完',
  mastered: '已背熟'
}

export const roundName = {
  r1: 'R1 认词',
  r2: 'R2 听写',
  r3: 'R3 默写',
  r4: 'R4 英→中',
  r5: 'R5 中→英'
}
