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
// 学完一批后同一天再选一批新词：复用选词卡，不新增服务端接口。
const forcePlan = ref(false)
const showPlanPicker = computed(() => state.value?.kind === 'need_plan' || forcePlan.value)
// 发音状态：浏览器 TTS 失败时给出可见提示，不再静默无声。
const playState = ref('idle')
const playMsg = ref('')
// R1 四选一：选对后停在本卡展示汉语，点「下一个词」才推进。
const pendingNext = ref(null)
// R5 语境填空：句子与答案都在服务端，前端只拿到挖空句子。
const r5Feedback = ref('')
// 中文释义默认隐藏：R5 考的是「从语境推回单词」，直接给释义等于默写。
// 读不懂句子时可以主动看提示，但用了提示就算辅助通过，标记为薄弱词。
const r5Hint = ref(false)
const flashText = ref('✓ 默写正确，做得好！')

// R1 选项里的词性（n. / v. / adj. 等）单独成层；提交时仍用服务端原始文本。
const POS_PREFIX = /^\s*((?:(?:n|v|vt|vi|adj|adv|prep|conj|pron|art|int|num|aux|a)\.\s*)+)/i
function choiceParts(text) {
  const s = String(text || '')
  const m = s.match(POS_PREFIX)
  return m ? { pos: m[1].trim(), body: s.slice(m[0].length) } : { pos: '', body: s }
}
const choiceOptions = computed(() =>
  (state.value?.options || []).map(op => ({ ...op, ...choiceParts(op.text) })))

async function checkR5Cloze() {
  if (!state.value?.cloze_id || !input.value.trim()) return
  await submit({
    action: 'cloze', value: input.value,
    cloze_id: state.value.cloze_id, hint_used: r5Hint.value
  })
}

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
  if (!showPlanPicker.value) { preview.value = null; return }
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
  r4Phase.value = 'write'
  standardAnswer.value = ''
  pendingNext.value = null
  r5Feedback.value = ''
  r5Hint.value = false
  flashText.value = '✓ 默写正确，做得好！'
  playState.value = 'idle'
  playMsg.value = ''
}
function onInput() {
  if (shownAnswer.value) shownAnswer.value = ''
}

async function loadPool() { pool.value = await api('/api/pool') }
async function loadLearn() {
  state.value = await api('/api/state?mode=learn')
  resetTransient()
  // Touch taps can leave :hover/:focus glued to the spot the finger left.
  // Drop focus so no option can inherit a "selected-looking" style on the
  // next word either (first word or any later one).
  try {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur()
  } catch (e) { /* non-browser: ignore */ }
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
    forcePlan.value = false
    resetTransient()
    await loadPool()
    onProgressChange()
  } catch (e) { error.value = e.message }
  finally { busy.value = false }
}

