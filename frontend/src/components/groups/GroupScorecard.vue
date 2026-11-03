<template>
  <section class="jd-card">
    <div class="jd-card-header flex-header">
      <h2 class="jd-card-title">Suggestion scorecard</h2>
      <button type="button" class="jd-btn jd-btn-ghost jd-btn-sm" :disabled="loading" title="Refresh" @click="load">
        <i class="pi pi-refresh" :class="{ 'pi-spin': loading }"></i>
      </button>
    </div>
    <div class="jd-card-body scorecard">
      <div v-if="error" class="jd-alert error" role="alert">
        <i class="pi pi-exclamation-triangle"></i> {{ error }}
      </div>
      <template v-else-if="data">
        <div :class="['jd-alert', H.cls]" role="status"><i :class="['pi', H.icon]"></i> <b>{{ H.title }}</b> {{ H.text }}</div>
        <div v-if="!data.baseline_available" class="jd-alert warning">
          <i class="pi pi-exclamation-triangle"></i> SPY bars are unavailable — no baseline, so no verdict.
        </div>
        <div v-if="data.backfill?.meta?.error" class="jd-alert warning">
          <i class="pi pi-exclamation-triangle"></i> Last outcome backfill failed — numbers may be stale.
        </div>

        <div class="jd-table-wrap">
          <table class="jd-table">
            <thead>
              <tr><th>Horizon</th><th class="th-right">Suggestions (dates)</th><th class="th-right">Hit rate</th>
                <th class="th-right">SPY hit rate</th><th class="th-right">Mean return</th><th class="th-right">SPY mean</th>
                <th class="th-right">Excess vs SPY</th><th class="th-right">t (NW)</th><th>Verdict</th>
                <th class="th-right">Confidence IC (t · nights)</th></tr>
            </thead>
            <tbody>
              <tr v-for="h in data.horizons" :key="h.horizon">
                <td>{{ h.horizon }}d</td>
                <td class="td-right">{{ h.n }} ({{ h.n_dates }})</td>
                <td class="td-right">{{ pct(h.hit_rate) }}</td>
                <td class="td-right">{{ pct(h.base_hit_rate) }}</td>
                <td class="td-right">{{ spct(h.mean_ret) }}</td>
                <td class="td-right">{{ spct(h.base_mean_ret) }}</td>
                <td class="td-right">
                  {{ spct(h.mean_excess) }}<span v-if="h.n_base !== h.n" class="jd-src"> on {{ h.n_base }}</span>
                </td>
                <td class="td-right">{{ num(h.t_nw) }}</td>
                <td><span :class="['jd-badge', VERDICTS[h.verdict][0]]">{{ VERDICTS[h.verdict][1] }}</span></td>
                <td class="td-right">{{ num(h.ic.mean_ic, 3) }} ({{ num(h.ic.t_nw) }} · {{ h.ic.n_nights }})</td>
              </tr>
            </tbody>
          </table>
        </div>

        <p class="jd-src">
          Shortlisted buy suggestions, measured from the trade-date open to the close N sessions later — not the ledger's fills.
          Excess = suggestion return − SPY return over the same window, averaged per date; t uses Newey-West (lag N−1).
          A verdict needs ≥ {{ data.min_dates }} dates and |t| ≥ {{ data.t_threshold }}.
          A stock's hit rate is not directly comparable with an index's; the verdict uses excess return only.
          Range {{ data.first_date ?? '—' }} → {{ data.last_date ?? '—' }} · {{ data.pending }} recommendations awaiting outcomes
          · outcomes updated {{ fmtTime(data.backfill?.last_run_at) }}.
        </p>
      </template>
      <div v-else-if="loading" class="jd-empty"><p>Loading…</p></div>
    </div>
  </section>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { getGroupScorecard } from '@/api/strategyGroups'
import { detailOf } from '@/composables/useApiError'

const props = defineProps({
  groupId: { type: String, required: true },
})

const HEADLINES = {
  insufficient: { cls: 'info', icon: 'pi-info-circle', title: 'Not enough history.', text: 'Too few evaluated dates to tell these suggestions apart from holding SPY. Treat them as unproven.' },
  indistinguishable: { cls: 'warning', icon: 'pi-exclamation-circle', title: 'Not distinguishable from SPY.', text: 'On the same dates these suggestions did not beat simply holding SPY by more than chance. Do not read them as an edge.' },
  below_base: { cls: 'error', icon: 'pi-exclamation-triangle', title: 'Worse than SPY.', text: 'On at least one horizon, holding SPY on the same dates did better than these suggestions (t ≤ −2).' },
  above_base: { cls: 'success', icon: 'pi-check-circle', title: 'Ahead of SPY on all three horizons (t ≥ 2).', text: 'Past record only. Several groups and horizons are compared, so a strong number can still be luck.' },
}
const VERDICTS = { above_base: ['green', 'above SPY'], below_base: ['red', 'below SPY'], indistinguishable: ['yellow', '≈ SPY'], insufficient: ['gray', 'too few dates'] }
const pct = (v) => (v == null ? '—' : `${(v * 100).toFixed(1)}%`)
const spct = (v) => (v == null ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(2)}%`)
const num = (v, d = 2) => (v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(d)}`)

const fmtTime = (iso) => {
  if (!iso) return '—'
  return new Date(iso).toLocaleString(undefined, {
    month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit',
  })
}

const data = ref(null)
const loading = ref(false)
const error = ref(null)

const H = computed(() => HEADLINES[data.value?.headline] ?? HEADLINES.insufficient)

async function load() {
  const groupId = props.groupId
  loading.value = true
  error.value = null
  try {
    const res = await getGroupScorecard(groupId)
    if (groupId !== props.groupId) return
    data.value = res.data
  } catch (e) {
    if (groupId !== props.groupId) return
    error.value = detailOf(e, 'Failed to load the scorecard')
  }
  loading.value = false
}

onMounted(load)
</script>

<style scoped>
.flex-header { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.scorecard { display: flex; flex-direction: column; gap: 16px; }
</style>
