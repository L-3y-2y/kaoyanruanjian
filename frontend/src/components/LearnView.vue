<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, playWord, roundName } from '../api.js'
import { store, refreshHeader as onChanged, loadTodayStats, goTab } from '../store.js'
import ConfirmDialog from './ConfirmDialog.vue'

const pool = ref(null)
const state = ref(null)
const loading = ref(false)
const busy = ref(false)
const error = ref('')
const countN = ref(10)
const input = ref('')
const shownAnswer = ref('')
const revealed = ref(false)
const r4Phase = ref('write')
const standardAnswer = ref('')
const correctFlash = ref(false)
let flashTimer = null
const confirmKnown = ref(false)
// 跨书去重：pool 预览 + 是否跳过「已在别的书背熟」的词
const preview = ref(null)
const skipMastered = ref(false)
let previewTimer = null

function norm(s) {
  return String(s || '').trim().toLowerCase().replace(/\s+/g, ' ')
}

const progressPct = computed(() => {
  const s = state.value
  if (!s) return 0
  // 词级进度优先，保证和滑轴选的数量一致
  if (s.word_total) return Math.round((s.word_done / s.word_total) * 100)
  return s.total ? Math.round((s.done / s.total) * 100) : 0
})
const currentRound = computed(() => roundName[state.value?.kind] || '')

function onProgressChange() {
  onChanged()
  loadTodayStats()
}

// 学习数量滑轴：1～100，上限不超过「未掌握池」剩余词数。
// 勾选「跳过已背熟」时上限改为跳过后仍可学的词数。
const maxN = computed(() => {
  const avail = skipMastered.value && preview.value
    ? preview.value.available_after_skip
    : pool.value?.available
  return Math.max(1, Math.min(100, avail ?? 100))
})
watch(maxN, (m) => { if (countN.value > m) countN.value = m })

// 勾了跳过、又把 N 拉到超过剩余可学词数时，直接拦住（后端也会 400）。
const overLimit = computed(() => Boolean(
  skipMastered.value && preview.value && countN.value > preview.value.available_after_skip))

// 「这 N 个词里有多少已在别的书背熟」——只读预览，不写任何数据。
async function loadPreview() {
  if (state.value?.kind !== 'need_plan') { preview.value = null; return }
  try {
    preview.value = await api(`/api/plan/preview?count=${Number(countN.value)}`)
  } catch {
    preview.value = null
  }
}
watch([countN, skipMastered], () => {
  if (previewTimer) clearTimeout(previewTimer)
  previewTimer = setTimeout(loadPreview, 250)
})

function resetTransient() {
  input.value = ''
  shownAnswer.value = ''
  revealed.value = false
  r4Phase.value = 'write'
  standardAnswer.value = ''
}
function onInput() {
  if (shownAnswer.value) shownAnswer.value = ''
}

async function loadPool() { pool.value = await api('/api/pool') }
async function loadLearn() {
  state.value = await api('/api/state?mode=learn')
  resetTransient()
}
async function refresh() {
  loading.value = true
  error.value = ''
  try {
    await Promise.all([loadPool(), loadLearn()])
    await loadPreview()
  } catch (e) {
    error.value = e.message
  } finally {
    loading.value = false
  }
}

async function createPlan() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    const r = await api('/api/plan', {
      method: 'POST',
      body: JSON.stringify({
        count: Number(countN.value),
        skip_mastered: skipMastered.value
      })
    })
    state.value = r.state
    resetTransient()
    await loadPool()
    onProgressChange()
  } catch (e) { error.value = e.message }
  finally { busy.value = false }
}

async function applyState(s) {
  state.value = s
  resetTransient()
  await loadPool()
  onProgressChange()
}

async function submit(payload) {
  if (busy.value || !state.value?.progress_id) return
  busy.value = true
  error.value = ''
  const kindBefore = state.value?.kind
  try {
    const r = await api('/api/answer', {
      method: 'POST',
      body: JSON.stringify({ progress_id: state.value.progress_id, ...payload })
    })
    if (r.reveal) { revealed.value = true; busy.value = false; return }
    if (r.standard_answer != null) {
      standardAnswer.value = r.standard_answer
      r4Phase.value = 'assess'
      busy.value = false
      return
    }
    if (r.correct === false) { shownAnswer.value = r.answer; input.value = ''; busy.value = false; return }
    // 听写/默写答对：先给出「默写正确」反馈，再跳下一个词。
    const wasSpell = ['r2', 'r3', 'r5'].includes(kindBefore)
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

// 「熟知」：这个词我已经会了，直接标记背熟，跳过学习和复习。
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
    state.value = await api('/api/state?mode=learn')
    resetTransient()
    await loadPool()
    onProgressChange()
  } catch (e) { error.value = e.message }
  finally { busy.value = false }
}

