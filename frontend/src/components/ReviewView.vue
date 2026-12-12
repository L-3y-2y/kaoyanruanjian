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

// 三个统计卡片可点开看单词清单：due=今日到期 / pool=复习池中 / mastered=已背熟。
const listBucket = ref('')
const listWords = ref([])
const listLoading = ref(false)
const listError = ref('')
const LIST_TITLES = { due: '今日到期', pool: '复习池中', mastered: '已背熟' }
const listTitle = computed(() => LIST_TITLES[listBucket.value] || '')
const listHint = computed(() => {
  if (listBucket.value === 'due') return '今天需要复习的词'
  if (listBucket.value === 'pool') return '已进入复习排期、尚未背熟的词'
  if (listBucket.value === 'mastered') return '已走完全部间隔的词'
  return ''
})

async function openList(bucket) {
  listBucket.value = bucket
  listWords.value = []
  listError.value = ''
  listLoading.value = true
  try {
    const r = await api(`/api/review/words?bucket=${bucket}`)
    listWords.value = r.words || []
  } catch (e) { listError.value = e.message }
  finally { listLoading.value = false }
}
function closeList() { listBucket.value = '' }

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
        <button class="stat" type="button" @click="openList('due')"><strong>{{ stats.due }}</strong><span>今日到期</span></button>
        <button class="stat" type="button" @click="openList('pool')"><strong>{{ stats.pool }}</strong><span>复习池中</span></button>
        <button class="stat" type="button" @click="openList('mastered')"><strong>{{ stats.mastered }}</strong><span>已背熟</span></button>
      </div>
      <p class="stat-tap-hint">点上面的数字，查看对应的单词</p>
      <p class="review-plan" v-if="stats.steps_left">
        今天要复习 <strong>{{ stats.due }}</strong> 个词 · 约 <strong>{{ stats.eta_minutes }}</strong> 分钟
        <span v-if="stats.weak_due" class="weak-note">· 其中 {{ stats.weak_due }} 个在短文填空里错过，排在最前</span>
        <span class="plan-detail">每个词依次过「认识 → 听写 → 默写」三关，今天共需完成 <strong>{{ stats.steps_left }}</strong> 关</span>
      </p>
      <p class="review-plan muted" v-else-if="stats.steps_done_today">
        今天的到期词已经过完（完成 {{ stats.steps_done_today }} 关），明天按间隔继续。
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

  <!-- 统计卡片点开的单词清单：底部 sheet，复用全局 .sheet 体系 -->
  <div class="sheet-backdrop" v-if="listBucket" @click.self="closeList">
    <div class="sheet word-list-sheet">
      <div class="grab"></div>
      <div class="wl-head">
        <div>
          <h3>{{ listTitle }}<span class="book-tag">{{ store.currentBook?.name }}</span></h3>
          <p class="sheet-sub">{{ listHint }} · 共 {{ listWords.length }} 个</p>
        </div>
        <button class="ghost wl-close" type="button" @click="closeList">关闭</button>
      </div>
      <p class="error" v-if="listError">{{ listError }}</p>
      <p class="muted wl-loading" v-if="listLoading">正在读取单词…</p>
      <div class="wl-scroll" v-else>
        <div class="wl-row" v-for="(w, i) in listWords" :key="w.id">
          <span class="wl-idx">{{ i + 1 }}</span>
          <div class="wl-body">
            <div class="wl-word">
              <strong>{{ w.word }}</strong>
              <span class="muted small">{{ w.phonetic }} {{ w.pos }}</span>
              <button class="wl-speak" type="button" :aria-label="`朗读 ${w.word}`" @click="speak(w.word)">🔊</button>
            </div>
            <p class="wl-trans">{{ w.translation }}</p>
          </div>
        </div>
        <div class="empty" v-if="!listWords.length && !listError">
          {{ listBucket === 'mastered' ? '还没有背熟的单词，继续加油！' : '这个分类暂时没有单词。' }}
        </div>
      </div>
    </div>
  </div>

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
.plan-detail { display: block; margin-top: 4px; font-size: 12px; color: var(--muted); }
.plan-detail strong { color: var(--primary-deep); }
.weak-note { color: var(--primary-deep); }
.weak-chip {
  font-size: 11.5px; font-weight: 700; padding: 3px 9px; border-radius: 99px;
  background: var(--primary-soft); color: var(--primary-deep); white-space: nowrap;
}

/* 三个统计卡片做成可点击：保留原 .stat 外观，补上手感与提示 */
.review-stats .stat {
  font: inherit; color: inherit; cursor: pointer;
  transition: transform .12s ease, border-color .15s ease, background .15s ease;
}
.review-stats .stat:hover { border-color: var(--primary-2); background: var(--primary-soft); }
.review-stats .stat:active { transform: scale(.97); }
.review-stats .stat strong { color: var(--primary-deep); }
.stat-tap-hint { margin: 8px 0 0; text-align: center; font-size: 11.5px; color: var(--muted); }

/* 单词清单 sheet */
.word-list-sheet { display: flex; flex-direction: column; max-height: 76vh; }
.wl-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.wl-head h3 { margin: 0; }
.wl-head .sheet-sub { margin: 4px 0 12px; }
.wl-close { flex: none; padding: 6px 14px; font-size: 12.5px; }
.wl-loading { text-align: center; padding: 30px 0; }
.wl-scroll { overflow-y: auto; -webkit-overflow-scrolling: touch; padding-bottom: 6px; }
.wl-row {
  display: flex; gap: 10px; align-items: flex-start;
  padding: 11px 2px; border-top: 1px solid var(--line);
}
.wl-row:first-child { border-top: 0; }
.wl-idx {
  flex: none; width: 22px; height: 22px; border-radius: 7px; margin-top: 1px;
  display: grid; place-items: center; font-size: 11px; font-weight: 700;
  background: var(--surface); color: var(--muted);
}
.wl-body { min-width: 0; flex: 1; }
.wl-word { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.wl-word strong { font-size: 15.5px; font-weight: 700; color: var(--ink); }
.wl-speak {
  border: 0; background: transparent; cursor: pointer; font-size: 14px;
  padding: 0 2px; line-height: 1;
}
.wl-trans { margin: 3px 0 0; font-size: 12.5px; color: var(--ink-soft); line-height: 1.5; }
</style>
