<script setup lang="ts">
import { ref, watch } from 'vue'

type Trade = { edit_id?:string, day:string, event:string, code:string, quantity:string, price:string, fee:string }
type Receipt = { id:string, status:string, reason:string, trade:Trade }
type Preview = { id:string, summary:{before?:{date:string,code:string,event:string,quantity:string,price:string,fee:string},replay_from?:string,replay_through?:string,unit_nav?:string,cash:string, quantity:string, cash_delta:string} }
const enabled = ref(false), key = ref(''), unlocked = ref(false), busy = ref(false)
const portfolio = ref(''), message = ref(''), receipts = ref<Receipt[]>([])
const history = ref<Trade[]>([])
const emptyTrade = () => ({day:'',event:'BUY',code:'',quantity:'',price:'',fee:'0'})
const preview = ref<Preview>(), uncertain = ref(false)
const trade = ref<Trade>(emptyTrade())
const eventNames:Record<string,string>={BUY:'买入',SELL:'卖出',INTERNAL_TRANSFER_IN:'内部划入'}
const labels:Record<string,string> = {pending:'待入账', applied:'已入账', rejected:'已拒绝'}
async function api(route:string, body?:unknown) {
  const res = await fetch('/api/strategy-entries/'+route, {method: body ? 'POST' : 'GET',
    credentials:'omit', redirect:'error',cache:'no-store',
    headers: {Authorization:'Bearer '+key.value,...(body?{'Content-Type':'application/json'}:{})},
    body:body?JSON.stringify(body):undefined})
  if (!res.ok) {
    const response = await res.json().catch(()=>null)
    if(route==='confirm' && res.status===409) { uncertain.value=false; preview.value=undefined }
    throw new Error(typeof response?.detail === 'string' ? response.detail : '请求失败：'+res.status)
  }
  return res.json()
}
async function load() {
  const r = await api('requests')
  history.value = (await api('trades')).trades
  portfolio.value = r.portfolio; receipts.value = r.requests; unlocked.value = true
}
async function run(fn:()=>Promise<void>) {
  if(busy.value) return
  busy.value=true; message.value=''
  try {await fn()} catch(e) {message.value = e instanceof Error ? e.message : '请求未完成'} finally {busy.value=false}
}
watch(trade,()=>{preview.value=undefined},{deep:true,flush:'sync'})
async function prepare() {preview.value = await api('preview',trade.value)}
async function confirm() {
  if(!preview.value) return
  uncertain.value=true
  const r=await api('confirm',{id:preview.value.id})
  uncertain.value=false; preview.value=undefined
  trade.value=emptyTrade(); message.value='确认请求编号：'+r.id
  await load()
}
void api('status').then(x=>enabled.value=x.enabled).catch(()=>{message.value='无法读取策略录入状态'})
</script>
<template>
<div v-if="enabled" class="ledger-section">
  <h3>补录已成交的策略买卖</h3>
  <p>只记账，不下单。需要当日收盘行情；已发建议不改、不重发，下个交易日照常计算。</p>
  <form v-if="!unlocked" @submit.prevent="run(load)">
    <label>访问令牌 <input v-model="key" required type="password" autocomplete="off" :disabled="busy"></label>
    <button :disabled="busy">打开策略账本</button>
  </form>
  <template v-else>
    <p>策略组合：{{ portfolio }} <button :disabled="busy || uncertain" @click="key=''; unlocked=false; preview=undefined; receipts=[]; history=[]; trade=emptyTrade(); message=''">锁定</button></p>
    <h4>已记成交</h4>
    <ul><li v-for="row in history.slice().reverse()" :key="row.edit_id">{{ row.day }} · {{ row.code }} · {{ eventNames[row.event] }} {{ row.quantity }} × {{ row.price }}，手续费 {{ row.fee }}
      <button :disabled="busy || uncertain" @click="trade={...row}">编辑</button></li></ul>
    <p v-if="trade.edit_id">正在更正历史成交。只重算账本和净值，过去发出的建议保持原样，不会重发。
      <button :disabled="busy || uncertain" @click="trade=emptyTrade()">取消编辑</button></p>
    <form @submit.prevent="run(prepare)">
      <fieldset class="ledger-form" :disabled="busy || uncertain">
        <label>成交日 <input v-model="trade.day" type="date" required></label>
        <label>方向 <select v-model="trade.event"><option value="BUY">买入</option><option value="SELL">卖出</option><option v-if="trade.edit_id" value="INTERNAL_TRANSFER_IN">内部划入（策略现金扣款）</option></select></label>
        <label>证券代码 <input v-model.trim="trade.code" required></label>
        <label>成交数量 <input v-model="trade.quantity" inputmode="numeric" required></label>
        <label>成交单价 <input v-model="trade.price" inputmode="decimal" required></label>
        <label>实际手续费 <input v-model="trade.fee" inputmode="decimal" required></label>
        <button :disabled="!!preview">预览</button>
      </fieldset>
    </form>
    <div v-if="preview">
      <p v-if="preview.summary.before">原成交：{{ preview.summary.before.date }} · {{ preview.summary.before.code }} {{ eventNames[preview.summary.before.event] }} {{ preview.summary.before.quantity }} × {{ preview.summary.before.price }}，费 {{ preview.summary.before.fee }}。<br>更正为：{{ trade.day }} · {{ trade.code }} {{ eventNames[trade.event] }} {{ trade.quantity }} × {{ trade.price }}，费 {{ trade.fee }}。</p>
      <p v-if="preview.summary.replay_from">更正范围 {{ preview.summary.replay_from }} 至 {{ preview.summary.replay_through }}，重算后单位净值 {{ preview.summary.unit_nav }}。</p>
      <p>现金变动 {{ preview.summary.cash_delta }} 元；入账后现金 {{ preview.summary.cash }} 元，该证券持仓 {{ preview.summary.quantity }} 份。</p>
      <button :disabled="busy" @click="run(confirm)">{{ uncertain?'重试同一笔确认':'确认提交' }}</button>
      <button :disabled="busy || uncertain" @click="preview=undefined">取消</button>
      <p v-if="uncertain">提交结果待核实，请勿另录一笔。</p>
    </div>
    <h4>最近请求 <button :disabled="busy" @click="run(load)">刷新状态</button></h4>
    <p v-if="!receipts.length">暂无已确认请求。</p>
    <ul><li v-for="r in receipts" :key="r.id">{{ r.trade.day }} · {{ r.trade.code }} · {{ eventNames[r.trade.event] }} {{ r.trade.quantity }} 份 · {{ labels[r.status] }} {{ r.reason }} · {{ r.id }}</li></ul>
  </template>
  <p role="status">{{ message }}</p>
</div>
</template>
