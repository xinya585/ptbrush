import { defineComponent, ref, computed, onMounted, onBeforeUnmount } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../api.js';

/**
 * 任务屏：后台定时任务的实时倒计时。
 *
 * 一块真彩屏：渐变背景跟着最近到点的任务换色，
 * 秒级跳字，任务到点时闪一下再去对表。数据只来自 /api/screen/tasks，
 * 前端自己走秒，所以网络慢也不会让倒计时卡住。
 */

function pad(n) {
    return String(n).padStart(2, '0');
}

function fmtRemain(seconds) {
    const s = Math.max(0, Math.floor(seconds));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    if (d > 0) return `${d} 天 ${pad(h)}:${pad(m)}:${pad(sec)}`;
    if (h > 0) return `${pad(h)}:${pad(m)}:${pad(sec)}`;
    return `${pad(m)}:${pad(sec)}`;
}

export default defineComponent({
    name: 'Screen',
    setup() {
        const loading = ref(false);
        const available = ref(true);
        const note = ref('');
        const rows = ref([]);
        // 服务器时间 - 本地时间（秒）：容器时钟和浏览器差几分钟时，倒计时也不会偏
        const nowOffset = ref(0);
        const tick = ref(Date.now());
        const auto = ref(true);
        const bezel = ref(null);
        const grid = ref(null);

        let tickTimer = null;
        let pollTimer = null;
        let alive = true;

        // 全屏时按任务数挑一个能把末行填满的列数，避免右下角空一大片
        function fitColumns() {
            const el = grid.value;
            if (!el) return;
            if (!document.fullscreenElement) {
                el.style.removeProperty('grid-template-columns');
                return;
            }
            const n = rest.value.length;
            if (!n) return;
            const w = window.innerWidth || 1440;
            const h = window.innerHeight || 900;
            const maxC = Math.max(2, Math.min(7, Math.floor(w / 190)));
            const ideal = Math.min(maxC, Math.max(2, Math.round(Math.sqrt(n * (w / h)))));
            let best = maxC;
            let bestCost = Infinity;
            for (let c = 2; c <= maxC; c += 1) {
                const rows2 = Math.ceil(n / c);
                const empty = c * rows2 - n;
                const cost = empty * 2.2 + Math.abs(c - ideal) * 1.4;
                if (cost < bestCost) { bestCost = cost; best = c; }
            }
            el.style.gridTemplateColumns = `repeat(${best}, minmax(0, 1fr))`;
        }

        function onFullChange() { fitColumns(); }
        function onWinResize() { if (document.fullscreenElement) fitColumns(); }

        const clock = computed(() => {
            const d = new Date(tick.value + nowOffset.value * 1000);
            const week = '日一二三四五六'[d.getDay()];
            return {
                time: `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`,
                date: `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`,
                week: `周${week}`,
            };
        });

        const tasks = computed(() => rows.value.map((r) => {
            const nowMs = tick.value + nowOffset.value * 1000;
            const total = Number(r.interval) || 0;
            const remain = r.next_run ? Math.max(0, r.next_run - (tick.value / 1000 + nowOffset.value)) : null;
            const percent = remain !== null && total > 0
                ? Math.min(100, Math.max(0, (1 - remain / total) * 100))
                : null;
            const nextDate = r.next_run ? new Date(r.next_run * 1000) : null;
            // 不在今天触发的任务只报时分会被误读成"待会儿"，带上月日更清楚
            const today = new Date(nowMs);
            const sameDay = nextDate
                && nextDate.getFullYear() === today.getFullYear()
                && nextDate.getMonth() === today.getMonth()
                && nextDate.getDate() === today.getDate();
            return {
                ...r,
                remain,
                remainText: remain === null ? '待排期' : fmtRemain(remain),
                // 超过一天的倒计时位数多，单独给个小字号，避免在卡片里折成两行
                long: remain !== null && remain >= 86400,
                nextText: !nextDate
                    ? ''
                    : (sameDay
                        ? `${pad(nextDate.getHours())}:${pad(nextDate.getMinutes())}:${pad(nextDate.getSeconds())}`
                        : `${pad(nextDate.getMonth() + 1)}-${pad(nextDate.getDate())} ${pad(nextDate.getHours())}:${pad(nextDate.getMinutes())}`),
                percent,
                // 到点还没换下一次：说明正在跑（或调度线程正忙），先标出来别再催
                due: remain !== null && remain <= 0,
                soon: remain !== null && remain > 0 && remain <= 60,
            };
        }));

        const hero = computed(() => {
            const list = tasks.value;
            if (!list.length) return null;
            return list.find((t) => !t.pending && !t.due) || list[0];
        });

        const rest = computed(() => {
            const head = hero.value;
            return tasks.value.filter((t) => !head || t.id !== head.id);
        });

        const overdue = computed(() => tasks.value.some((t) => t.due));

        const heroTone = computed(() => (hero.value && hero.value.accent) || 'mint');

        function scheduleNext() {
            if (!alive) return;
            if (pollTimer) {
                clearTimeout(pollTimer);
                pollTimer = null;
            }
            // 关掉「自动对表」就不再后台轮询，只按「刷新」手动对表，
            // 否则开关看着关了、请求还在每 15 秒发一次，名不副实。
            if (!auto.value) return;
            // 有任务到点时就 3 秒一对表，等调度器把 next_run 推到下一轮
            const delay = overdue.value ? 3000 : 20000;
            pollTimer = setTimeout(() => { load(true); }, delay);
        }

        async function load(silent) {
            if (!alive) return;
            if (!silent) loading.value = true;
            try {
                const data = await api.get('/api/screen/tasks');
                available.value = !!data.available;
                note.value = data.note || '';
                rows.value = data.tasks || [];
                if (data.now) nowOffset.value = data.now - Date.now() / 1000;
            } catch (e) {
                if (!silent) ElMessage.error(e.message || '读取任务倒计时失败');
            } finally {
                loading.value = false;
                tick.value = Date.now();
                scheduleNext();
            }
        }

        async function toggleFull() {
            const el = bezel.value;
            if (!el) return;
            try {
                if (document.fullscreenElement) {
                    await document.exitFullscreen();
                } else if (el.requestFullscreen) {
                    await el.requestFullscreen();
                } else {
                    ElMessage.info('当前浏览器不支持全屏，按 F11 也能全屏看');
                }
            } catch (e) {
                ElMessage.warning('浏览器拒绝了全屏请求，可以按 F11');
            }
        }

        onMounted(() => {
            alive = true;
            load(false);
            tickTimer = setInterval(() => { tick.value = Date.now(); }, 500);
            document.addEventListener('fullscreenchange', onFullChange);
            window.addEventListener('resize', onWinResize);
        });

        onBeforeUnmount(() => {
            alive = false;
            if (tickTimer) clearInterval(tickTimer);
            if (pollTimer) clearTimeout(pollTimer);
            document.removeEventListener('fullscreenchange', onFullChange);
            window.removeEventListener('resize', onWinResize);
            tickTimer = null;
            pollTimer = null;
        });

        return {
            loading, available, note, tasks, hero, rest, clock, overdue, heroTone,
            auto, bezel, grid, load, toggleFull,
        };
    },
    template: `
        <div class="sites-page scr-page" v-loading="loading">
            <div class="sites-header">
                <div>
                    <div class="sites-title">任务屏</div>
                    <div class="sites-sub">后台任务倒计时 · 每秒跳字，20 秒对一次表</div>
                </div>
                <div class="sites-actions">
                    <el-switch v-model="auto" active-text="自动对表" @change="load(true)" />
                    <el-button :loading="loading" @click="load(false)">刷新</el-button>
                    <el-button type="primary" plain @click="toggleFull">全屏看屏</el-button>
                </div>
            </div>

            <div class="scr-bezel" ref="bezel" :class="'tone-' + heroTone">
                <div class="scr-panel">
                    <div class="scr-aurora"></div>
                    <div class="scr-glass"></div>

                    <div class="scr-topbar">
                        <div class="scr-brand">
                            <span class="scr-dot"></span>
                            <span class="scr-brand-text">PTBRUSH · TASK MONITOR</span>
                        </div>
                        <div class="scr-clock">
                            <span class="scr-clock-time">{{ clock.time }}</span>
                            <span class="scr-clock-date">{{ clock.date }} {{ clock.week }}</span>
                        </div>
                        <div class="scr-live" :class="{ 'is-overdue': overdue }">
                            {{ overdue ? 'DUE' : 'LIVE' }}
                        </div>
                    </div>

                    <div v-if="!available" class="scr-empty">
                        <div class="scr-empty-title">没有在跑的后台调度</div>
                        <div class="scr-empty-text">{{ note || '当前进程只提供网页，没有可倒计时的任务' }}</div>
                    </div>

                    <template v-else>
                        <div v-if="hero" class="scr-hero">
                            <div class="scr-hero-left">
                                <div class="scr-hero-tag">下一个任务 · {{ hero.group }}</div>
                                <div class="scr-hero-name">{{ hero.name }}</div>
                                <div class="scr-hero-hint">{{ hero.hint }}</div>
                                <div class="scr-hero-cycle">{{ hero.interval_text || '不定周期' }}</div>
                            </div>
                            <div class="scr-hero-right">
                                <div class="scr-hero-count" :class="{ 'is-due': hero.due, 'is-soon': hero.soon, 'is-long': hero.long }">
                                    {{ hero.due ? '执行中' : hero.remainText }}
                                </div>
                                <div class="scr-hero-bar">
                                    <i v-if="hero.percent !== null" :style="{ width: hero.percent + '%' }"></i>
                                    <i v-else class="is-indet"></i>
                                </div>
                                <div class="scr-hero-foot">
                                    {{ hero.due ? '已到点，等调度器收尾后自动续下一轮' : ('距下次触发 · ' + hero.nextText) }}
                                </div>
                            </div>
                        </div>

                        <div class="scr-grid" ref="grid">
                            <div
                                v-for="t in rest"
                                :key="t.id"
                                class="scr-card"
                                :class="['tone-' + t.accent, { 'is-due': t.due, 'is-soon': t.soon }]">
                                <div class="scr-card-head">
                                    <span class="scr-card-name">{{ t.name }}</span>
                                    <span class="scr-card-group">{{ t.group }}</span>
                                </div>
                                <div class="scr-card-count" :class="{ 'is-long': t.long }">{{ t.due ? '执行中' : t.remainText }}</div>
                                <div class="scr-card-bar">
                                    <i v-if="t.percent !== null" :style="{ width: t.percent + '%' }"></i>
                                    <i v-else class="is-indet"></i>
                                </div>
                                <div class="scr-card-meta">
                                    <span class="scr-card-cycle">{{ t.interval_text || '不定周期' }}</span>
                                    <span v-if="t.nextText" class="scr-card-next">下次 {{ t.nextText }}</span>
                                </div>
                            </div>
                        </div>

                        <div class="scr-foot">
                            <span>共 {{ tasks.length }} 个后台任务</span>
                            <span v-if="overdue" class="scr-foot-warn">有任务到点，正在等调度结果</span>
                            <span v-else>倒计时按容器时钟走，页面关掉不影响任务</span>
                        </div>
                    </template>
                </div>

                <div class="scr-chin">
                    <span class="scr-chin-led"></span>
                    <span class="scr-chin-logo">PTBrush</span>
                    <span class="scr-chin-sub">TASK MONITOR</span>
                </div>
            </div>
        </div>
    `,
});
