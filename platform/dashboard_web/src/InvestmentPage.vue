<script setup lang="ts">
import { computed, inject, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import Button from './Button.vue'
import StrategyEntries from './StrategyEntries.vue'
import { endpoint, portfolioQuery, useResource, type Portfolio } from './api'

const labels = { deposit: '资金转入', withdraw: '资金转出', buy: '买入成交', sell: '卖出成交', opening_position: '录入期初持仓' }
type Kind = keyof typeof labels
type Entry = {
  id?: string, day: string, kind: Kind, symbol?: string, qty?: string, price?: string,
  fee?: string, amount?: string, cash_delta: string, qty_delta?: string, created?: string,
}
type Account = { cash: string, positions: Record<string, string>, history: Entry[] }
type Status = { configured: boolean, writable: boolean }
type Preview = { before?:Entry, replay_cash?: string, entry: Entry, ticket: string }

const refresh = inject('refresh', ref(0))
const { data: portfolios, error: strategyError } = useResource<Portfolio[]>(() => endpoint('/api/portfolios'))
const real = computed(() => (portfolios.value ?? []).filter(item => item.kind === 'live'))
const status = ref<Status>()
const account = ref<Account>()
const token = ref('')
const credential = ref('')
const error = ref('')
const success = ref('')
const busy = ref(false)
const preview = ref<Preview>()
const confirmUncertain = ref(false)
let revision = 0

class ApiError extends Error {
  constructor(readonly status: number, message: string) { super(message) }
}

const today = () => new Intl.DateTimeFormat('sv-SE', {
  year: 'numeric', month: '2-digit', day: '2-digit', timeZone: 'Asia/Shanghai',
}).format(new Date())
const form = ref({ day: today(), kind: 'deposit' as Kind, symbol: '', qty: '', price: '', fee: '0', amount: '' })
const editing = ref('')
function edit(row:Entry) {
  clearPreview()
  editing.value = row.id || ''
  form.value = {day:row.day, kind:row.kind, symbol:row.symbol || '', qty:row.qty || '', price:row.price || '', fee:row.fee || '0', amount:row.amount || ''}
}
function cancelEdit() {
  clearPreview()
  editing.value = ''
  form.value = {day:today(), kind:'deposit', symbol:'', qty:'', price:'', fee:'0', amount:''}
}
const trade = computed(() => form.value.kind === 'buy' || form.value.kind === 'sell')
const position = computed(() => trade.value || form.value.kind === 'opening_position')

async function api<T>(route: string, key = '', payload?: unknown): Promise<T> {
  const headers: Record<string, string> = {}
  if (key) headers.Authorization = 'Bearer ' + key
  if (payload !== undefined) headers['Content-Type'] = 'application/json'
  const res = await fetch('/api/investment/' + route, {
    method: payload === undefined ? 'GET' : 'POST',
    headers, credentials: 'omit', cache: 'no-store', redirect: 'error',
    body: payload === undefined ? undefined : JSON.stringify(payload),
  })
  if (!res.ok) {
    const body = await res.json().catch(() => null)
    throw new ApiError(res.status, typeof body?.detail === 'string' && res.status < 500 ? body.detail :
      res.status === 422 ? '请检查日期、证券代码、金额和数量。' : '无法完成请求（' + res.status + '）。')
  }
  return res.json() as Promise<T>
}
function clearPreview() {
  confirmUncertain.value = false
  revision++
  preview.value = undefined
}
watch(form, () => { clearPreview(); success.value = '' }, { deep: true, flush: 'sync' })
function message(e: unknown) {
  return e instanceof Error ? e.message : '请求未完成，请重试。'
}
async function loadStatus() {
  try { status.value = await api<Status>('status') }
  catch (e) { error.value = message(e) }
}
async function unlock() {
  if (busy.value) return
  const key = credential.value.trim()
  if (!key) return
  clearPreview()
  error.value = ''; success.value = ''; busy.value = true
  credential.value = ''
  try {
    account.value = await api<Account>('account', key)
    token.value = key
  } catch (e) {
    account.value = undefined; token.value = ''; error.value = message(e)
  } finally { busy.value = false }
}
function lock() {
  if (busy.value) return
  clearPreview()
  cancelEdit()
  token.value = ''; credential.value = ''; account.value = undefined
  error.value = ''; success.value = ''
}
async function prepare() {
  if (busy.value || !token.value || !status.value?.writable) return
  clearPreview()
  const current = revision
  error.value = ''; success.value = ''; busy.value = true
  const { day, kind, symbol, qty, price, fee, amount } = form.value
  try {
    const result = await api<Preview>('preview', token.value, {
      day, kind, ...(editing.value ? {edit_id:editing.value} : {}),
      ...(position.value ? { symbol: symbol.trim().toUpperCase(), qty } : { amount }),
      ...(trade.value ? { price, fee: fee || '0' } : {}),
    })
    if (current === revision) preview.value = result
  } catch (e) { if (current === revision) error.value = message(e) }
  finally { busy.value = false }
}
async function confirm() {
  const ticket = preview.value?.ticket
  if (busy.value || !ticket || !token.value || !status.value?.writable) return
  busy.value = true; error.value = ''
  try {
    const result = await api<{ id: string }>('confirm', token.value, { ticket })
    clearPreview()
    const edited = editing.value
    editing.value = ''
    const kind = form.value.kind
    form.value = { day: today(), kind, symbol: '', qty: '', price: '', fee: '0', amount: '' }
    success.value = edited ? '已更正流水 ' + edited + '。修订编号：' + result.id : '已记账。流水编号：' + result.id
    try { account.value = await api<Account>('account', token.value) }
    catch { error.value = '记录已保存，但余额和流水未更新。请刷新数据后核对，不要重新录入。' }
  } catch (e) {
    confirmUncertain.value = !(e instanceof ApiError) || e.status >= 500
    error.value = message(e) + (confirmUncertain.value ? ' 入账状态不明，请重试同一笔确认，不要重新录入。' : '')
  } finally { busy.value = false }
}
watch(refresh, async () => {
  if (busy.value) return
  busy.value = true
  try {
    await loadStatus()
    if (token.value) account.value = await api<Account>('account', token.value)
  } catch (e) { error.value = message(e) }
  finally { busy.value = false }
})
void loadStatus()
</script>

<template>
  <div class="page-stack">
    <header class="page-heading"><h1>个人投资</h1></header>
    <section class="ledger-section">
      <div>
        <h2>策略账户</h2>
        <p>读取现有实盘策略组合。两账间划拨暂未开放。</p>
      </div>
      <p v-if="strategyError" role="alert">{{ strategyError }}</p>
      <ul v-if="real.length">
        <li v-for="item in real" :key="item.id">
          <RouterLink class="text-link" :to="{ name: 'portfolio', query: portfolioQuery(item) }">{{ item.id }}</RouterLink>
        </li>
      </ul>
      <p v-else-if="portfolios">暂无实盘组合。</p>
      <p><RouterLink class="text-link" :to="{ name: 'portfolios' }">查看组合总览</RouterLink></p>
      <StrategyEntries />
    </section>
    <section class="ledger-section" :aria-busy="busy">
      <div>
        <h2>外部账户</h2>
        <p>独立记账，不连接券商、不下单，不计入策略净值。仅显示现金和持仓数量，不计算市值。</p>
      </div>
      <p v-if="error" class="notice" role="alert">{{ error }}</p>
      <p v-if="success" role="status">{{ success }}</p>
      <p v-if="status && !status.configured">外部账本尚未配置。</p>
      <p v-else-if="status && !status.writable">当前为只读模式，不能新增记录。</p>
      <form v-if="status?.configured && !account" class="ledger-form" autocomplete="off" @submit.prevent="unlock">
        <label class="field"><span>外部账本访问令牌</span>
          <input v-model="credential" required type="password" autocomplete="off" :disabled="busy">
        </label>
        <Button type="submit" :disabled="busy">打开账本</Button>
      </form>
      <template v-if="account">
        <div class="ledger-balance">
          <p><strong>现金余额</strong> {{ account.cash }} 元</p>
          <Button type="button" variant="outline" :disabled="busy || confirmUncertain" @click="lock">关闭账本</Button>
        </div>
        <p v-if="!Object.keys(account.positions).length">暂无持仓。</p>
        <ul v-else class="holdings">
          <li v-for="(qty, symbol) in account.positions" :key="symbol">{{ symbol }} · {{ qty }} 份</li>
        </ul>
        <template v-if="status?.writable">
          <h3>{{ editing ? '编辑历史流水' : '记录已发生的事项' }}</h3>
          <p v-if="editing">正在修改 {{ editing }}。后续流水不删除。 <Button :disabled="busy || confirmUncertain" @click="cancelEdit">取消编辑</Button></p>
          <form @submit.prevent="prepare">
            <fieldset class="ledger-form" :disabled="busy || confirmUncertain">
              <label class="field"><span>类型</span>
                <select v-model="form.kind"><option v-for="(label, kind) in labels" :key="kind" :value="kind">{{ label }}</option></select>
              </label>
              <label class="field"><span>发生日期</span><input v-model="form.day" type="date" required></label>
              <template v-if="position">
                <label class="field"><span>证券代码</span><input v-model="form.symbol" required maxlength="16"></label>
                <label class="field"><span>数量</span><input v-model="form.qty" required inputmode="decimal" maxlength="24"></label>
              </template>
              <template v-if="trade">
                <label class="field"><span>成交单价（元）</span><input v-model="form.price" required inputmode="decimal" maxlength="24"></label>
                <label class="field"><span>手续费（元）</span><input v-model="form.fee" inputmode="decimal" maxlength="24"></label>
              </template>
              <label v-if="!position" class="field"><span>金额（元）</span><input v-model="form.amount" required inputmode="decimal" maxlength="24"></label>
              <Button type="submit" :disabled="busy || !!preview">预览记账</Button>
            </fieldset>
          </form>
          <div v-if="preview" class="ledger-section preview" role="region" aria-label="记账预览">
            <h3>核对后确认</h3><p v-if="preview.before">原记录：{{ preview.before.day }} · {{ labels[preview.before.kind] }} {{ preview.before.symbol }} {{ preview.before.qty }}，现金变动 {{ preview.before.cash_delta }} 元。</p><p v-if="editing">重算后当前现金：{{ preview.replay_cash }} 元</p>
            <p>
              {{ preview.entry.day }} · {{ labels[preview.entry.kind] }}
              <template v-if="preview.entry.symbol"> · {{ preview.entry.symbol }}</template>
            </p>
            <p v-if="preview.entry.price">单价 {{ preview.entry.price }} 元，手续费 {{ preview.entry.fee }} 元</p>
            <p>现金变动 {{ preview.entry.cash_delta }} 元<span v-if="preview.entry.symbol">，持仓变动 {{ preview.entry.qty_delta }} 份</span></p>
            <div class="ledger-actions">
              <Button type="button" :disabled="busy" @click="confirm">确认记账</Button>
              <Button type="button" variant="outline" :disabled="busy || confirmUncertain" @click="clearPreview">取消预览</Button>
            </div>
          </div>
        </template>
        <h3>最近流水</h3>
        <p v-if="!account.history.length">暂无记账记录。</p>
        <div v-else class="ledger-scroll" tabindex="0" aria-label="最近流水表格">
          <table>
            <thead><tr><th scope="col">发生日期</th><th scope="col">事项</th><th scope="col">证券</th><th scope="col">持仓变动</th><th scope="col">单价（元）</th><th scope="col">手续费（元）</th><th scope="col">现金变动（元）</th><th scope="col">流水编号</th></tr></thead>
            <tbody><tr v-for="item in account.history" :key="item.id">
              <td>{{ item.day }}</td><td>{{ labels[item.kind] }}</td><td>{{ item.symbol || '—' }}</td>
              <td>{{ item.symbol ? item.qty_delta : '—' }}</td><td>{{ item.price || '—' }}</td><td>{{ item.fee || '—' }}</td>
              <td>{{ item.cash_delta }}</td><td>{{ item.id }} <Button v-if="status?.writable" :disabled="busy || confirmUncertain" @click="edit(item)">编辑</Button></td>
            </tr></tbody>
          </table>
        </div>
      </template>
    </section>
  </div>
</template>

<style scoped>
.ledger-section { display: grid; gap: .8rem; padding: 1rem; border: 1px solid color-mix(in srgb, currentColor 17%, transparent); border-radius: .65rem; }
.ledger-section :is(h2,h3,p) { margin: 0; }
.ledger-section h2 { font-size: 1.2rem; }
.ledger-form { display: flex; flex-wrap: wrap; gap: .75rem; align-items: end; margin: 0; border: 0; padding: 0; min-width: 0; }
.ledger-form label { flex: 1 1 9rem; max-width: 18rem; min-width: 0; }
.ledger-form input { width: 100%; }
.ledger-actions,.ledger-balance { display: flex; gap: .75rem; align-items: center; flex-wrap: wrap; }
.ledger-balance { justify-content: space-between; }
.holdings { display: flex; flex-wrap: wrap; gap: .5rem 1.2rem; }
.preview { border-style: dashed; }
.ledger-scroll { overflow-x: auto; }
.ledger-scroll table { width: 100%; border-collapse: collapse; text-align: left; }
.ledger-scroll :is(th,td) { padding: .55rem; border-bottom: 1px solid color-mix(in srgb,currentColor 15%,transparent); white-space: nowrap; }
</style>