function startAnother() {
  if (!pool.value?.available) return
  forcePlan.value = true
  if (countN.value > maxN.value) countN.value = maxN.value
  error.value = ''
  loadPreview()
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
  const hintBefore = r5Hint.value
  try {
    const r = await api('/api/answer', {
      method: 'POST',
      body: JSON.stringify({ progress_id: state.value.progress_id, ...payload })
    })
    // R4 写义后揭晓标准答案，进入自评阶段。
    if (r.standard_answer != null) {
      standardAnswer.value = r.standard_answer
      r4Phase.value = 'assess'
      busy.value = false
      return
    }
    // R1 四选一选对 / 旧版「认识」：进度已推进，先停在本卡让用户核对汉语。
    if (r.stay_on_card) {
      pendingNext.value = r.state
      revealed.value = true
      busy.value = false
      return
    }
    // 答错：R5 语境填空给出针对性提示，其余显示正确答案并清空输入。
    if (r.correct === false) {
      if (kindBefore === 'r5' && r.weak) r5Feedback.value = 'weak'
      else shownAnswer.value = r.answer || ''
      input.value = ''
      busy.value = false
      return
    }
    if (r.reveal) { revealed.value = true; busy.value = false; return }
    // 听写/默写答对：先给出「默写正确」反馈，再跳下一个词。
    const wasSpell = ['r2', 'r3', 'r5'].includes(kindBefore)
    if (wasSpell && r.state) {
      flashText.value = (kindBefore === 'r5' && hintBefore)
        ? '✓ 已填对，但用了词义提示，明天会优先复习这个词'
        : '✓ 默写正确，做得好！'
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

async function continueNext() {
  const next = pendingNext.value
  if (!next || busy.value) return
  pendingNext.value = null
  busy.value = true
  try {
    await applyState(next)
  } catch (e) {
    error.value = e.message
  } finally {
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

    <section v-if="showPlanPicker" class="card">
      <h2>这一批要背多少个词？<span class="book-tag">{{ store.currentBook?.name }}</span></h2>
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
      <h2>这一批的 {{ state.word_count }} 个词已学完<span class="book-tag">{{ store.currentBook?.name }}</span></h2>
      <p>五轮全部通过（含第五轮语境填空），已进入复习池，之后会按遗忘曲线（1/2/4/7/15/30 天）自动安排复习。</p>
      <p class="muted">还想继续？可以再从没学过的词里挑一批；也可以去短文里看这些词在语境中的意思。</p>
      <div class="actions">
        <button class="primary" :disabled="!pool?.available" @click="startAnother">再背一批新词</button>
        <button class="ghost" @click="goTab('articles')">去看每日短文</button>
        <button class="ghost" @click="goTab('review')">去复习板块</button>
      </div>
      <p class="hint" v-if="!pool?.available">未掌握池里已经没有新词了，先去复习巩固吧。</p>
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

      <div v-if="correctFlash" class="correct-flash">{{ flashText }}</div>
      <p class="speak-hint" v-if="playMsg">{{ playMsg }}</p>

      <template v-if="state.kind === 'r1'">
        <div class="word-big">{{ state.word }}</div>
        <p class="hint choice-hint" v-if="!revealed">看英文，选出正确的汉语意思（四选一）。</p>
        <div class="reveal" v-if="revealed">
          <span class="phonetic">{{ state.phonetic || '' }}</span>
          <span>{{ state.pos || '' }} {{ state.translation }}</span>
          <button class="ghost" @click="speak(state.speak_text)">{{ playLabel('播放读音') }}</button>
        </div>
        <div class="choice-list" :key="state.progress_id || state.word" v-if="!revealed && choiceOptions.length">
          <button v-for="(op, oi) in choiceOptions" :key="oi" class="choice-item"
                  :disabled="busy" @click="submit({ action: 'choice', value: op.text })">
            <span v-if="op.pos" class="pos-mark">{{ op.pos }}</span>{{ op.body }}
          </button>
        </div>
        <div class="actions">
          <template v-if="pendingNext">
            <button class="primary" :disabled="busy" @click="continueNext">下一个词</button>
          </template>
          <template v-else-if="revealed && shownAnswer">
            <button class="primary" :disabled="busy" @click="submit({ action: 'choice', value: state.translation })">选对了，继续</button>
          </template>
          <template v-else-if="revealed">
            <button class="primary" :disabled="busy" @click="submit({ action: 'known' })">认识，下一个</button>
          </template>
        </div>
        <p class="bad-note" v-if="shownAnswer && !pendingNext">选错了，正确答案是「{{ shownAnswer }}」，记住再继续。</p>
      </template>

      <template v-else-if="state.kind === 'r2'">
        <p class="prompt">听读音，拼写这个单词</p>
        <button class="ghost speak" @click="speak(state.speak_text)">{{ playLabel('播放读音（可随时重播）') }}</button>
        <input v-model="input" @input="onInput" @keyup.enter="submit({ action: 'spell', value: input })"
               autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="在这里拼写英文" />
        <div class="actions"><button class="primary" :disabled="busy" @click="submit({ action: 'spell', value: input })">提交</button></div>
        <p class="answer" v-if="shownAnswer">正确单词：{{ shownAnswer }}</p>
      </template>

      <template v-else-if="state.kind === 'r3'">
        <p class="prompt">看汉语释义，默写英文</p>
        <div class="word-cn">{{ state.translation }} <small>{{ state.pos || '' }}</small></div>
        <button class="ghost speak" @click="speak(state.speak_text)">{{ playLabel('播放读音') }}</button>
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
          <p class="hint">选「没记住」会把这个词排到本批末尾，稍后重新听写、默写一遍。</p>
        </template>
      </template>

      <template v-else-if="state.kind === 'r5'">
        <template v-if="state.cloze_id && state.cloze_sentence">
          <p class="prompt">读句子，填出挖空的英文单词</p>
          <p class="example-sentence">{{ state.cloze_sentence }}</p>
          <button v-if="!r5Hint" class="ghost r5-hint-btn" @click="r5Hint = true">看词义提示</button>
          <div v-else class="r5-hint">
            <p class="muted small">动作：{{ state.pos || '' }} · {{ state.translation }}</p>
            <p class="hint">已用提示：填对也会记为薄弱词，明天复习优先安排。</p>
          </div>
          <input v-model="input" @input="onInput" @keyup.enter="checkR5Cloze"
                 autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="填入挖空的英文单词" />
          <div class="actions"><button class="primary" :disabled="busy || !input.trim()" @click="checkR5Cloze">提交</button></div>
          <p class="bad-note" v-if="r5Feedback === 'weak'">✗ 已标记薄弱，明天复习优先安排，再试一次。</p>
        </template>
        <template v-else>
          <p class="prompt">看汉语，默写英文（例句还在准备中）</p>
          <div class="word-cn">{{ state.translation }} <small>{{ state.pos || '' }}</small></div>
          <input v-model="input" @input="onInput" @keyup.enter="submit({ action: 'spell', value: input })"
                 autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="默写英文单词" />
          <div class="actions"><button class="primary" :disabled="busy" @click="submit({ action: 'spell', value: input })">提交</button></div>
          <p class="answer" v-if="shownAnswer">正确答案：{{ shownAnswer }}</p>
        </template>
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
/* 学习页铺满视口：卡片吃掉剩余高度，学完卡片内容垂直居中，
   避免手机上底部出现一大块空白。小屏内容超出时仍可正常滚动。 */
main { display: flex; flex-direction: column; flex: 1; }
main > section.card { flex: 1 0 auto; }
.done { display: flex; flex-direction: column; justify-content: center; }
.quiz { display: flex; flex-direction: column; }
.r5-hint-btn { align-self: flex-start; font-size: 12.5px; padding: 6px 12px; }
.r5-hint { margin: 6px 0 4px; padding: 8px 12px; border-radius: 10px; background: var(--surface); }
.r5-hint .hint { margin-top: 2px; }

.speak-hint {
  margin: 8px 0 4px; text-align: center; font-size: 12.5px;
  color: var(--danger, #c0392b); line-height: 1.5;
}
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
.cloze-box {
  margin: 22px 0; padding-top: 18px; border-top: 1px dashed var(--line-strong);
}
.cloze-box h3 { margin-bottom: 6px; }
.example-sentence {
  font-size: 16px; line-height: 1.7; font-weight: 600;
  margin: 10px 0; padding: 12px 14px; border: 1px solid var(--line);
  border-radius: 12px; background: var(--card); color: var(--ink);
}
.answer-row { display: flex; gap: 10px; align-items: stretch; }
.answer-row input { flex: 1; min-width: 0; }
.answer-row button { flex: none; }
.question { margin-bottom: 18px; }
.choice-hint { margin: 6px 0 14px; }
.choice-list {
  display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin: 0 0 4px;
}
.choice-item {
  min-height: 80px; padding: 12px 14px; text-align: left; line-height: 1.5;
  display: flex; align-items: center; flex-wrap: wrap; align-content: center;
  border: 1px solid var(--line-strong); border-radius: 12px;
  background: var(--card); color: var(--ink); font-size: 14px;
  transition: border-color .15s, transform .1s;
  -webkit-tap-highlight-color: transparent;
}
/* Never paint a focus ring that could be mistaken for "this option is chosen". */
.choice-item:focus, .choice-item:focus-visible, .choice-item:active { outline: none; }
.pos-mark {
  color: var(--muted); font-weight: 700; font-size: 13px;
  letter-spacing: .02em; margin-right: 5px;
}
/* Only show hover feedback on devices with a real pointer. On touch screens a
   tap leaves :hover "stuck" on whichever option happens to sit under the tap,
   so an untouched R1 card can look like one choice is already selected. */
@media (hover: hover) and (pointer: fine) {
  .choice-item:hover:not(:disabled) { border-color: var(--primary); transform: translateY(-1px); }
}
/* Belt and suspenders: on touch devices force the neutral look even if the
   browser keeps a :hover state, so no option ever looks pre-selected. */
@media (hover: none), (pointer: coarse) {
  .choice-item:hover { border-color: var(--line-strong); color: var(--ink); transform: none; }
}
.choice-item:active:not(:disabled) { transform: translateY(0); }
@media (max-width: 380px) { .choice-list { grid-template-columns: 1fr; } }
</style>
