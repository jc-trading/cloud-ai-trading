<template>
  <section class="jd-card">
    <div class="jd-card-header flex-header">
      <h2 class="jd-card-title">Intraday</h2>
      <div class="header-right">
        <input v-model="day" class="jd-input jd-mono day-input" type="date" aria-label="Session date" @change="load" />
        <button type="button" class="jd-btn jd-btn-ghost jd-btn-sm" :disabled="loading" title="Refresh" @click="load">
          <i class="pi pi-refresh" :class="{ 'pi-spin': loading }"></i>
        </button>
      </div>
    </div>
    <div class="jd-card-body intraday">
      <div class="jd-alert info"><i class="pi pi-info-circle"></i> live = IEX feed; scorecard is optimistic for scalping</div>

      <div v-if="engineError" class="jd-alert error" role="alert">
        <i class="pi pi-exclamation-triangle"></i> {{ engineError }}
      </div>
      <div class="jd-metrics">
        <div class="jd-metric">
          <div class="k">engine</div>
          <div class="v">
            <span v-if="!engine" class="jd-badge gray">—</span>
            <span v-else-if="!hb" class="jd-badge gray">engine not running</span>
            <span v-else :class="['jd-badge', chip.cls]">{{ chip.text }}</span>
          </div>
        </div>
        <div class="jd-metric"><div class="k">gating</div><div class="v">{{ hb?.meta?.groups?.[groupName]?.gating ?? '—' }}</div></div>
        <div class="jd-metric"><div class="k">cursor (ET)</div><div class="v">{{ etTime(me?.cursor_ts) }}</div></div>
        <div class="jd-metric"><div class="k">group fail-closed</div><div class="v">{{ me?.fail_closed_reason || '—' }}</div></div>
        <div class="jd-metric"><div class="k">entries paused</div><div class="v">{{ me?.entries_paused_reason || '—' }}</div></div>
        <div class="jd-metric"><div class="k">minutes live / catch-up</div><div class="v">{{ me?.minutes_live ?? '—' }} / {{ me?.minutes_catchup ?? '—' }}</div></div>
        <div class="jd-metric"><div class="k">lots / pending</div><div class="v">{{ me?.lots?.length ?? 0 }} / {{ me?.pending?.length ?? 0 }}</div></div>
        <div class="jd-metric"><div class="k">session closed (ET)</div><div class="v">{{ me?.session_closed_at ? etTime(me.session_closed_at) : '—' }}</div></div>
      </div>

      <div v-if="me?.lots?.length" class="jd-table-wrap">
        <table class="jd-table">
          <thead>
            <tr><th>Symbol</th><th class="th-right">Shares</th><th class="th-right">Avg cost</th><th class="th-right">Stop</th>
              <th class="th-right">Target</th><th>Flatten (ET)</th></tr>
          </thead>
          <tbody>
            <tr v-for="l in me.lots" :key="l.symbol">
              <td>{{ l.symbol }}</td><td class="td-right">{{ l.shares }}</td><td class="td-right">{{ l.avg_cost }}</td>
              <td class="td-right">{{ l.stop }}</td><td class="td-right">{{ l.target ?? '—' }}</td>
              <td class="jd-mono">{{ etTime(l.flatten_decide_ts) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="error" class="jd-alert error" role="alert">
        <i class="pi pi-exclamation-triangle"></i> {{ error }}
      </div>
      <template v-else-if="data">
        <DataTable
          :columns="eventColumns"
          :data="data.events"
          :row-key="(r) => `${r.minute_ts}#${r.seq}`"
          :page-size="25"
          :loading="loading"
        >
          <template #cell:minute_ts="{ value }">
            <span class="jd-mono">{{ etTime(value) }}</span>
          </template>
          <template #cell:kind="{ value }">
            <span :class="['jd-badge', kindColor(value)]">{{ value }}</span>
          </template>
          <template #empty>
            <div class="jd-empty"><i class="pi pi-list"></i><p>No events on {{ data.date }}.</p></div>
          </template>
        </DataTable>

        <div>
          <div class="jd-h2">Fills</div>
          <div v-if="data.fills.length" class="jd-table-wrap">
            <table class="jd-table">
              <thead>
                <tr><th>Filled (ET)</th><th>Symbol</th><th>Side</th><th class="th-right">Price</th><th class="th-right">Raw price</th>
                  <th class="th-right">Qty</th><th>Event ref</th></tr>
              </thead>
              <tbody>
                <tr v-for="f in data.fills" :key="f.event_ref">
                  <td class="jd-mono">{{ etTime(f.filled_at) }}</td><td>{{ f.symbol }}</td><td>{{ f.side }}</td>
                  <td class="td-right">{{ f.price ?? '—' }}</td><td class="td-right">{{ f.raw_price ?? '—' }}</td>
                  <td class="td-right">{{ f.qty ?? '—' }}</td><td class="jd-mono">{{ f.event_ref }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="d-nodata">No fills on {{ data.date }}.</p>
        </div>

        <div>
          <div class="jd-h2">Parity</div>
          <p v-if="!data.parity" class="d-nodata">No parity row for {{ data.date }} yet — the nightly parity task writes it after the EOD SIP files land.</p>
          <div v-else class="jd-metrics">
            <div class="jd-metric">
              <div class="k">status</div>
              <div class="v"><span :class="['jd-badge', parityColor(data.parity.status)]">{{ data.parity.status }}</span></div>
            </div>
            <div class="jd-metric"><div class="k">journal match</div><div class="v">{{ mark(data.parity.journal_match) }}</div></div>
            <div class="jd-metric"><div class="k">mismatches</div><div class="v">{{ data.parity.mismatches ?? '—' }}</div></div>
            <div class="jd-metric"><div class="k">live</div><div class="v">{{ data.parity.live?.fills ?? '—' }} fills / {{ data.parity.live?.pnl ?? '—' }}</div></div>
            <div class="jd-metric"><div class="k">sip</div><div class="v">{{ sipText(data.parity.sip) }}</div></div>
            <div class="jd-metric"><div class="k">price diff bps (median)</div><div class="v">{{ data.parity.sip?.price_diff_bps_median ?? '—' }}</div></div>
            <div class="jd-metric">
              <div class="k">backtest</div>
              <div class="v">{{ data.parity.backtest?.fills ?? '—' }} fills / {{ data.parity.backtest?.pnl ?? '—' }} / {{ mark(data.parity.backtest?.match) }}</div>
            </div>
            <div class="jd-metric"><div class="k">feeds</div><div class="v">{{ feedsText(data.parity.feeds) }}</div></div>
            <div class="jd-metric"><div class="k">cost model</div><div class="v">{{ data.parity.cost_model ?? '—' }}</div></div>
          </div>
        </div>
      </template>
      <div v-else-if="loading" class="jd-empty"><p>Loading…</p></div>
    </div>
  </section>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import DataTable from '@/components/common/DataTable.vue'
import { getEngine, getGroupIntraday } from '@/api/intraday'
import { detailOf } from '@/composables/useApiError'
import { etTime, engineChip } from '@/composables/useIntraday'

const props = defineProps({
  groupId: { type: String, required: true },
  groupName: { type: String, required: true },
})

const day = ref('')
const data = ref(null)
const engine = ref(null)
const loading = ref(false)
const error = ref(null)
const engineError = ref(null)

const hb = computed(() => engine.value?.heartbeat ?? null)
const me = computed(() => engine.value?.groups?.find((g) => g.group_id === props.groupId) || null)
const chip = computed(() => engineChip(hb.value?.meta, hb.value?.age_s))

const eventColumns = [
  { key: 'minute_ts', header: 'Bar (ET)' },
  { key: 'kind', header: 'Kind', align: 'center', filterable: true, filterLabel: 'Kind' },
  { key: 'side', header: 'Side' },
  { key: 'symbol', header: 'Symbol', filterable: true, filterLabel: 'Symbol' },
  { key: 'order_kind', header: 'Order' },
  { key: 'reason', header: 'Reason' },
  { key: 'raw_price', header: 'Raw price', align: 'right' },
  { key: 'qty', header: 'Qty', align: 'right' },
  { key: 'score', header: 'Score', align: 'right' },
  { key: 'mode', header: 'Mode' },
  { key: 'feed', header: 'Feed' },
]

const kindColor = (k) => ({ order: 'gray', fill: 'green', expire: 'yellow', cancel: 'red' }[k] || 'gray')
const parityColor = (s) => ({ ok: 'green', mismatch: 'red', engine_unfinished: 'gray' }[s] || 'gray')
const mark = (v) => (v === true ? '✓' : v === false ? '✗' : '—')
const feedsText = (feeds) => Object.entries(feeds || {}).map(([k, v]) => k + ' ' + v).join(', ') || '—'

const sipText = (sip) => {
  if (!sip) return '—'
  if (sip.status !== 'ok') return `SIP ${sip.status}`
  return `${sip.fills} fills / ${sip.pnl} / ${sip.matched}·${sip.only_live}·${sip.only_sip}`
}

async function load() {
  const groupId = props.groupId
  loading.value = true
  error.value = null
  engineError.value = null
  const [dayRes, engineRes] = await Promise.allSettled([
    getGroupIntraday(groupId, day.value || null),
    getEngine(),
  ])
  if (groupId !== props.groupId) return
  if (dayRes.status === 'fulfilled') {
    data.value = dayRes.value.data
    day.value = dayRes.value.data.date
  } else {
    error.value = detailOf(dayRes.reason, 'Failed to load the intraday day')
  }
  if (engineRes.status === 'fulfilled') {
    engine.value = engineRes.value.data
  } else {
    engine.value = null
    engineError.value = detailOf(engineRes.reason, 'Failed to load the engine state')
  }
  loading.value = false
}

onMounted(load)
</script>

<style scoped>
.flex-header { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.header-right { display: flex; align-items: center; gap: 8px; }
.day-input { width: auto; }
.intraday { display: flex; flex-direction: column; gap: 16px; }
</style>
