<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { api, playWord } from '../api.js'
import { store, refreshHeader as onChanged, loadTodayStats, goTab } from '../store.js'
import ConfirmDialog from './ConfirmDialog.vue'

const stats = ref({ due: 0, pool: 0, mastered: 0 })
const state = ref(null)
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const input = ref('')
const shownAnswer = ref('')
const revealed = ref(false)
const correctFlash = ref(false)
let flashTimer = null
const confirmKnown = ref(false)
// 发音失败要在按钮旁给出可见原因，不能只是没声音。
const playState = ref('idle')
const playMsg = ref('')

const subStepLabel = computed(() => {
  const s = state.value?.sub_step
  return s === 1 ? '① 认不认识' : s === 2 ? '② 听音默写' : s === 3 ? '③ 汉译英默写' : ''
})
const progressText = computed(() => {
  const s = state.value
  if (!s) return ''
  return `第 ${(s.review_stage || 0) + 1} 次复习`
})

function speak(text) {
  playState.value = 'playing'
  playMsg.value = ''
  playWord(text, (state, message) => {
    playState.value = state
    playMsg.value = message || ''
  })
}
function playLabel(base) {
  if (playState.value === 'playing') return '播放中…'
  if (playState.value === 'error') return '播放失败 · 重试'
  return base
}

function resetTransient() {
  input.value = ''
  shownAnswer.value = ''
  revealed.value = false
  playState.value = 'idle'
  playMsg.value = ''
}
function onInput() {
  if (shownAnswer.value) shownAnswer.value = ''
}

function onProgressChange() {
  onChanged()
  loadTodayStats()
}

async function loadStats() {
  stats.value = await api('/api/review/stats')
}
async function loadReview() {
  state.value = await api('/api/state?mode=review')
  resetTransient()
}
async function refresh() {
  loading.value = true
  error.value = ''
  try {
    await Promise.all([loadStats(), loadReview()])
  } catch (e) { error.value = e.message }
  finally { loading.value = false }
}

async function applyState(s) {
  state.value = s
  resetTransient()
  await loadStats()
  onProgressChange()
}

async function submit(payload) {
  if (busy.value || !state.value?.progress_id) return
  busy.value = true
  error.value = ''
  const stepBefore = state.value?.sub_step
  try {
    const r = await api('/api/answer', {
      method: 'POST',
      body: JSON.stringify({ progress_id: state.value.progress_id, ...payload })
    })
    if (r.reveal) { revealed.value = true; busy.value = false; return }
    if (r.correct === false) { shownAnswer.value = r.answer; input.value = ''; busy.value = false; return }
    // 听写/默写答对：先给出「默写正确」反馈，再进入下一步。
    const wasSpell = stepBefore === 2 || stepBefore === 3
    if (wasSpell && r.state) {
      correctFlash.value = true
      flashTimer = setTimeout(async () => {
        try {
          await applyState(r.state)
        } catch (e) {
          error.value = e.message
        } finally {
          correctFlash.value = false
          busy.value = false
        }
      }, 650)
      return
    }
    await applyState(r.state)
    busy.value = false
  } catch (e) {
    error.value = e.message
    busy.value = false
  }
}

// 「熟知」：这个词我已经会了，直接标记背熟，从复习队列移除。
async function markKnown() {
  if (busy.value || !state.value?.progress_id) return
  confirmKnown.value = false
  busy.value = true
  error.value = ''
  try {
    await api('/api/word/known', {
      method: 'POST',
      body: JSON.stringify({ progress_id: state.value.progress_id })
    })
    state.value = await api('/api/state?mode=review')
    resetTransient()
    await loadStats()
    onProgressChange()
  } catch (e) { error.value = e.message }
  finally { busy.value = false }
}

onMounted(refresh)
onBeforeUnmount(() => { if (flashTimer) clearTimeout(flashTimer) })
</script>