onMounted(refresh)
onBeforeUnmount(() => {
  if (flashTimer) clearTimeout(flashTimer)
  if (previewTimer) clearTimeout(previewTimer)
})
</script>

<template>
  <main>
    <section v-if="loading" class="card muted">正在读取服务端状态…</section>
    <p class="error" v-if="error">{{ error }}</p>

    <section v-if="state?.kind === 'need_plan'" class="card">
      <h2>今天要背多少个词？<span class="book-tag">{{ store.currentBook?.name }}</span></h2>
      <p class="muted">拖动滑轴选择数量，1～100 个任选。新词只从「未掌握池」取，不会和以前的日期批次重复。</p>
      <div class="range-box">
        <div class="range-value"><strong>{{ countN }}</strong> <span>词</span></div>
        <input type="range" class="range" min="1" :max="maxN" v-model.number="countN" />
        <div class="range-ends"><span>1</span><span>{{ maxN }}</span></div>
      </div>
      <div class="pool-line" v-if="pool">
        <span>未掌握 <strong>{{ pool.available }}</strong></span>
        <span>词库合计 <strong>{{ pool.total }}</strong></span>
        <span>今日已背 <strong>{{ store.todayLearned }}</strong></span>
      </div>
      <div class="skip-box" v-if="preview?.mastered_elsewhere">
        <label class="skip-label">
          <input type="checkbox" v-model="skipMastered" />
          <span>
            这 {{ preview.picked }} 个词里有 <strong>{{ preview.mastered_elsewhere }}</strong> 个已在别的书背熟
            <template v-if="preview.examples.length">（如「{{ preview.examples[0].word }}」在《{{ preview.examples[0].book }}》）</template>
            ——跳过它们，只学没背过的
          </span>
        </label>
      </div>
      <div class="actions">
        <button class="primary" :disabled="busy || !pool?.available || overLimit" @click="createPlan">开始今天的学习</button>
      </div>
      <p class="hint" v-if="overLimit">
        勾了「跳过已背熟」后本池只剩 {{ preview.available_after_skip }} 个新词，请把 N 调到这个数以内。
      </p>
      <p class="hint" v-if="pool?.available && pool.available < 100">未掌握池还剩 {{ pool.available }} 个新词，滑轴上限定在这里。</p>
      <p class="hint" v-if="!pool?.available">词库里没有可学的新词了，请联系管理员导入更多考研词。</p>
    </section>

    <section v-else-if="state?.kind === 'learning_done'" class="card done">
      <h2>今天的 {{ state.word_count }} 个词已学完<span class="book-tag">{{ store.currentBook?.name }}</span></h2>
      <p>五轮全部通过，已进入复习池，之后会按遗忘曲线（1/2/4/7/15/30 天）自动安排复习。</p>
      <p class="muted">接下来去短文里再看一遍这些词在语境中的意思，做语境填空巩固。</p>
      <div class="actions">
        <button class="primary" @click="goTab('articles')">去看每日短文</button>
        <button class="ghost" @click="goTab('review')">去复习板块</button>
      </div>
    </section>

    <section v-else-if="state?.kind?.startsWith('r')" class="card quiz">
      <div class="quiz-top">
        <div class="ring" :style="{ '--pct': progressPct + '%' }"><i>{{ progressPct }}%</i></div>
        <div class="quiz-meta">
          <span class="round">{{ currentRound }}</span>
          <p class="muted small">
            第 {{ state.cycle_no }}/{{ state.cycle_count }} 组 · {{ state.word_done }}/{{ state.word_total }} 词
          </p>
        </div>
        <button class="known-btn" :disabled="busy" @click="confirmKnown = true">熟知 · 跳过</button>
      </div>

      <div v-if="correctFlash" class="correct-flash">✓ 默写正确，做得好！</div>

      <template v-if="state.kind === 'r1'">
        <div class="word-big">{{ state.word }}</div>
        <div class="reveal" v-if="revealed">
          <span class="phonetic">{{ state.phonetic || '' }}</span>
          <span>{{ state.pos || '' }} {{ state.translation }}</span>
          <button class="ghost" @click="playWord(state.speak_text)">播放读音</button>
        </div>
        <div class="actions">
          <button v-if="!revealed" :disabled="busy" @click="submit({ action: 'unknown' })">陌生</button>
          <button class="primary" :disabled="busy" @click="submit({ action: 'known' })">认识</button>
        </div>
        <p class="hint" v-if="!revealed">只显示英文。点「陌生」才展开读音和含义，再点「认识」才过。</p>
      </template>

      <template v-else-if="state.kind === 'r2'">
        <p class="prompt">听读音，拼写这个单词</p>
        <button class="ghost speak" @click="playWord(state.speak_text)">播放读音（可随时重播）</button>
        <input v-model="input" @input="onInput" @keyup.enter="submit({ action: 'spell', value: input })"
               autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="在这里拼写英文" />
        <div class="actions"><button class="primary" :disabled="busy" @click="submit({ action: 'spell', value: input })">提交</button></div>
        <p class="answer" v-if="shownAnswer">正确单词：{{ shownAnswer }}</p>
      </template>

      <template v-else-if="state.kind === 'r3'">
        <p class="prompt">看汉语释义，默写英文</p>
        <div class="word-cn">{{ state.translation }} <small>{{ state.pos || '' }}</small></div>
        <button class="ghost speak" @click="playWord(state.speak_text)">播放读音</button>
        <input v-model="input" @input="onInput" @keyup.enter="submit({ action: 'spell', value: input })"
               autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="默写英文单词" />
        <div class="actions"><button class="primary" :disabled="busy" @click="submit({ action: 'spell', value: input })">提交</button></div>
        <p class="answer" v-if="shownAnswer">正确单词：{{ shownAnswer }}</p>
      </template>

      <template v-else-if="state.kind === 'r4'">
        <p class="prompt">看英文，写汉语意思</p>
        <div class="word-big">{{ state.word }}</div>
        <template v-if="r4Phase === 'write'">
          <input v-model="input" @keyup.enter="submit({ action: 'r4_reveal', value: input })"
                 placeholder="写出你理解的汉语意思" />
          <div class="actions">
            <button class="primary" :disabled="busy" @click="submit({ action: 'r4_reveal', value: input })">写完，看标准答案</button>
          </div>
        </template>
        <template v-else>
          <p class="answer">标准答案：{{ standardAnswer }}</p>
          <p class="prompt">自己评一下记住了没有</p>
          <div class="actions">
            <button class="primary" :disabled="busy" @click="submit({ action: 'self_assess', value: input, assessment: 'remembered' })">记住了</button>
            <button :disabled="busy" @click="submit({ action: 'self_assess', value: input, assessment: 'forgotten' })">没记住</button>
          </div>
          <p class="hint">「没记住」只做标记与统计，不会让你重填，也不改变本批次流程。</p>
        </template>
      </template>

      <template v-else-if="state.kind === 'r5'">
        <p class="prompt">看汉语，默写英文</p>
        <div class="word-cn">{{ state.translation }} <small>{{ state.pos || '' }}</small></div>
        <input v-model="input" @input="onInput" @keyup.enter="submit({ action: 'spell', value: input })"
               autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="默写英文单词" />
        <div class="actions"><button class="primary" :disabled="busy" @click="submit({ action: 'spell', value: input })">提交</button></div>
        <p class="answer" v-if="shownAnswer">正确答案：{{ shownAnswer }}</p>
      </template>
    </section>
  </main>

  <ConfirmDialog
    :show="confirmKnown"
    title="确认已掌握这个单词？"
    :message="`「${state?.word || '这个词'}」会被直接标记为「已背熟」，之后不再出现在学习和复习中。此操作无法撤销。`"
    confirm-text="确认，我已掌握"
    cancel-text="再想想"
    @confirm="markKnown"
    @cancel="confirmKnown = false"
  />
