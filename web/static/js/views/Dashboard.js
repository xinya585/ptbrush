import { defineComponent, computed, reactive, ref, onMounted, onUnmounted } from 'vue';
import { ElMessage, ElMessageBox } from 'element-plus';
import { api } from '../api.js';
import { formatBytes, formatSpeed, formatGiB, truncate } from '../utils.js';
import { festiveSkin, dismissFestive } from '../festive.js';

export default defineComponent({
    name: 'Dashboard',
    setup() {
        const stats = reactive({
            upspeed: 0,
            dlspeed: 0,
            up_total: 0,
            dl_total: 0,
            // 初始为 null：第一帧还没拿到数据时显示「—」，别先闪一个「0 GiB」
            free_space: null,
            timestamp: '',
        });
        const torrents = ref([]);
        // 活跃种子数：qB 连不上时为 null（卡片显示「—」），和做种体积/管理种子保持同一口径
        const totalActive = ref(null);
        const managedCount = ref(null);
        // 做种体积（字节）：qB 连不上时为 null，卡片显示「—」
        const seedVolume = ref(null);
        // 未识别（认不出站点归属的种子）：{ count, size, items } | null
        const unrecognized = ref(null);
        const statsConfigured = ref(true);
        const statsStale = ref(false);
        const health = ref({ ok: true, missing: [] });

        // 节日装饰（元旦 / 新年）：只在时间窗口内出现，过点自动消失；点「收起」立即隐藏。
        // 逻辑全在 festive.js 里，这里只负责拿一次快照 + 收起时把本地开关写上。
        const festive = ref(festiveSkin());
        function closeFestive() {
            dismissFestive();
            festive.value = null;
        }

        async function loadStats() {
            try {
                const data = await api.get('/api/stats');
                statsConfigured.value = data.configured !== false;
                statsStale.value = !!data.stale;
                Object.assign(stats, data.status);
                torrents.value = data.torrents;
                totalActive.value = typeof data.total_active === 'number' ? data.total_active : null;
                managedCount.value = typeof data.total_managed === 'number' ? data.total_managed : null;
                seedVolume.value = typeof data.seed_volume === 'number' ? data.seed_volume : null;
                unrecognized.value = data.unrecognized && typeof data.unrecognized === 'object'
                    ? data.unrecognized
                    : null;
            } catch (e) {
                console.error('加载统计数据出错:', e);
            }
        }

        // 六块状态卡：数字统一走 LED 面板
        const statCards = computed(() => [
            { label: '上传速度', unit: 'MiB/s', val: formatSpeed(stats.upspeed) },
            { label: '下载速度', unit: 'MiB/s', val: formatSpeed(stats.dlspeed) },
            {
                label: '活跃种子数',
                unit: '',
                // qB 连不上时后端回 null：显示「—」，别把空值渲染成 "null"
                val: totalActive.value === null || totalActive.value === undefined
                    ? '—'
                    : String(totalActive.value),
            },
            {
                label: '管理种子',
                unit: '个',
                tip: '认得出站点归属的种子数（不计入未识别）。认不出的种子单独列在下面的「未识别」一类里，两类加起来才是下载器刷流分类里的总数。',
                val: managedCount.value === null || managedCount.value === undefined
                    ? '—'
                    : String(managedCount.value),
            },
            {
                // 刷流占着盘的那部分：已下完且正在做种的种子体积合计
                label: '做种体积',
                unit: 'GiB',
                tip: '本软件管理范围内已下完、正在做种的种子体积合计，也就是刷流当前占用的磁盘体积',
                val: seedVolume.value === null || seedVolume.value === undefined
                    ? '—'
                    : formatGiB(seedVolume.value),
            },
            {
                // 剩余空间：后端在 qB 读不到时回 None，这里必须显示「—」。
                // 以前落到 formatGiB(0) 上显示「0 GiB」，看着像磁盘已经满了。
                label: '剩余空间',
                unit: 'GiB',
                val: stats.free_space === null || stats.free_space === undefined
                    ? '—'
                    : formatGiB(stats.free_space),
            },
        ]);

        // ---- 未识别这一类（认不出站点归属的种子）：单独一块，不混进管理种子 ----
        const STATE_TEXT = {
            stalledUP: '做种中',
            forcedUP: '强制做种',
            queuedUP: '排队做种',
            checkingUP: '校验中',
            uploading: '上传中',
            pausedUP: '已暂停',
            stalledDL: '下载停滞',
            downloading: '下载中',
            queuedDL: '排队下载',
            checkingDL: '校验中',
            metaDL: '取元数据',
            forcedDL: '强制下载',
            error: '出错',
            missingFiles: '文件缺失',
            moving: '移动中',
        };

        function stateText(state) {
            return STATE_TEXT[state] || (state || '未知');
        }

        // 加种时间用短格式：今年不带年份
        function shortTs(epochSec) {
            const n = Number(epochSec);
            if (!n || n <= 0) return '—';
            const d = new Date(n * 1000);
            if (isNaN(d.getTime())) return '—';
            const mm = String(d.getMonth() + 1).padStart(2, '0');
            const dd = String(d.getDate()).padStart(2, '0');
            const hh = String(d.getHours()).padStart(2, '0');
            const mi = String(d.getMinutes()).padStart(2, '0');
            const prefix = d.getFullYear() === new Date().getFullYear() ? '' : d.getFullYear() + '-';
            return prefix + mm + '-' + dd + ' ' + hh + ':' + mi;
        }

        const unrecognizedView = computed(() => {
            const u = unrecognized.value;
            if (!u || !u.count) return null;
            return {
                count: u.count,
                sizeText: formatGiB(u.size || 0),
                items: (u.items || []).map((it) => ({
                    hash: it.hash,
                    name: it.name || '(无名字)',
                    siteHint: it.site_hint || '—',
                    sizeText: formatBytes(it.size || 0),
                    stateText: stateText(it.state),
                    addedText: shortTs(it.added_on),
                    ratio: Number(it.ratio || 0),
                })),
            };
        });

        // ---- 免费期监控：剩余多久、是否已结束 ----
        function parseFreeTime(str) {
            if (!str) return null;
            const d = new Date(String(str).replace(' ', 'T'));
            return isNaN(d.getTime()) ? null : d;
        }

        function freeLeftOf(row) {
            const d = parseFreeTime(row && row.free_end_time);
            if (!d) return { text: '—', cls: '' };
            const mins = Math.round((d.getTime() - Date.now()) / 60000);
            if (mins <= 0) return { text: '已结束', cls: 'free-over' };
            const cls = mins <= 60 ? 'free-urgent' : (mins <= 180 ? 'free-soon' : '');
            if (mins < 60) return { text: mins + ' 分钟', cls };
            const hours = mins / 60;
            return { text: (hours >= 10 ? hours.toFixed(0) : hours.toFixed(1)) + ' 小时', cls };
        }

        // 表里用短时间（今年不带年份），省宽度
        function freeEndShort(str) {
            if (!str) return '-';
            const d = parseFreeTime(str);
            if (!d) return str;
            const mm = String(d.getMonth() + 1).padStart(2, '0');
            const dd = String(d.getDate()).padStart(2, '0');
            const hh = String(d.getHours()).padStart(2, '0');
            const mi = String(d.getMinutes()).padStart(2, '0');
            const prefix = d.getFullYear() === new Date().getFullYear() ? '' : d.getFullYear() + '-';
            return prefix + mm + '-' + dd + ' ' + hh + ':' + mi;
        }

        // 快到期排前面，已结束的沉底
        const sortedTorrents = computed(() => {
            const rows = (torrents.value || []).slice();
            rows.sort((a, b) => {
                const da = parseFreeTime(a.free_end_time);
                const db = parseFreeTime(b.free_end_time);
                const ta = da ? da.getTime() : Number.MAX_SAFE_INTEGER;
                const tb = db ? db.getTime() : Number.MAX_SAFE_INTEGER;
                const oa = da && da.getTime() <= Date.now();
                const ob = db && db.getTime() <= Date.now();
                if (oa !== ob) return oa ? 1 : -1;
                return ta - tb;
            });
            return rows;
        });

        // 已上传 / 已下载相对种子体积的百分比：超 100% 就照实写，说明这单已经赚出本了
        function pctOfSize(row, field) {
            const size = Number(row.size || 0);
            const v = Number(row[field] || 0);
            if (!size || !v) return '';
            const pct = (v / size) * 100;
            return (pct >= 100 ? Math.round(pct) : pct.toFixed(pct < 10 ? 1 : 0)) + '%';
        }

        // 已下载相对体积：下到九成多就是完整了（协议开销会略微超过 100%），别再写成 102% 让人误会
        function dlNote(row) {
            const pct = pctOfSize(row, 'dl_total');
            if (!pct) return '';
            const size = Number(row.size || 0);
            const p = (Number(row.dl_total || 0) / size) * 100;
            if (p >= 97 && p <= 106) return '已下完整';
            return '占体积 ' + pct;
        }

        // 分享率：刷流看的是这单有没有回本，已下载为 0 时没法算，给「—」
        function shareText(row) {
            const up = Number(row.up_total || 0);
            const dl = Number(row.dl_total || 0);
            if (!dl) return up > 0 ? '∞' : '—';
            return (up / dl).toFixed(2);
        }

        // 低于 1 还没回本（红），1~1.5 刚够（黄），1.5 以上（绿）
        function shareTone(row) {
            const up = Number(row.up_total || 0);
            const dl = Number(row.dl_total || 0);
            if (!dl) return up > 0 ? 'is-good' : 'is-idle';
            const r = up / dl;
            if (r >= 1.5) return 'is-good';
            if (r >= 1) return 'is-mid';
            return 'is-low';
        }

        // 空转种：免费期快结束却零上传，手动清理（先预览再确认）
        const idleLoading = ref(false);
        // 「空转」的免费期窗口（小时）：列表和删除必须用同一个值，
        // 后端删除前会按它重新核一遍「这颗现在还算是空转种吗」
        const IDLE_HOURS = 1;

        async function cleanIdle() {
            idleLoading.value = true;
            try {
                const res = await api.get('/api/brush/idle?hours=' + IDLE_HOURS);
                const items = (res && res.items) || [];
                // 你手动暂停/停止的种一律不进「一键清理」：列表侧已跳过，这里把跳过的颗数说清
                const pausedSkipped = Number((res && res.skipped_paused) || 0);
                const pausedText = pausedSkipped
                    ? '\n\n另有 ' + pausedSkipped + ' 个是你手动暂停/停止的种，按规矩不参与清理，已跳过。'
                    : '';
                // 有下载器连不上时，这次只查了连得上的那几台，不能把 0 个当「全都干净」
                const down = (res && res.unavailable) || [];
                const downText = down.map(function (it) {
                    return (it.alias || '下载器') + '：' + (it.reason || '连不上');
                }).join('；');
                if (!items.length) {
                    if (down.length) {
                        ElMessage.warning('这次没查到空转种，但有 ' + down.length + ' 台下载器连不上，结果不完整：' + downText);
                        return;
                    }
                    if (pausedSkipped) {
                        ElMessage.success('没有需要清理的空转种（另有 ' + pausedSkipped + ' 个你暂停/停止的种已跳过）');
                        return;
                    }
                    ElMessage.success('没有需要清理的空转种（免费期剩余 1 小时内且零上传的种子为 0）');
                    return;
                }
                const lines = items.slice(0, 12).map(function (it) {
                    return it.site + ' ｜ ' + it.name.slice(0, 44) + ' ｜ 免费截止 ' + it.free_end_time;
                });
                const more = items.length > 12 ? '\n…另有 ' + (items.length - 12) + ' 个' : '';
                await ElMessageBox.confirm(
                    '将删除 ' + items.length + ' 个空转种（种子 + 文件一起删）：\n\n' + lines.join('\n') + more
                        + '\n\n这些种子免费期不足 1 小时且一点没上传，留着只会占磁盘和下载位。'
                        + '\n若删除时某颗已经开始上传、或免费期被站点延长，会自动跳过它（不删）。'
                        + pausedText
                        + (down.length ? ('\n\n注意：另有 ' + down.length + ' 台下载器连不上，那些台上的空转种这次没列入：' + downText) : ''),
                    '清理空转种',
                    { type: 'warning', confirmButtonText: '全部删除', cancelButtonText: '取消' },
                );
                const done = await api.post('/api/brush/idle/clean', {
                    hashes: items.map(function (it) { return it.hash; }),
                    // 和上面列表用的窗口一致：后端会按它复核「这些颗现在还算是空转种吗」，
                    // 这段时间里开始上传或免费期被延长的会被跳过（不再是「删了才发现」）
                    hours: IDLE_HOURS,
                });
                // 后端会把「暂停/停止已跳过」「保护名单已跳过」「H&R 已跳过」「没删掉」都写进 message
                ElMessage.success((done && done.message) || ('已删除 ' + (done.deleted || 0) + ' 个空转种'));
                loadStats();
            } catch (e) {
                if (e !== 'cancel') ElMessage.error(e.message || '清理失败');
            } finally {
                idleLoading.value = false;
            }
        }

        // 孤儿数据：qB 里已经没有条目、刷流目录里还留着的文件/目录（先检测再确认删除）
        const orphanLoading = ref(false);
        // 刚落盘 N 秒内的条目一律跳过：加种后 qB 建目录和写条目之间有几秒窗口
        const ORPHAN_MIN_AGE = 600;
        // 扫描进度：后台线程跑，这里轮询快照，进度条 + 正在对比的文件名都取它
        const orphanScan = reactive({
            visible: false,
            phase: '',
            name: '',
            done: 0,
            total: 0,
            percent: 0,
        });
        let orphanScanTimer = 0;

        // 进度里没有具体文件名时不要空着：直接换成人话，不然「正在对比：」后面一片空白
        const orphanName = computed(function () {
            if (orphanScan.name) return orphanScan.name;
            if (orphanScan.percent >= 100) return '对比完成';
            if (orphanScan.done > 0) return '条目已读完，正在汇总';
            return '正在读取下载器条目…';
        });

        function stopOrphanPolling() {
            if (orphanScanTimer) {
                clearInterval(orphanScanTimer);
                orphanScanTimer = 0;
            }
        }

        function orphanSleep(ms) {
            return new Promise(function (resolve) { setTimeout(resolve, ms); });
        }

        // 后台扫描 + 轮询进度，返回最终结果（和 /api/brush/orphans 同一套结构）
        async function runOrphanScan() {
            const start = await api.post('/api/brush/orphans/scan', { min_age: ORPHAN_MIN_AGE });
            const scanId = (start && start.scan_id) || '';
            orphanScan.visible = true;
            orphanScan.phase = '准备中';
            orphanScan.name = '';
            orphanScan.done = 0;
            orphanScan.total = 0;
            orphanScan.percent = 0;
            const t0 = Date.now();
            try {
                for (let i = 0; i < 3000; i++) {
                    const snap = await api.get('/api/brush/orphans/scan/' + encodeURIComponent(scanId));
                    const total = Number(snap.total || 0);
                    const done = Number(snap.done || 0);
                    orphanScan.phase = snap.phase || '对比中';
                    orphanScan.name = snap.name || '';
                    orphanScan.done = done;
                    orphanScan.total = total;
                    orphanScan.percent = total ? Math.min(100, Math.round(done * 100 / total)) : 0;
                    if (snap.state === 'done') {
                        orphanScan.phase = '对比完成';
                        orphanScan.percent = 100;
                        return snap.result || { items: [], unavailable: [] };
                    }
                    if (snap.state === 'error') throw new Error(snap.error || '扫描失败');
                    if (snap.state === 'gone') throw new Error('这轮扫描被新的一轮替换了，请重新开始');
                    await orphanSleep(400);
                }
                throw new Error('扫描超时（进度停了 20 分钟），请重新开始');
            } finally {
                // 一条几百个条目的目录不到半秒就扫完了，对话框一闪而过反而像出了 bug：
                // 进度条至少让人看清楚跑到 100%，再收起来。
                const left = 900 - (Date.now() - t0);
                if (left > 0) await orphanSleep(left);
                orphanScan.visible = false;
                stopOrphanPolling();
            }
        }

        async function checkOrphans() {
            // 先确认保存目录确实挂载进容器：没挂载的话扫描只会显示「目录读不到」，
            // 用户容易以为是软件坏了，所以把这件事在开始前说明白
            try {
                await ElMessageBox.confirm(
                    '孤儿文件检测会直接读取下载器的保存目录（例如 /vol2/1000/刷流），'
                        + '再和下载器里的种子条目逐条对比。\n\n'
                        + '开始前请确认这些目录已经挂载进 PTBrush 容器（Docker 的卷映射里能看到同一路径）。'
                        + '没挂载的话，检测会提示「目录读不到」，扫不到任何文件，也不会删除任何东西。\n\n'
                        + '检测只读不删，扫完会先列出清单，需要你确认才会清理。',
                    '开始孤儿文件检测？',
                    { type: 'info', confirmButtonText: '已挂载，开始检测', cancelButtonText: '取消' },
                );
            } catch (e) {
                return;
            }
            orphanLoading.value = true;
            try {
                const res = await runOrphanScan();
                const items = (res && res.items) || [];
                // 有下载器/目录查不全时，这里的 0 个不等于「全都干净」
                const down = (res && res.unavailable) || [];
                const downText = down.map(function (it) {
                    return (it.alias || '下载器') + '：' + (it.reason || '读不到');
                }).join('；');
                if (!items.length) {
                    if (down.length) {
                        ElMessage.warning('这次没查到孤儿数据，但有 ' + down.length + ' 处查不全，结果不完整：' + downText);
                        return;
                    }
                    ElMessage.success('刷流目录和下载器条目一致，没有孤儿数据（共对比 ' + ((res.roots || []).join('、') || '保存目录') + '）');
                    return;
                }
                const del = items.filter(function (it) { return !it.fresh; });
                const fresh = items.length - del.length;
                if (!del.length) {
                    ElMessage.warning('查到的 ' + items.length + ' 条都是刚落到盘上的（10 分钟内），这次先不删，稍后再查一次');
                    return;
                }
                const lines = del.slice(0, 12).map(function (it) {
                    return (it.is_dir ? '目录' : '文件') + ' ｜ ' + String(it.name).slice(0, 44) + ' ｜ ' + formatBytes(it.size || 0);
                });
                const more = del.length > 12 ? '\n…另有 ' + (del.length - 12) + ' 条' : '';
                await ElMessageBox.confirm(
                    '将删除 ' + del.length + ' 条孤儿数据，共 ' + formatBytes(res.size || 0) + '：\n\n'
                        + lines.join('\n') + more
                        + '\n\n这些数据在下载器里已经没有对应条目了（种子删掉了、文件没删掉，'
                        + '或者是在下载器界面上手删时没勾选「同时删除文件」），留着只会一直占盘。'
                        + '\n删除是直接从磁盘删掉，不可恢复。'
                        + (fresh ? ('\n\n另有 ' + fresh + ' 条是 10 分钟内刚落盘的，按规矩跳过不删。') : '')
                        + (down.length ? ('\n\n注意：还有 ' + down.length + ' 处查不全，那些目录这次没有扫描：' + downText) : ''),
                    '清理孤儿数据',
                    { type: 'warning', confirmButtonText: '全部删除', cancelButtonText: '取消' },
                );
                const done = await api.post('/api/brush/orphans/clean', {
                    paths: del.map(function (it) { return it.path; }),
                    min_age: ORPHAN_MIN_AGE,
                });
                ElMessage.success((done && done.message) || ('已删除 ' + (done.deleted || 0) + ' 条孤儿数据'));
                loadStats();
            } catch (e) {
                if (e !== 'cancel') ElMessage.error(e.message || '检测失败');
            } finally {
                orphanLoading.value = false;
            }
        }

        async function loadHealth() {
            try {
                health.value = await api.get('/api/config/health');
            } catch (e) {
                // 接口缺失或未登录时不阻断 Dashboard
            }
        }

        // 正在执行的刷流站点（账号级数据，5 分钟刷新）
        const brushSites = ref([]);
        const brushSitesUpdated = ref('');

        async function loadBrushSites() {
            try {
                const res = await api.get('/api/brush/sites');
                brushSites.value = (res && res.sites) || [];
                brushSitesUpdated.value = (res && res.updated_at) || '';
            } catch (e) {
                brushSites.value = [];
            }
        }

        function ratioText(row) {
            if (!row || !row.ok || !row.ratio) return '—';
            return Number(row.ratio).toFixed(2);
        }

        function bytesOrDash(row, field) {
            if (!row || !row.ok) return '—';
            return formatBytes(row[field] || 0) || '0 B';
        }

        // 站点还没抓到图标时 /api/sites/icon 会回 404，img 就会露出浏览器的破图标。
        // 抓不到就把这一格换成站点首字（和分享页、站点配置页一个做法），别留碎图。
        function logoText(row) {
            const raw = String((row && (row.name || row.domain)) || '?').trim();
            return raw.slice(0, 1).toUpperCase() || '?';
        }

        function onLogoError(row) {
            if (row) row.logoMiss = true;
        }

        // 今日增量：站点没给账号数据时是 —，给了就是具体数值（0 也写成 0 B，别留空让人以为没数据）
        function todayText(row, field) {
            if (!row || !row.ok) return '—';
            const v = row[field];
            if (v === null || v === undefined) return '—';
            return formatBytes(v) || '0 B';
        }

        // 最近一轮刷流诊断（每轮刷流都写一份，提前退出也会写）
        const report = ref(null);

        // 删种记录：最近删掉了哪些种子、为什么删
        const deletions = ref([]);

        async function loadDeletions() {
            try {
                const res = await api.get('/api/brush/deletions?limit=60');
                deletions.value = (res && res.deletions) || [];
            } catch (e) {
                deletions.value = [];
            }
        }

        // 清空删种记录：只清这张展示表，不动 qB 里的种子和站点统计
        const clearDelLoading = ref(false);

        async function clearDeletions() {
            if (!deletions.value.length) {
                ElMessage.success('删种记录已经是空的');
                return;
            }
            try {
                await ElMessageBox.confirm(
                    '将清空仪表盘里的全部删种记录（当前 ' + deletions.value.length + ' 条）。\n\n'
                        + '只清这份记录，qB 里的种子、已删的种子、站点统计和每日加种计数都不受影响；'
                        + '记录清掉后无法恢复。',
                    '清空删种记录',
                    { type: 'warning', confirmButtonText: '清空', cancelButtonText: '取消' },
                );
            } catch (e) {
                return;
            }
            clearDelLoading.value = true;
            try {
                const done = await api.post('/api/brush/deletions/clear', {});
                ElMessage.success('已清空 ' + (done.deleted || 0) + ' 条删种记录');
                await loadDeletions();
            } catch (e) {
                ElMessage.error(e.message || '清空失败');
            } finally {
                clearDelLoading.value = false;
            }
        }

        async function loadReport() {
            try {
                const res = await api.get('/api/brush/report');
                report.value = (res && res.available) ? res.report : null;
            } catch (e) {
                report.value = null;
            }
        }

        // 筛种原因归类：同一条件因为具体数值不同会生成很多条，
        // 界面上按类别合并（体积超限、免费时间不足各自一条），不再逐条铺细节。
        const REASON_RULES = [
            [/促销\s*\/\s*H&R/, '促销 / H&R 不符'],
            [/^促销/, '促销不符'],
            [/H&R/, 'H&R 排除'],
            [/^体积/, '体积超限'],
            [/^免费/, '免费时间不足'],
            [/^做种人数/, '做种人数不符'],
            [/^发布已|^发布时间超限/, '发布时间超限'],
            [/^发布时间不符/, '发布时间不在范围'],
            [/^缺少发布时间/, '缺少发布时间'],
            [/包含规则/, '不符合包含规则'],
            [/排除规则/, '命中排除规则'],
            [/退避/, '失败退避中'],
            [/同名/, '同名未下完'],
        ];

        function reasonLabel(raw) {
            const text = String(raw || '').trim();
            for (const [re, label] of REASON_RULES) {
                if (re.test(text)) return label;
            }
            return text.length > 12 ? text.slice(0, 12) : (text || '其他');
        }

        // 一轮刷流诊断：结论一句话，数字用小标签，筛种原因按类别汇总成表格
        const reportView = computed(() => {
            const r = report.value;
            if (!r || !r.time) return null;
            const num = (v) => Number(v || 0);
            const added = num(r.added);
            const cand = num(r.candidates);
            const checked = num(r.checked);
            const filtered = num(r.filtered);
            const result = r.result || 'completed';

            let tone = 'ok';
            let head = '';
            let tail = '';
            if (result === 'full') {
                tone = 'warn';
                head = r.message || '下载位已占满';
                tail = '等有种子下完腾出位置后自动恢复';
            } else if (result === 'low_disk') {
                tone = 'bad';
                head = r.message || '下载盘空间不足';
                tail = '清理磁盘或调低空间下限后自动恢复';
            } else if (result === 'disk_unknown') {
                // 读不到下载器剩余空间（qB 掉线/认证失败），不是磁盘问题，别提示用户去清盘
                tone = 'bad';
                head = r.message || '读不到下载器剩余空间';
                tail = '检查下载器地址、账号与网络，恢复后自动继续';
            } else if (result === 'speed_gate' || result === 'hourly_cap') {
                // 1.3.6 的两道闸：不是出错，是主动不加种，别让用户以为程序坏了
                tone = 'warn';
                head = r.message || (result === 'speed_gate' ? '下载器速度已达闸门' : '已达每小时加种上限');
                tail = result === 'speed_gate' ? '速度降下来后自动恢复' : '下一个小时有额度后自动恢复';
            } else if (result === 'seed_pool_unknown') {
                // 有下载器掉线，保种总量算不全：主动不加种，不是超限，也不是出错
                tone = 'warn';
                head = r.message || '保种总量统计不完整，本轮没有加种';
                tail = '等下载器恢复后自动继续';
            } else if (result === 'seed_volume_full') {
                // 保种总量已达上限：不是出错，是主动不加种，等删种把存量降下来
                tone = 'warn';
                head = r.message || '保种总量已达上限，本轮没有加种';
                tail = '等这些种子做满保种时长、删种把总量降回上限以下后自动恢复';
            } else if (result === 'quota_full' || result === 'daily_cap') {
                // 站点配额拦住的：报告里已经写清是哪几个站、用了多少，直接用，
                // 别再退回「本轮没有加到种子」这种要用户自己翻日志的说法
                tone = 'warn';
                head = r.message
                    || (result === 'quota_full' ? '站点体积配额已满' : '站点每日加种配额已满');
                tail = result === 'quota_full'
                    ? '调高站点体积配额、或等下载器里的种子被删种回收后自动恢复'
                    : '等最近 24 小时的加种数滑出窗口后自动恢复';
            } else if (added > 0) {
                head = '本轮新增 ' + added + ' 个种子';
            } else if (r.all_filtered) {
                // 候选池非空、筛完一颗不剩：这是刷流最典型的「静默空转」，
                // 必须把主要原因写在结论里，否则用户只会看到「本轮没有加到种子」去翻日志
                tone = 'warn';
                const top = r.top_reason ? reasonLabel(r.top_reason) : '';
                head = '本轮候选全部被选种条件筛掉' + (top ? '（主要原因：' + top + '）' : '');
                tail = '按上面的主要原因放宽对应的选种条件（做种人数 / 体积 / 发布时间 / 免费剩余）后自动恢复';
            } else {
                tone = 'warn';
                head = '本轮没有加到种子';
            }

            // 概览数字：一行小标签，空值不占位
            const stats = [];
            const put = (k, v) => {
                if (v === undefined || v === null || v === '' || v === '—') return;
                stats.push({ k, v: String(v) });
            };
            // 只有真正跑到选种那一步，候选/筛种统计才有意义
            if (result === 'completed') {
                put('候选池', cand);
                put('实际检查', checked);
                put('已筛掉', filtered);
            }
            if (r.uncompleted !== undefined && r.limit !== undefined) {
                put('下载位', r.uncompleted + ' / ' + r.limit);
            }
            if (r.disk_free_gb !== undefined) {
                put('盘剩余', r.disk_free_gb + ' GiB');
            }
            if (r.seed_volume_gb !== undefined) {
                // 保种总量：有上限时显示「已用 / 上限」，没有上限时只显示已用
                put('保种总量', r.seed_volume_limit_gb
                    ? r.seed_volume_gb + ' / ' + r.seed_volume_limit_gb + ' GiB'
                    : r.seed_volume_gb + ' GiB');
            }
            if (r.seed_volume_excluded_gb) {
                // 上面这个「已用」只算能删的种子（暂停/停止、H&R、保护名单不参与删种），
                // 单独报一行差额，免得用户拿仪表盘「做种体积」和这里对不上、以为规则没生效
                const parts = Object.values(r.seed_volume_excluded || {})
                    .map(x => x.label + ' ' + x.count + ' 颗 ' + x.gb + ' GiB');
                put('不计入总量', r.seed_volume_excluded_gb + ' GiB（' + parts.join('、') + '）');
            }
            if (Array.isArray(r.seed_pool_ignored) && r.seed_pool_ignored.length) {
                // 这些下载器掉线够久、按「掉线下载器忽略时长」被排除：上面的保种总量不含它们
                const detail = r.seed_pool_ignored
                    .map(x => (x.hours ? x.hours + ' 小时' : '掉线'))
                    .join('、');
                put('掉线忽略', r.seed_pool_ignored.length + ' 台（' + detail + '）');
            }
            if (r.size_range) {
                // 单值是上限，区间是两端都卡：直接标出来，避免把「100」读成下限
                const raw = String(r.size_range).trim();
                const text = raw.includes('-') ? raw + ' GiB' : '≤' + raw + ' GiB';
                put('体积门槛', text);
            }
            if (r.min_free_hours !== undefined) {
                put('免费门槛', r.min_free_hours + ' 小时');
            }
            // 站点体积配额：配了就显示上限，被挡掉时补一句「挡掉几颗」
            if (r.site_quota_gb) {
                let quotaText = r.site_quota_gb + ' GiB';
                if (r.quota_skipped) quotaText += '（挡掉 ' + r.quota_skipped + ' 个）';
                put('站点配额', quotaText);
            }
            // 1.3.6 每小时加种上限：被拦下时把「已用 / 上限」显示出来，方便判断是不是该调大
            if (r.hourly_limit) {
                put('每小时加种', num(r.hourly_used) + ' / ' + r.hourly_limit);
            }

            // 筛种原因：按类别合并后排序，带数量与占比
            const reasons = [];
            if (result === 'completed') {
                const merged = new Map();
                Object.entries(r.reasons || {}).forEach(([k, v]) => {
                    const n = num(v);
                    if (n <= 0) return;
                    const label = reasonLabel(k);
                    merged.set(label, (merged.get(label) || 0) + n);
                });
                const rows = [...merged.entries()]
                    .map(([label, count]) => ({ label, count }))
                    .sort((a, b) => b.count - a.count);
                const total = rows.reduce((s, x) => s + x.count, 0);
                rows.forEach((x) => reasons.push({ label: x.label, count: x.count, pct: total ? Math.round((x.count * 100) / total) : 0 }));
            }

            // 选中 / 加种只报个数，具体名单放进悬停提示
            const picked = Array.isArray(r.selected) ? r.selected : [];
            const addedItems = Array.isArray(r.added_items) ? r.added_items : [];
            const picks = [];
            const nameList = (items) => items.map((i) => i.name + '（' + i.site + '，' + i.size_gb + ' GiB）').join('\n');
            if (picked.length) picks.push({ k: '本轮选中', n: picked.length, names: nameList(picked) });
            if (addedItems.length) picks.push({ k: '成功加种', n: addedItems.length, names: nameList(addedItems) });

            const reasonTotal = reasons.reduce((s, x) => s + x.count, 0);

            // 本轮抓种：抓了哪几个站、每站抓到几个。抓种和挑种是两条独立周期，
            // 所以单独带抓种时间，避免把上一轮抓种结果误当成本轮。
            const fetchInfo = r.fetch && Array.isArray(r.fetch.sites) ? r.fetch : null;
            const fetchSites = fetchInfo
                ? fetchInfo.sites.map((s) => ({
                    name: s.name || '未知',
                    count: num(s.count),
                    ok: s.ok !== false,
                    // 配额已满没去抓的站：标出来，否则看着像抓种坏了
                    skipped: s.skipped ? String(s.skipped) : '',
                    // 抓取失败的具体原因（Cookie 失效/页面结构变了/被限流…），悬停时给出
                    error: s.error ? String(s.error) : '',
                }))
                : [];
            const fetchTime = fetchInfo && fetchInfo.time ? String(fetchInfo.time).slice(11, 16) : '';
            const fetchTotal = fetchInfo ? num(fetchInfo.total) : 0;
            // 轮值抓取：一轮只抓一个站，标出来免得以为别的站挂了
            const fetchRotated = !!(fetchInfo && fetchInfo.rotated);
            // 1.3.6 最长休眠：整轮被丢弃时把原因带出来，否则「本轮 0 个」看着像抓种坏了
            const fetchSkipped = fetchInfo && fetchInfo.skipped ? String(fetchInfo.skipped) : '';

            // 站点配额：体积（已占 / 上限）和每日加种（近 24h 已加 / 上限）放在同一行，
            // 哪一套没设就显示「未设上限」，满了标红，方便一眼看出是哪道闸在挡。
            const quota = Array.isArray(r.site_usage)
                ? r.site_usage.map((q) => {
                    const used = Number(q.used_gb || 0);
                    const cap = Number(q.quota_gb || 0);
                    const pct = Number(q.pct || 0);
                    const dLimit = Number(q.daily_limit || 0);
                    const dUsed = Number(q.daily_used || 0);
                    // 三态：default 跟随默认 / custom 本站单设 / unlimited 本站不限
                    const own = q.quota_mode === 'custom' || (q.quota_mode === undefined && !!q.quota_own);
                    const unlimited = q.quota_mode === 'unlimited';
                    const volText = cap ? used + ' / ' + cap + ' GiB' : (unlimited ? used + ' GiB（不限）' : used + ' GiB');
                    // 每日加种：没设上限也把「近 24h 已加几个」报出来，本身就是有用的信息
                    const dayText = '近24h ' + dUsed + (dLimit ? '/' + dLimit : '') + ' 个';
                    return {
                        site: q.site || '未知',
                        used, cap, pct,
                        full: !!q.full,
                        dailyFull: !!q.daily_full,
                        label: volText + ' · ' + dayText,
                        tip: (q.site || '未知')
                            + ' 已占 ' + used + ' GiB'
                            + (cap ? ' / 上限 ' + cap + ' GiB（' + pct + '%' + (own ? '，本站单独设置' : '，跟随默认') + '）'
                                : (unlimited ? '（本站不限，默认上限对这一站不生效）' : '（未设体积上限）'))
                            + '；近 24 小时已加 ' + dUsed + ' 个'
                            + (dLimit ? ' / 上限 ' + dLimit + ' 个' : '（未设每日加种上限）'),
                    };
                })
                : [];

            return { tone, head, tail, time: r.time, stats, reasons, reasonTotal, picks,
                     fetchSites, fetchTime, fetchTotal, fetchRotated, fetchSkipped, quota };
        });

        let statsTimer = null;
        let reportTimer = null;
        let sitesTimer = null;
        let delTimer = null;

        onMounted(() => {
            loadStats();
            loadHealth();
            loadReport();
            loadBrushSites();
            loadDeletions();
            statsTimer = setInterval(loadStats, 10000);
            reportTimer = setInterval(loadReport, 60000);
            sitesTimer = setInterval(loadBrushSites, 300000); // 5 分钟
            delTimer = setInterval(loadDeletions, 60000); // 1 分钟
        });

        onUnmounted(() => {
            if (statsTimer) clearInterval(statsTimer);
            if (reportTimer) clearInterval(reportTimer);
            if (sitesTimer) clearInterval(sitesTimer);
            if (delTimer) clearInterval(delTimer);
            stopOrphanPolling();
        });

        return {
            stats,
            statsConfigured,
            statsStale,
            torrents,
            totalActive,
            managedCount,
            statCards,
            health,
            festive,
            closeFestive,
            reportView,
            formatBytes,
            formatSpeed,
            formatGiB,
            truncate,
            sortedTorrents,
            shareText,
            shareTone,
            pctOfSize,
            dlNote,
            freeLeftOf,
            freeEndShort,
            cleanIdle,
            idleLoading,
            checkOrphans,
            orphanLoading,
            orphanScan,
            orphanName,
            brushSites,
            brushSitesUpdated,
            deletions,
            clearDeletions,
            clearDelLoading,
            ratioText,
            bytesOrDash,
            todayText,
            logoText,
            onLogoError,
            unrecognized,
            unrecognizedView,
        };
    },
    template: `
        <div class="sites-page">
            <div class="sites-header">
                <div>
                    <div class="sites-title">仪表盘</div>
                    <div class="sites-sub">
                        <template v-if="!statsConfigured">还没有配置下载器，仪表盘不显示运行状态。</template>
                        <template v-else>
                            默认下载器的实时状态（每 10 秒刷新）<template v-if="statsStale"> · 最新采样 {{ stats.timestamp || '未知' }}</template>
                        </template>
                    </div>
                </div>
            </div>
            <div v-if="festive" class="festive-hero">
                <div class="festive-hero-band" aria-hidden="true"></div>
                <div class="festive-hero-body">
                    <div class="festive-kicker">
                        <span class="festive-spark" aria-hidden="true"></span>
                        2027 新年季
                        <span class="festive-rest">{{ festive.rest }}</span>
                    </div>
                    <div class="festive-title">{{ festive.title }}</div>
                    <div class="festive-lead">{{ festive.lead }}</div>
                </div>
                <div class="festive-side">
                    <div class="festive-seal" aria-hidden="true"><span>新</span><span>年</span></div>
                    <button type="button" class="festive-close" @click="closeFestive">收起</button>
                </div>
            </div>

            <el-alert
                v-if="!health.ok && health.missing?.length"
                type="warning"
                show-icon
                :closable="false"
                style="margin-bottom:16px;"
                title="配置不完整，刷流功能可能无法工作">
                <template #default>
                    <div>缺失字段：<el-tag v-for="m in health.missing" :key="m" type="warning" size="small" style="margin-right:4px;">{{ m }}</el-tag></div>
                    <router-link to="/start" style="color:#e6a23c;text-decoration:underline;">前往快速开始 →</router-link>
                </template>
            </el-alert>

            <el-alert
                v-if="statsConfigured && statsStale"
                type="warning"
                show-icon
                :closable="false"
                style="margin-bottom:16px;"
                title="下载器状态已过期"
                :description="'最近一次采样是 ' + (stats.timestamp || '未知时间') + '，已超过 15 分钟没有更新。连接恢复后会自动刷新。'" />

            <div v-if="statsConfigured" class="stat-grid">
                <el-card v-for="card in statCards" :key="card.label" class="stat-card" shadow="hover">
                    <div class="stat-value stat-led">{{ card.val }}</div>
                    <div class="stat-label">
                        {{ card.label }}
                        <span class="speed-unit" v-if="card.unit">({{ card.unit }})</span>
                        <el-tooltip v-if="card.tip" :content="card.tip" placement="top">
                            <span class="stat-tip">?</span>
                        </el-tooltip>
                    </div>
                </el-card>
            </div>

            <el-card v-if="!statsConfigured" class="stat-card" shadow="hover" style="margin-bottom:16px;">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;">
                    <div>
                        <div class="stat-value" style="font-size:18px;">未配置下载器</div>
                        <div class="stat-label" style="margin-top:4px;">添加一个 qBittorrent 下载器后，这里会显示实时上传、下载、活跃种子、做种体积和剩余空间。</div>
                    </div>
                    <router-link to="/downloader">
                        <el-button type="primary" plain>去下载器配置</el-button>
                    </router-link>
                </div>
            </el-card>

            <el-card class="mt-4 brush-sites" shadow="hover" style="margin-top:16px;">
                <template #header>
                    <div class="brush-sites-head">
                        <span>正在执行的刷流站点</span>
                        <span class="brush-sites-meta">
                            每 5 分钟更新 ｜ 账号数据: {{ brushSitesUpdated || '-' }}
                        </span>
                    </div>
                </template>
                <el-table :data="brushSites" stripe size="small" class="brush-sites-table">
                    <el-table-column label="Logo" width="54" align="center">
                        <template #default="{ row }">
                            <span class="site-logo">
                                <img v-if="!row.logoMiss" :src="row.icon" :alt="row.name" loading="lazy"
                                     @error="onLogoError(row)" />
                                <span v-else class="site-logo-fallback">{{ logoText(row) }}</span>
                            </span>
                        </template>
                    </el-table-column>
                    <el-table-column label="站名" width="210">
                        <template #default="{ row }">
                            <div class="site-name">{{ row.name }}</div>
                            <div v-if="row.note" class="site-note">{{ row.note }}</div>
                        </template>
                    </el-table-column>
                    <el-table-column label="分享率" width="92" align="right">
                        <template #default="{ row }"><span class="num">{{ ratioText(row) }}</span></template>
                    </el-table-column>
                    <el-table-column label="上传" width="116" align="right">
                        <template #default="{ row }"><span class="num">{{ bytesOrDash(row, 'upload') }}</span></template>
                    </el-table-column>
                    <el-table-column label="下载" width="116" align="right">
                        <template #default="{ row }"><span class="num">{{ bytesOrDash(row, 'download') }}</span></template>
                    </el-table-column>
                    <el-table-column label="做种数" width="80" align="right">
                        <template #default="{ row }"><span class="num">{{ row.ok ? row.seeding : '—' }}</span></template>
                    </el-table-column>
                    <el-table-column label="做种量" width="116" align="right">
                        <template #default="{ row }"><span class="num">{{ bytesOrDash(row, 'seeding_size') }}</span></template>
                    </el-table-column>
                    <el-table-column label="今日上传" width="126" align="right">
                        <template #default="{ row }">
                            <span class="today-up num">{{ todayText(row, 'today_up') }}</span>
                        </template>
                    </el-table-column>
                    <el-table-column width="140" align="right">
                        <template #header>
                            <el-tooltip content="站点账号页的下载量只累计计费流量，免费种子下多少都不计入；这里显示的就是站点今天新增的计费下载量。" placement="top">
                                <span style="border-bottom:1px dashed #c0c4cc;cursor:help;">今日下载（计费）</span>
                            </el-tooltip>
                        </template>
                        <template #default="{ row }">
                            <el-tooltip :disabled="!(row.today_dl_free > 0)" :content="'本机记录的免费流量 ' + todayText(row, 'today_dl_free') + '（不计费，仅作参考）'" placement="top">
                                <span class="today-dl num">{{ todayText(row, 'today_dl') }}</span>
                            </el-tooltip>
                        </template>
                    </el-table-column>
                    <template #empty>
                        <span style="color:#909399;">没有参与刷流的站点（全部站点参与时这里会列出所有启用的站点）</span>
                    </template>
                </el-table>
                <div class="brush-mobile-list">
                    <div class="brush-mobile-item" v-for="row in brushSites" :key="'m-' + row.domain">
                        <div class="brush-mobile-head">
                            <img v-if="!row.logoMiss" :src="row.icon" :alt="row.name" loading="lazy"
                                 @error="onLogoError(row)" />
                            <span v-else class="brush-mobile-logo-text">{{ logoText(row) }}</span>
                            <span class="brush-mobile-name">{{ row.name }}</span>
                        </div>
                        <div class="brush-mobile-grid">
                            <div class="brush-mobile-kv"><span>分享率</span><span>{{ ratioText(row) }}</span></div>
                            <div class="brush-mobile-kv"><span>上传</span><span>{{ bytesOrDash(row, 'upload') }}</span></div>
                            <div class="brush-mobile-kv"><span>下载</span><span>{{ bytesOrDash(row, 'download') }}</span></div>
                            <div class="brush-mobile-kv"><span>做种数</span><span>{{ row.ok ? row.seeding : '—' }}</span></div>
                            <div class="brush-mobile-kv"><span>做种量</span><span>{{ bytesOrDash(row, 'seeding_size') }}</span></div>
                            <div class="brush-mobile-kv"><span>今日上传</span><span>{{ todayText(row, 'today_up') }}</span></div>
                            <div class="brush-mobile-kv"><span>今日下载（计费）</span><span class="today-dl">{{ todayText(row, 'today_dl') }}</span></div>
                        </div>
                    </div>
                    <div v-if="!brushSites.length" style="color:#909399;font-size:12px;">
                        没有参与刷流的站点（全部站点参与时这里会列出所有启用的站点）
                    </div>
                </div>
            </el-card>

            <div v-if="reportView" class="brush-report" :class="'tone-' + reportView.tone">
                <div class="brush-report-main">
                    <div class="brush-report-head">
                        刷流诊断 · 上一轮 <span class="brush-report-time">{{ reportView.time }}</span>
                    </div>
                    <div class="brush-report-line">
                        <strong>{{ reportView.head }}</strong>
                        <span v-if="reportView.tail"> ｜ {{ reportView.tail }}</span>
                    </div>
                    <div v-if="reportView.stats.length" class="brush-report-stats">
                        <span class="brush-stat" v-for="s in reportView.stats" :key="s.k">
                            <em>{{ s.k }}</em>{{ s.v }}
                        </span>
                    </div>
                    <div v-if="reportView.fetchSites.length" class="brush-report-fetch">
                        <span class="brush-fetch-label">本轮抓取站点<em v-if="reportView.fetchRotated">轮值</em></span>
                        <span
                            v-for="s in reportView.fetchSites"
                            :key="s.name"
                            class="brush-fetch-site"
                            :class="{ 'is-empty': s.ok && !s.count && !s.skipped, 'is-fail': !s.ok }"
                            :title="s.ok ? s.skipped : (s.error || '抓取失败，详情见日志')">
                            {{ s.name }}<em>{{ !s.ok ? '抓取失败' : (s.skipped || s.count + ' 个') }}</em>
                        </span>
                        <span v-if="reportView.fetchTime" class="brush-fetch-time">
                            {{ reportView.fetchTime }} 抓种 · 共 {{ reportView.fetchTotal }} 个
                        </span>
                    </div>
                    <div v-if="reportView.quota.length" class="brush-report-fetch">
                        <span class="brush-fetch-label">站点配额<em>体积 · 每日加种</em></span>
                        <span
                            v-for="q in reportView.quota"
                            :key="q.site"
                            class="brush-fetch-site"
                            :class="{ 'is-fail': q.full || q.dailyFull }"
                            :title="q.tip">
                            {{ q.site }}<em>{{ q.label }}</em>
                        </span>
                    </div>
                    <div v-if="reportView.fetchSkipped" class="brush-report-line" style="color:#e6a23c;">
                        {{ reportView.fetchSkipped }}
                    </div>
                    <div v-if="reportView.reasons.length" class="brush-reason">
                        <div class="brush-reason-head">
                            筛种原因
                            <span class="brush-reason-total">共 {{ reportView.reasonTotal }} 个</span>
                        </div>
                        <table class="brush-reason-table">
                            <thead>
                                <tr>
                                    <th>原因</th>
                                    <th class="r-num">数量</th>
                                    <th class="r-pct">占比</th>
                                </tr>
                            </thead>
                            <tbody>
                                <tr v-for="x in reportView.reasons" :key="x.label">
                                    <td class="r-label">{{ x.label }}</td>
                                    <td class="r-num">{{ x.count }}</td>
                                    <td class="r-pct">
                                        <span class="r-pctwrap">
                                            <span class="r-bar"><i :style="{ width: x.pct + '%' }"></i></span>
                                            <span class="r-val">{{ x.pct }}%</span>
                                        </span>
                                    </td>
                                </tr>
                            </tbody>
                        </table>
                    </div>
                    <div v-if="reportView.picks.length" class="brush-picks">
                        <el-tooltip v-for="p in reportView.picks" :key="p.k" placement="top" effect="dark">
                            <template #content>
                                <div class="brush-pick-tip">{{ p.names }}</div>
                            </template>
                            <span class="brush-pick">{{ p.k }} {{ p.n }} 个</span>
                        </el-tooltip>
                    </div>
                </div>
            </div>

            <el-card v-if="unrecognizedView" class="mt-4 unrecognized-card" shadow="hover" style="margin-top:16px;">
                <template #header>
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
                        <span>未识别</span>
                        <span style="color:#909399;font-size:12px;">
                            {{ unrecognizedView.count }} 颗 · {{ unrecognizedView.sizeText }} GiB ｜ 暂不计入做种体积与自动删种，软件会自动识别纳管
                        </span>
                    </div>
                </template>
                <div class="unrecognized-hint">
                    这些种子在下载器的刷流分类里，但软件还没认出它们的站点归属（例如手工拖进来的，或加种成功后正好重启）。
                    软件每 5 分钟自动导入一次：能认出站点的会补齐促销、免费截止、H&amp;R 与体积，之后与软件自己抓种下载的完全一样——
                    进种子列表、算做种体积与今日下载计费，并受免费到期、条件删种、保种总量等全部规则管理。
                    持续认不出来的（站点没配置、站内已下架）会留在这里，可以到站点页用「同步 qB 种子」手动再试一次。
                </div>
                <el-table :data="unrecognizedView.items" size="small" stripe max-height="320" class="unrecognized-table">
                    <el-table-column label="种子名" min-width="300" show-overflow-tooltip>
                        <template #default="{ row }"><span class="unrecognized-name">{{ row.name }}</span></template>
                    </el-table-column>
                    <el-table-column label="标签" width="110" prop="siteHint" />
                    <el-table-column label="体积" width="110" align="right">
                        <template #default="{ row }"><span class="num">{{ row.sizeText }}</span></template>
                    </el-table-column>
                    <el-table-column label="状态" width="96">
                        <template #default="{ row }">{{ row.stateText }}</template>
                    </el-table-column>
                    <el-table-column label="加种时间" width="124">
                        <template #default="{ row }"><span class="num">{{ row.addedText }}</span></template>
                    </el-table-column>
                    <el-table-column label="分享率" width="88" align="right">
                        <template #default="{ row }"><span class="num">{{ Number(row.ratio || 0).toFixed(2) }}</span></template>
                    </el-table-column>
                </el-table>
                <div class="brush-mobile-list">
                    <div class="brush-mobile-item" v-for="row in unrecognizedView.items" :key="'u-' + row.hash">
                        <div class="brush-mobile-head">
                            <span class="brush-mobile-name">{{ row.name }}</span>
                        </div>
                        <div class="brush-mobile-grid">
                            <div class="brush-mobile-kv"><span>标签</span><span>{{ row.siteHint }}</span></div>
                            <div class="brush-mobile-kv"><span>体积</span><span>{{ row.sizeText }}</span></div>
                            <div class="brush-mobile-kv"><span>状态</span><span>{{ row.stateText }}</span></div>
                            <div class="brush-mobile-kv"><span>加种时间</span><span>{{ row.addedText }}</span></div>
                            <div class="brush-mobile-kv"><span>分享率</span><span>{{ Number(row.ratio || 0).toFixed(2) }}</span></div>
                        </div>
                    </div>
                </div>
            </el-card>

            <el-card class="mt-4 brush-deletions" shadow="hover" style="margin-top:16px;">
                <template #header>
                    <div class="brush-deletions-head">
                        <span>删种记录 · 最近 {{ deletions.length }} 条</span>
                        <div style="display:flex;align-items:center;gap:12px;">
                            <span class="brush-deletions-tip">删除时种子和已下载的文件一起清掉；记录保留 30 天，每天 03:19 / 15:19 自动清理</span>
                            <el-button size="small" plain :loading="clearDelLoading" @click="clearDeletions">清空记录</el-button>
                        </div>
                    </div>
                </template>
                <el-table
                    :data="deletions"
                    stripe
                    size="small"
                    max-height="300"
                    empty-text="最近没有删过种子"
                    class="brush-deletions-table">
                    <el-table-column label="时间" width="128">
                        <template #default="{ row }">{{ row.time }}</template>
                    </el-table-column>
                    <el-table-column label="站点" width="96">
                        <template #default="{ row }">{{ row.site || '—' }}</template>
                    </el-table-column>
                    <el-table-column label="种子" min-width="300">
                        <template #default="{ row }">
                            <div class="brush-del-name" :title="row.name">{{ row.name }}</div>
                            <div class="brush-del-sub">
                                体积 {{ formatGiB(row.size) }} GiB
                                <span v-if="row.ratio">　分享率 {{ Number(row.ratio).toFixed(2) }}</span>
                                <span v-if="row.seeding_hours">　已做种 {{ row.seeding_hours }} 小时</span>
                            </div>
                        </template>
                    </el-table-column>
                    <el-table-column label="删种原因" min-width="320">
                        <template #default="{ row }">
                            <div class="brush-del-reason">
                                <el-tag size="small" :type="row.rule === '促销失效' ? 'warning' : 'info'" effect="plain">
                                    {{ row.rule || '自动' }}
                                </el-tag>
                                <span class="brush-del-reason-text">{{ row.reason }}</span>
                            </div>
                            <div v-if="row.detail" class="brush-del-sub">{{ row.detail }}</div>
                        </template>
                    </el-table-column>
                </el-table>
            </el-card>

            <el-card class="mt-4" shadow="hover" style="margin-top:16px;">
                <template #header>
                    <div style="display:flex;justify-content:space-between;align-items:center;">
                        <span>刷流种子 · 按免费到期排序</span>
                        <div style="display:flex;align-items:center;gap:12px;">
                            <el-button size="small" plain :loading="orphanLoading" @click="checkOrphans">孤儿文件检测</el-button>
                            <el-button size="small" plain :loading="idleLoading" @click="cleanIdle">清理空转种</el-button>
                            <span style="color:#909399;font-size:12px;">
                                最后更新: {{ stats.timestamp || '-' }}
                            </span>
                        </div>
                    </div>
                </template>
                <el-table :data="sortedTorrents" stripe size="small">
                    <el-table-column label="名称" min-width="272">
                        <template #default="{ row }">
                            <el-tooltip :content="row.name" placement="top" :show-after="200">
                                <div class="torrent-name">{{ row.name }}</div>
                            </el-tooltip>
                        </template>
                    </el-table-column>
                    <el-table-column prop="site" label="站点" width="88" />
                    <el-table-column label="体积" width="100" align="right">
                        <template #default="{ row }">{{ formatBytes(row.size) || '—' }}</template>
                    </el-table-column>
                    <el-table-column label="已上传" width="106" align="right">
                        <template #default="{ row }">
                            <div>{{ formatBytes(row.up_total) }}</div>
                            <div v-if="pctOfSize(row, 'up_total')" class="bytes-pct">
                                占体积 {{ pctOfSize(row, 'up_total') }}
                            </div>
                        </template>
                    </el-table-column>
                    <el-table-column label="已下载" width="106" align="right">
                        <template #default="{ row }">
                            <div>{{ formatBytes(row.dl_total) }}</div>
                            <div v-if="pctOfSize(row, 'dl_total')" class="bytes-pct">
                                {{ dlNote(row) }}
                            </div>
                        </template>
                    </el-table-column>
                    <el-table-column label="分享率" width="88" align="right">
                        <template #default="{ row }">
                            <span :class="['share-ratio', shareTone(row)]">{{ shareText(row) }}</span>
                        </template>
                    </el-table-column>
                    <el-table-column label="剩余免费" width="98" align="center">
                        <template #default="{ row }">
                            <span :class="['free-left', freeLeftOf(row).cls]">{{ freeLeftOf(row).text }}</span>
                        </template>
                    </el-table-column>
                    <el-table-column label="免费截止" width="140" align="center">
                        <template #default="{ row }">{{ freeEndShort(row.free_end_time) }}</template>
                    </el-table-column>
                    <el-table-column prop="score" label="分数" width="82" align="right" class-name="col-score" label-class-name="col-score" />
                    <template #empty>
                        <span style="color:#909399;">暂无刷流种子</span>
                    </template>
                </el-table>
            </el-card>

            <el-dialog
                v-model="orphanScan.visible"
                title="孤儿文件检测 · 正在对比"
                width="520px"
                :close-on-click-modal="false"
                :close-on-press-escape="false"
                :show-close="false"
            >
                <el-progress
                    :percentage="orphanScan.percent"
                    :stroke-width="18"
                    text-inside
                    color="#409eff"
                />
                <div style="margin-top:10px;font-size:13px;color:#606266;">
                    {{ orphanScan.phase || '对比中' }}
                </div>
                <div
                    v-if="orphanScan.percent < 100"
                    style="margin-top:6px;font-size:12px;color:#909399;word-break:break-all;min-height:18px;"
                >
                    正在对比：{{ orphanName }}
                </div>
                <div v-else style="margin-top:6px;font-size:12px;color:#909399;min-height:18px;">
                    已对比完全部条目，正在汇总
                </div>
                <div style="margin-top:12px;font-size:12px;color:#909399;">
                    检测只读不删，扫完会先列出清单，需要你确认才会清理。
                </div>
            </el-dialog>
        </div>
    `,
});