<template>
  <main>
    <section v-if="loading" class="card muted">正在读取服务端状态…</section>
    <p class="error" v-if="error">{{ error }}</p>

    <section class="card">
      <h2>复习（艾宾浩斯遗忘曲线）<span class="book-tag">{{ store.currentBook?.name }}</span></h2>
      <p class="muted">学过的词按 1 → 2 → 4 → 7 → 15 → 30 天自动排期；每次复习过三轮（认识 → 听写 → 默写），三轮都过才进入下一个间隔，全部间隔走完才算背熟。</p>
      <div class="review-stats">
        <div class="stat"><strong>{{ stats.due }}</strong><span>今日到期</span></div>
        <div class="stat"><strong>{{ stats.pool }}</strong><span>复习池中</span></div>
        <div class="stat"><strong>{{ stats.mastered }}</strong><span>已背熟</span></div>
      </div>
      <p class="review-plan" v-if="stats.steps_left">
        还剩 <strong>{{ stats.steps_left }}</strong> 张卡 · 约 <strong>{{ stats.eta_minutes }}</strong> 分钟
        <span v-if="stats.weak_due" class="weak-note">· 其中 {{ stats.weak_due }} 个在短文填空里错过，排在最前</span>
      </p>
      <p class="review-plan muted" v-else-if="stats.steps_done_today">
        今天的到期词已经过完（{{ stats.steps_done_today }} 张卡），明天按间隔继续。
      </p>
    </section>

    <section v-if="state?.kind === 'review'" class="card quiz">
      <div class="quiz-head">
        <span class="round">{{ subStepLabel }}</span>
        <span v-if="state.weak" class="weak-chip">短文填空错过 · 优先</span>
        <span class="muted">{{ progressText }}</span>
        <button class="known-btn" :disabled="busy" @click="confirmKnown = true">熟知 · 跳过</button>
      </div>

      <div v-if="correctFlash" class="correct-flash">✓ 默写正确，做得好！</div>
      <p class="speak-hint" v-if="playMsg">{{ playMsg }}</p>

      <template v-if="state.sub_step === 1">
        <div class="word-big">{{ state.word }}</div>
        <div class="reveal" v-if="revealed">
          <span class="phonetic">{{ state.phonetic || '' }}</span>
          <span>{{ state.pos || '' }} {{ state.translation }}</span>
          <button class="ghost" @click="speak(state.speak_text)">{{ playLabel('播放读音') }}</button>
        </div>
        <div class="actions">
          <button v-if="!revealed" :disabled="busy" @click="submit({ action: 'r_unknown' })">不认识</button>
          <button class="primary" :disabled="busy" @click="submit({ action: 'r_known' })">认识</button>
        </div>
        <p class="hint" v-if="!revealed">先看英文。点「不认识」看答案（这个词回到第 1 天重来），点「认识」进入听写。</p>
      </template>

      <template v-else-if="state.sub_step === 2">
        <p class="prompt">听读音，默写这个单词</p>
        <button class="ghost speak" @click="speak(state.speak_text)">{{ playLabel('播放读音（可重播）') }}</button>
        <input v-model="input" @input="onInput" @keyup.enter="submit({ action: 'r_spell', value: input })"
               autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="默写英文单词" />
        <div class="actions"><button class="primary" :disabled="busy" @click="submit({ action: 'r_spell', value: input })">提交</button></div>
        <p class="answer" v-if="shownAnswer">正确答案：{{ shownAnswer }}</p>
      </template>

      <template v-else-if="state.sub_step === 3">
        <p class="prompt">看汉语，默写英文</p>
        <div class="word-cn">{{ state.translation }} <small>{{ state.pos || '' }}</small></div>
        <input v-model="input" @input="onInput" @keyup.enter="submit({ action: 'r_spell', value: input })"
               autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="默写英文单词" />
        <div class="actions"><button class="primary" :disabled="busy" @click="submit({ action: 'r_spell', value: input })">提交</button></div>
        <p class="answer" v-if="shownAnswer">正确答案：{{ shownAnswer }}</p>
      </template>
    </section>

    <section v-else-if="state?.kind === 'review_empty'" class="card done">
      <h2>今天没有需要复习的词<span class="book-tag">{{ store.currentBook?.name }}</span></h2>
      <p>复习池里还有 {{ stats.pool }} 个词，到期的词都复习完后会自动排到下一个间隔。</p>
      <p class="muted">目前已背熟 {{ stats.mastered }} 个词，继续保持！</p>
    </section>
  </main>

  <ConfirmDialog
    :show="confirmKnown"
    title="确认已掌握这个单词？"
    :message="`「${state?.word || '这个词'}」会从复习队列移除并标记为「已背熟」。此操作无法撤销。`"
    confirm-text="确认，我已掌握"
    cancel-text="再想想"
    @confirm="markKnown"
    @cancel="confirmKnown = false"
  />
</template>

<style scoped>
.speak-hint {
  margin: 8px 0 4px; text-align: center; font-size: 12.5px;
  color: var(--danger, #c0392b); line-height: 1.5;
}
.review-plan { margin: 14px 0 0; font-size: 13px; color: var(--muted); }
.review-plan strong { color: var(--ink); font-weight: 700; }
.weak-note { color: var(--primary-deep); }
.weak-chip {
  font-size: 11.5px; font-weight: 700; padding: 3px 9px; border-radius: 99px;
  background: var(--primary-soft); color: var(--primary-deep); white-space: nowrap;
}
</style>