</template>

<style scoped>
.pool-line {
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  margin-top: 16px; padding: 12px 14px; border-radius: 14px;
  background: var(--surface); font-size: 12.5px; color: var(--muted);
}
.pool-line strong { display: block; font-size: 16px; font-weight: 700; color: var(--ink); margin-top: 2px; }
.skip-box {
  margin-top: 12px; padding: 12px 14px; border-radius: 12px;
  border: 1px dashed var(--line-strong); background: var(--card);
}
.skip-label {
  display: flex; align-items: flex-start; gap: 9px; cursor: pointer;
  font-size: 12.5px; line-height: 1.65; color: var(--muted);
}
.skip-label input { margin-top: 2px; accent-color: var(--primary); flex: none; }
.skip-label strong { color: var(--ink); font-weight: 700; }
.range-box { margin-top: 20px; }
.range-value { text-align: center; font-size: 15px; color: var(--muted); }
.range-value strong { font-size: 44px; font-weight: 800; color: var(--ink); margin-right: 6px; }
.range-value span { color: var(--muted); }
.range {
  -webkit-appearance: none;
  appearance: none;
  width: 100%;
  height: 6px;
  border-radius: 6px;
  background: var(--line-strong);
  border: none;
  padding: 0;
  margin: 18px 0 8px;
  cursor: pointer;
}
.range:focus { box-shadow: none; border: none; }
.range::-webkit-slider-thumb {
  -webkit-appearance: none;
  appearance: none;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: var(--primary-grad);
  border: 2px solid #fff;
  box-shadow: 0 2px 8px rgba(255, 107, 74, .35);
  cursor: grab;
}
.range::-moz-range-thumb {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  background: var(--primary);
  border: 2px solid #fff;
  cursor: grab;
}
.range-ends {
  display: flex;
  justify-content: space-between;
  font-size: 12.5px;
  color: var(--muted);
}
</style>
