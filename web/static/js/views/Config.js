import { defineComponent, reactive, ref, computed, onMounted, onBeforeUnmount, watch } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../api.js';
import SizeInput from '../components/SizeInput.js';
import WorkTimePicker from '../components/WorkTimePicker.js';

function emptyForm() {
    return {
        brush: {
            // 表单初始值；真正生效的值以 /api/config 返回为准
            min_disk_space: { value: 100, unit: 'GiB' },
            // 站点体积配额（GiB）：0 表示不限制
            site_quota: 0,
            max_downloading_torrents: 5,
            download_speed_min: 2,
            slow_delete_minutes: 15,
            slow_delete_speed: 1,
            // 低速上传持续就删（盒子专用）：独立开关，默认关闭；阈值 0.1 MiB/s
            slow_up_delete_enabled: false,
            slow_up_delete_minutes: 0,
            slow_up_delete_speed: 0.1,
            max_no_activate_time: 0,
            free_end_delete_minutes: 20,
            work_time: '',
            work_time_hours: [],
            download_cycle: 1200,
            promotions: ['free', 'free_2x'],
            exclude_hr: true,
            min_free_hours: 5,
            brush_interval: 10,
            target_sites: [],
            // 名单留空时是否表示「一个都不参与」：只在关掉最后一个站点时才置 true，
            // 否则留空在旧语义里等于「全部参与」，唯一的开关会关掉又弹回来
            target_none: false,
            // 多站点轮值：默认关闭，保持老配置「全部站点一起抓、按全局评分挑种」的行为
            site_rotate_fetch: false,
            site_rotate_download: false,
            // 刷流参数：删种条件、选种增强、检查周期
            seed_time: 12,
            hr_seed_time: 72,
            seed_ratio: 1,
            // 保种总量上限（GiB）：正在做种的种子合计体积达到它就按做种最早删，0 = 关闭
            seed_volume_gb: 0,
            // 掉线下载器忽略时长（小时）：0 = 不算全就不加种
            seed_pool_offline_ignore_hours: 0,
            // 条件删种每轮上限：改小保种时间时把整批删除摊成多轮，0 = 不限制
            condition_delete_max_per_round: 20,
            include: '',
            exclude: '',
            size: '1-100',
            seeder: '20',
            pubtime: '60',
            fail_backoff_minutes: 1440,
            qb_category: 'ptbrush',
            check_interval: 5,
            // ---- 删种/抓种/抢种闸门（1.3.6）----
            keep_tags: '',
            delete_window: '',
            black_car_enabled: false,
            black_car_dl_speed: 5,
            black_car_up_speed: 0.5,
            black_car_minutes: 10,
            slow_car_enabled: false,
            slow_car_dl_speed: 0.5,
            slow_car_up_speed: 0.2,
            slow_car_minutes: 5,
            add_timeout_hours: 0,
            ratio_mode: 'download',
            fetch_max_sleep_minutes: 0,
            max_add_per_hour: 0,
            auto_reannounce: true,
            reannounce_minutes: 5,
            max_global_dl_speed: 0,
            max_global_up_speed: 0,
        },
        sites: [],
    };
}

// 「参与刷流的站点」用域名当键：站点名可以随便改（改成中文也不影响选择）
function siteKey(site) {
    // 后端 /api/config 已经算好稳定键（显式 domain 优先），优先用它，
    // 避免这里从 base_url 推导出 zp.m-team.io 这种和配置对不上的值
    if (site && site.key) return String(site.key).trim().toLowerCase();
    if (site && site.domain) return String(site.domain).trim().toLowerCase();
    const url = (site && (site.base_url || site.rss_url)) || '';
    let host = '';
    try {
        host = new URL(url).hostname.toLowerCase();
    } catch (e) {
        host = '';
    }
    host = host.replace(/^www\./, '');
    return host || (site && site.name) || '';
}

function stripPayload(form) {
    return {
        brush: {
            min_disk_space: { value: form.brush.min_disk_space.value, unit: form.brush.min_disk_space.unit },
            site_quota: Number(form.brush.site_quota) || 0,
            max_downloading_torrents: form.brush.max_downloading_torrents,
            download_speed_min: Number(form.brush.download_speed_min) || 0,
            slow_delete_minutes: Number(form.brush.slow_delete_minutes) || 0,
            slow_delete_speed: Number(form.brush.slow_delete_speed) || 0,
            slow_up_delete_enabled: !!form.brush.slow_up_delete_enabled,
            slow_up_delete_minutes: Number(form.brush.slow_up_delete_minutes) || 0,
            slow_up_delete_speed: Number(form.brush.slow_up_delete_speed) || 0,
            max_no_activate_time: form.brush.max_no_activate_time,
            free_end_delete_minutes: Number(form.brush.free_end_delete_minutes) || 0,
            work_time: form.brush.work_time || '',
            download_cycle: form.brush.download_cycle,
            promotions: [...(form.brush.promotions || [])],
            exclude_hr: !!form.brush.exclude_hr,
            min_free_hours: form.brush.min_free_hours,
            brush_interval: form.brush.brush_interval,
            // 只保留当前还存在的站点（按域名键比对），站点删掉后不留下无效选择
            target_sites: (form.brush.target_sites || [])
                .filter(k => form.sites.some(s => siteKey(s) === k)),
            target_none: !!form.brush.target_none,
            site_rotate_fetch: !!form.brush.site_rotate_fetch,
            site_rotate_download: !!form.brush.site_rotate_download,
            // ---- 刷流新增项 ----
            seed_time: Number(form.brush.seed_time) || 0,
            hr_seed_time: Number(form.brush.hr_seed_time) || 0,
            seed_ratio: Number(form.brush.seed_ratio) || 0,
            seed_volume_gb: Number(form.brush.seed_volume_gb) || 0,
            seed_pool_offline_ignore_hours: Number(form.brush.seed_pool_offline_ignore_hours) || 0,
            condition_delete_max_per_round: Number(form.brush.condition_delete_max_per_round) || 0,
            include: (form.brush.include || '').trim(),
            exclude: (form.brush.exclude || '').trim(),
            size: (form.brush.size || '').trim(),
            seeder: (form.brush.seeder || '').trim(),
            pubtime: (form.brush.pubtime || '').trim(),
            fail_backoff_minutes: Number(form.brush.fail_backoff_minutes) || 0,
            qb_category: (form.brush.qb_category || '').trim() || 'ptbrush',
            check_interval: Number(form.brush.check_interval) || 5,
            // ---- 删种/抓种/抢种闸门（1.3.6）----
            keep_tags: (form.brush.keep_tags || '').trim(),
            delete_window: (form.brush.delete_window || '').trim(),
            black_car_enabled: !!form.brush.black_car_enabled,
            black_car_dl_speed: Number(form.brush.black_car_dl_speed) || 0,
            black_car_up_speed: Number(form.brush.black_car_up_speed) || 0,
            black_car_minutes: Number(form.brush.black_car_minutes) || 0,
            slow_car_enabled: !!form.brush.slow_car_enabled,
            slow_car_dl_speed: Number(form.brush.slow_car_dl_speed) || 0,
            slow_car_up_speed: Number(form.brush.slow_car_up_speed) || 0,
            slow_car_minutes: Number(form.brush.slow_car_minutes) || 0,
            add_timeout_hours: Number(form.brush.add_timeout_hours) || 0,
            ratio_mode: form.brush.ratio_mode === 'size' ? 'size' : 'download',
            fetch_max_sleep_minutes: Number(form.brush.fetch_max_sleep_minutes) || 0,
            max_add_per_hour: Number(form.brush.max_add_per_hour) || 0,
            auto_reannounce: !!form.brush.auto_reannounce,
            reannounce_minutes: Number(form.brush.reannounce_minutes) || 0,
            max_global_dl_speed: Number(form.brush.max_global_dl_speed) || 0,
            max_global_up_speed: Number(form.brush.max_global_up_speed) || 0,
        },
        sites: form.sites.map(s => ({
            name: s.name,
            type: s.type || '',
            base_url: s.base_url || '',
            rss_url: s.rss_url || '',
            cookie: s.cookie || '',
            headers: (s.headers || []).map(h => ({ key: h.key, value: h.value || '' })),
        })),
    };
}

export default defineComponent({
    name: 'Config',
    components: { SizeInput, WorkTimePicker },
    setup() {
        const form = reactive(emptyForm());
        // 页面只渲染 form.brush / form.sites / promotionTypes 这几块：
        // supported_sites / site_types 后端仍在回，但刷流配置页没有任何地方用到，
        // 以前存下来纯粹是两份没人读的 ref，去掉省得以后误以为这里有站点库数据。
        const promotionTypes = ref([]);
        const loaded = ref(false);
        const loading = ref(false);
        const saving = ref(false);
        // 配置版本号：保存时回传；页面数据过期会被后端拒绝，避免覆盖别处的改动
        const rev = ref('');

        // 「参与刷流的站点」：空数组 = 全部站点参与（新增站点自动加入）；
        // 关掉任意站点时展开成显式列表，全部打开时再收回空数组。
        const siteKeyList = computed(() => (form.sites || []).map(s => siteKey(s)));
        // 站点开关按中文站名排序（中文排序规则，等同拼音序），与「站点配置」页的「按名称」一致
        const brushSiteList = computed(() => (form.sites || []).slice().sort(
            (a, b) => String(a.name || '').localeCompare(String(b.name || ''), 'zh-Hans-CN')
        ));
        // 只有用户亲手改过站点开关才置 true：后端据此判断「名单变窄」是不是有意的
        const targetsTouched = ref(false);

        // 低速删种分钟必须短于「低速种子不占位」的判定窗口，否则会先让位后删，可能超发
        const slowDeleteOverWindow = computed(() => {
            const minutes = Number(form.brush.slow_delete_minutes) || 0;
            const cycle = Number(form.brush.download_cycle) || 1200;
            return minutes > 0 && minutes * 60 >= cycle;
        });
        const downloadCycleMinutes = computed(() => Math.round((Number(form.brush.download_cycle) || 1200) / 60));

        function isTargeted(site) {
            if (form.brush.target_none) return false;
            const list = form.brush.target_sites || [];
            if (!list.length) return true;
            return list.includes(siteKey(site));
        }

        function toggleTarget(site, on) {
            targetsTouched.value = true;
            const key = siteKey(site);
            // 当前是「一个都不参与」时，先清掉这个标记再按开关算名单
            let list = form.brush.target_none ? [] : (form.brush.target_sites || []).slice();
            // 名单留空且不是「都不参与」= 全部参与，先展开成全部键再关掉这一个
            if (!form.brush.target_none && !list.length) list = siteKeyList.value.slice();
            if (on) {
                if (!list.includes(key)) list.push(key);
            } else {
                list = list.filter(k => k !== key);
            }
            const coveredAll = siteKeyList.value.every(k => list.includes(k));
            if (coveredAll) {
                // 全部打开就收回空数组，以后新加的站点自动加入
                form.brush.target_sites = [];
                form.brush.target_none = false;
            } else if (!list.length) {
                // 一个都不剩：必须显式标记「都不参与」，否则空数组会被当成「全部参与」
                form.brush.target_sites = [];
                form.brush.target_none = true;
            } else {
                form.brush.target_sites = list;
                form.brush.target_none = false;
            }
            // 开关改动当场保存：以前要用户再点「保存」才生效，一旦刷新页面就恢复成旧值，像是「自己又打开了」
            scheduleTargetSave();
        }

        let targetSaveTimer = null;
        // 保存进行中又点了开关：不能直接丢掉，记下来等本次保存结束后立刻补一次
        let targetSaveQueued = false;

        function scheduleTargetSave() {
            if (targetSaveTimer) clearTimeout(targetSaveTimer);
            targetSaveTimer = setTimeout(() => {
                targetSaveTimer = null;
                persistTargets();
            }, 350);
        }

        async function persistTargets(options) {
            // 离开页面时补存的那一次静默处理：组件已经卸载，再弹「已保存」是很怪的一下
            const silent = !!(options && options.silent);
            if (!loaded.value) return;
            if (saving.value) {
                targetSaveQueued = true;
                return;
            }
            saving.value = true;
            let ok = false;
            try {
                const payload = stripPayload(form);
                payload.rev = rev.value;
                payload.targets_touched = true;
                const res = await api.put('/api/config', payload);
                if (res?.rev) rev.value = res.rev;
                targetsTouched.value = false;
                ok = true;
                if (!silent) ElMessage.success(`已保存：${targetSummary.value}`);
            } catch (e) {
                if (!silent) ElMessage.error(e.message || '保存参与站点失败');
                await load();
            } finally {
                saving.value = false;
                if (targetSaveQueued) {
                    targetSaveQueued = false;
                    // 只有这次存成功了才补下一次：失败时 load() 已经把表单拉回服务器上的真实值，
                    // 再重试只会拿旧目标值反复打接口
                    if (ok) persistTargets();
                }
            }
        }

        // 350ms 防抖窗口内直接切走页面时，别把刚点的开关丢在本地
        onBeforeUnmount(() => {
            if (targetSaveTimer) {
                clearTimeout(targetSaveTimer);
                targetSaveTimer = null;
                persistTargets({ silent: true });
            }
        });

        const targetSummary = computed(() => {
            const total = (form.sites || []).length;
            if (form.brush.target_none) return `没有站点参与（0 / ${total}）`;
            const list = form.brush.target_sites || [];
            return list.length ? `仅 ${list.length} / ${total} 个站点参与` : `全部 ${total} 个站点参与`;
        });

        async function load() {
            loading.value = true;
            try {
                const data = await api.get('/api/config');
                rev.value = data.rev || '';
                targetsTouched.value = false;
                Object.assign(form.brush, data.brush);
                form.sites = data.sites || [];
                promotionTypes.value = data.promotion_types || [];
                loaded.value = true;
            } catch (e) {
                ElMessage.error(e.message || '加载失败');
            } finally {
                loading.value = false;
            }
        }

        async function save() {
            saving.value = true;
            try {
                const payload = stripPayload(form);
                payload.rev = rev.value;
                payload.targets_touched = targetsTouched.value;
                const res = await api.put('/api/config', payload);
                const n = (res?.sites_count ?? form.sites.length);
                ElMessage.success(`${res?.message || '已保存'}（共 ${n} 个站点）`);
                // 保种时间改小：告诉用户会命中多少颗、每轮最多删多少，避免以为一键清空
                const pv = res?.seed_preview;
                if (pv && pv.hit > 0) {
                    const cap = pv.per_round > 0
                        ? `每轮最多删 ${pv.per_round} 颗，其余在后续轮次依次删除`
                        : '未设置每轮上限，会一次性全部删除';
                    // 手动暂停/停止的种不参与任何自动删种，提示里说清已被排除
                    const paused = pv.skipped_paused > 0
                        ? `（另有 ${pv.skipped_paused} 颗你手动暂停/停止的种，不会被删）`
                        : '';
                    ElMessage.warning({
                        message: `保种时间改成 ${pv.seed_time} 小时后，当前有 ${pv.hit} 颗种子已到期：${cap}。${paused}`,
                        duration: 8000,
                    });
                }
                // 保种总量改小：说清会删多少颗、放回多少 GiB，以及多少颗因没做满保种时长先留着
                const vp = res?.seed_volume_preview;
                if (vp && vp.hit > 0) {
                    const vcap = vp.per_round > 0
                        ? `每轮最多删 ${vp.per_round} 颗，其余在后续轮次依次删除`
                        : '未设置每轮上限，会一次性全部删除';
                    const keep = vp.keep_blocked > 0
                        ? `；另有 ${vp.keep_blocked} 颗还没做满保种时长，先留着不删`
                        : '';
                    const off = vp.ignored_count > 0
                        ? `；有 ${vp.ignored_count} 台下载器掉线被忽略，上面的数字不含它们`
                        : '';
                    ElMessage.warning({
                        message: `保种总量改成 ${vp.seed_volume_gb} GiB 后超出 ${vp.over_gb} GiB，当前有 ${vp.hit} 颗可回收（约 ${vp.freed_gb} GiB）：${vcap}${keep}${off}。`,
                        duration: 9000,
                    });
                }
                await load();
            } catch (e) {
                if (e.status === 409) {
                    // 页面拿的是旧配置：拒绝保存，把最新配置拉回来，避免覆盖别处的改动
                    ElMessage.error(e.message || '配置已过期，请刷新后重试');
                    await load();
                } else if (e.details?.length) {
                    const first = e.details[0];
                    ElMessage.error(`${first.loc?.join('.')}: ${first.msg}`);
                } else {
                    ElMessage.error(e.message || '保存失败');
                }
            } finally {
                saving.value = false;
            }
        }

        async function testSite(site) {
            // 刷流配置页的站点表没有测试按钮（连通性测试在「站点配置」页做），
            // 这个入口留着给旧调用方用，参数与 /api/config/test-site 对齐。
            try {
                const res = await api.post('/api/config/test-site', {
                    name: site.name,
                    type: site.type || '',
                    base_url: site.base_url || '',
                    rss_url: site.rss_url || '',
                    cookie: site.cookie,
                    api_key: site.api_key || '',
                    proxy: !!site.proxy,
                    headers: site.headers,
                });
                if (res?.ok) ElMessage.success(res.message);
                else ElMessage.error(res?.message || '站点测试失败');
            } catch (e) {
                ElMessage.error(e.message || '请求失败');
            }
        }

        // 一键关闭全部条件删种，回到「只按无上传/过期清理」的老行为
        function clearDeleteConditions() {
            form.brush.seed_time = 0;
            form.brush.hr_seed_time = 0;
            form.brush.seed_ratio = 0;
            form.brush.seed_volume_gb = 0;
            form.brush.slow_up_delete_enabled = false;
            form.brush.slow_up_delete_minutes = 0;
            // 黑车/慢车/添加超时一起关掉，别留半开的规则
            form.brush.black_car_enabled = false;
            form.brush.slow_car_enabled = false;
            form.brush.add_timeout_hours = 0;
        }

        // 默认值：本软件只做一件事——在免费期里尽快下完、尽量多上传，
        // 所以做种不必留太久，磁盘和并发位要快速周转给新热门种。
        // 运行一次：立刻跑一轮选种加种 + 删种检查（和定时任务同一条链路）
        const running = ref(false);

        async function runOnce() {
            running.value = true;
            try {
                const res = await api.post('/api/brush/run', {});
                // 撞上定时任务那一轮没跑完：后端什么都没执行，别报「已运行一轮」。
                if (res && res.skipped) {
                    ElMessage.info((res && res.message) || '上一轮刷流还在进行中，本次已跳过');
                    return;
                }
                const added = Number((res && res.added) || 0);
                const chk = (res && res.check) || {};
                // 手点这一轮会连「免费到期 / 无上传超时 / 低速删种」这三条一起跑，
                // 它们和下面六条规则都在 check 里，漏任何一条提示里的删种数就比实际少。
                const deleted = Object.values(chk).reduce((sum, v) => sum + (Number(v) || 0), 0);
                // 删种检查整体失败时后端会把原因放在 check_error（加种已经执行完）：
                // 这时 check 是空的，绝不能报「删种检查完成（删 0 个）」—— 那是假成功。
                const checkError = (res && res.check_error) || '';
                if (checkError) {
                    ElMessage.warning({
                        message: `已运行一轮：新增 ${added} 个种子，但删种检查失败（${checkError}），本轮没有删除任何种子`,
                        duration: 9000,
                    });
                } else if (added > 0) {
                    ElMessage.success(`已运行一轮：新增 ${added} 个种子，删种检查完成（删 ${deleted} 个）`);
                } else {
                    ElMessage.warning(`已运行一轮：本轮未加种，删种检查完成（删 ${deleted} 个），原因见仪表盘诊断`);
                }
            } catch (e) {
                ElMessage.error(e.message || '运行失败');
            } finally {
                running.value = false;
            }
        }

        // 促销类型多选：点「不限制」会独占，点具体类型会取消「不限制」
        function togglePromotion(value) {
            const cur = [...(form.brush.promotions || [])];
            if (value === 'all') {
                form.brush.promotions = cur.includes('all') ? ['free', 'free_2x'] : ['all'];
                return;
            }
            if (cur.includes('all')) {
                form.brush.promotions = [value];
                return;
            }
            if (cur.includes(value)) {
                const rest = cur.filter((v) => v !== value);
                form.brush.promotions = rest.length ? rest : ['free'];
            } else {
                form.brush.promotions = [...cur, value];
            }
        }

        // 说明文字默认折叠成 3 行，点页头「展开说明」看全文；选择记在 localStorage
        let helpSaved = '0';
        try { helpSaved = localStorage.getItem('ptbrush_config_help') || '0'; } catch (e) {}
        const showAllHelp = ref(helpSaved === '1');
        watch(showAllHelp, function (v) {
            try { localStorage.setItem('ptbrush_config_help', v ? '1' : '0'); } catch (e) {}
        });

        onMounted(load);

        return {
            form, brushSiteList, promotionTypes, loaded, loading, saving,
            load, save, testSite, togglePromotion, siteKey,
            clearDeleteConditions, runOnce, running,
            isTargeted, toggleTarget, targetSummary, persistTargets,
            slowDeleteOverWindow, downloadCycleMinutes, showAllHelp,
        };
    },
    template: `
        <div class="config-page" :class="{ 'help-open': showAllHelp }">
            <div class="config-page-header">
                <div>
                    <h2>刷流配置</h2>
                    <div class="config-page-sub">
                        刷流条件与调度参数，保存后立即生效，不需要重启容器。每项下方的说明默认折叠，需要时点右侧「展开说明」。
                    </div>
                </div>
                <div class="config-actions">
                    <el-button class="cfg-help-toggle" text size="small" @click="showAllHelp = !showAllHelp">
                        {{ showAllHelp ? '收起说明' : '展开说明' }}
                    </el-button>
                    <el-button :loading="running" :disabled="!loaded" plain @click="runOnce" title="手动跑一轮：选种加种 + 删种检查">运行一次</el-button>
                </div>
            </div>

            <div v-if="loading && !loaded" style="text-align:center;padding:48px;color:#909399;">
                加载中...
            </div>

            <template v-if="loaded">
                <!-- 1. 站点 -->
                <el-card class="cfg-card" shadow="never">
                    <template #header>
                        <div class="cfg-card-head">
                            <strong>参与刷流的站点</strong>
                            <span class="cfg-hint">开关改动立即保存</span>
                        </div>
                    </template>
                    <el-form label-position="top">
                        <div class="form-grid">
                            <el-form-item class="form-full">
                                <div class="cfg-panel">
                                    <div class="site-toggle-list" style="width:100%;">
                                        <div
                                            v-for="s in brushSiteList"
                                            :key="siteKey(s)"
                                            class="site-toggle-row">
                                            <div class="site-toggle-main">
                                                <strong class="site-toggle-name">{{ s.name }}</strong>
                                                <el-tag v-if="s.enabled === false" size="small" type="info">已停用</el-tag>
                                            </div>
                                            <el-switch
                                                :model-value="isTargeted(s)"
                                                @change="toggleTarget(s, $event)" />
                                        </div>
                                        <div v-if="!form.sites.length" class="site-toggle-empty">
                                            还没有配置站点，先去「站点配置」页添加。
                                        </div>
                                    </div>
                                </div>
                                <div class="field-help">
                                    开着的站点才会抓种、刷流；开关改动会立即保存。全部站点都打开时，新加的站点会自动加入；只打开部分站点时，新加的站点不会自动加入。
                                </div>
                            </el-form-item>
                        </div>
                    </el-form>
                </el-card>

                <!-- 2. 抓种与调度 -->
                <el-card class="cfg-card" shadow="never">
                    <template #header>
                        <div class="cfg-card-head"><strong>抓种与调度</strong></div>
                    </template>
                    <el-form label-position="top">
                        <div class="form-grid">
                            <el-form-item label="抓种站点轮值">
                                <div class="cfg-switch">
                                    <el-switch v-model="form.brush.site_rotate_fetch" />
                                    <span class="cfg-state" :class="{ on: form.brush.site_rotate_fetch }">{{ form.brush.site_rotate_fetch ? '每轮只抓一个站，按顺序轮流' : '每个周期抓全部站点' }}</span>
                                </div>
                                <div class="field-help">
                                    同时开启 2 个以上站点时，每个抓种周期只抓一个站点，下一周期换下一个，降低多站同时请求的风控和频控压力。只开 1 个站时不受影响。修改后点右上角「保存」生效。
                                </div>
                            </el-form-item>
                            <el-form-item label="最长休眠">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.fetch_max_sleep_minutes"
                                        :min="0" :max="1440" :step="5"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">分钟</span>
                                </div>
                                <div class="field-help">
                                    上次成功抓种距今超过这么多分钟，本轮抓到的种子<b>全部丢弃</b>，只更新时间戳。防断网或站点挂了几小时再恢复时，RSS 里堆着这段时间的全部新种、一次涌入把下载位挤爆。建议填抓种间隔的 3-5 倍（间隔 10 分钟就填 30-50）。填 0 关闭。
                                </div>
                            </el-form-item>
                            <el-form-item label="每小时最多加种">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.max_add_per_hour"
                                        :min="0" :max="1000" :step="5"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">个</span>
                                </div>
                                <div class="field-help">
                                    最近一小时加进下载器的种子到量就停手，到下一轮有额度再继续。并发位管的是「同时下几个」，管不了「一小时往里塞了多少」，站点风控看的正是后者。填 0 关闭。
                                </div>
                            </el-form-item>
                            <el-form-item label="刷流间隔">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.brush_interval"
                                        :min="5" :max="1440" :step="1" step-strictly
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">分钟</span>
                                </div>
                                <div class="field-help">
                                    每隔这么多分钟检查一次并决定要不要新增刷流种子。最小 5 分钟（填小于 5 的值会按 5 处理），最大 1440 分钟（一天）。保存后立即生效，不用重启容器。它只决定“多久看一次”，真正能不能加种还受工作时间、同时下载数上限、剩余磁盘空间等条件约束。候选种子库按同一间隔抓取，两者同频，所以新种从发布到被挑走取决于两轮检查的间隔。
                                </div>
                            </el-form-item>
                            <el-form-item label="检查周期">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.check_interval"
                                        :min="1" :max="1440" :step="1" step-strictly
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">分钟</span>
                                </div>
                                <div class="field-help">
                                    删种与状态检查单独用这个周期，跟上面的刷流间隔互不影响。每一轮会一起跑「免费结束前清理 + 无上传清理 + 低速删种 + 条件删种」。它通常比刷流间隔跑得更勤，种子下不动或一直等待时能更快腾出并发位。修改后保存即时生效。
                                </div>
                            </el-form-item>
                            <el-form-item class="form-full" label="工作时间">
                                <div class="cfg-chip">{{ form.brush.work_time || '全天 24 小时' }}</div>
                                <WorkTimePicker v-model="form.brush.work_time" />
                                <div class="field-help">
                                    绿色格子表示该小时允许新增刷流任务；不选任何小时则全天允许。它只限制“新增刷流”，状态采集、清理和已有任务不会因此停止。
                                </div>
                            </el-form-item>
                        </div>
                    </el-form>
                </el-card>

                <!-- 3. 选种条件 -->
                <el-card class="cfg-card" shadow="never">
                    <template #header>
                        <div class="cfg-card-head"><strong>选种条件</strong></div>
                    </template>
                    <el-form label-position="top">
                        <div class="form-grid cols-2">
                            <el-form-item class="form-full" label="促销类型（可多选）">
                                <div class="cfg-chips">
                                    <el-checkbox
                                        v-for="p in promotionTypes"
                                        :key="p.value"
                                        :model-value="form.brush.promotions.includes(p.value)"
                                        @change="togglePromotion(p.value)">
                                        {{ p.label }}
                                    </el-checkbox>
                                </div>
                                <div class="field-help">
                                    一般只勾「免费」和「2X免费」，下载不计下载量。想刷上传、又不心疼下载量的站，可以加勾「2X上传」或「50%下载」。勾「不限制」会连非促销种子一起下，纯烧下载量，除非你是大管宽且站不记下载量，否则不建议。
                                </div>
                            </el-form-item>
                            <el-form-item label="排除 H&amp;R 种子">
                                <div class="cfg-switch">
                                    <el-switch v-model="form.brush.exclude_hr" />
                                    <span class="cfg-state" :class="{ on: form.brush.exclude_hr }">{{ form.brush.exclude_hr ? '带 H&R 标记的种子不下载' : 'H&R 种子也会下载' }}</span>
                                </div>
                                <div class="field-help">
                                    站点在列表页给种子打了 H&amp;R 标记（图标或文字）时就不下载，避免下了不保种被记 H&amp;R。注意：少数站只在详情页标 H&amp;R，列表页看不出来，这种识别不到，保种时间仍需自己盯。
                                </div>
                            </el-form-item>
                            <el-form-item label="免费剩余不足则不下载">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.min_free_hours"
                                        :min="0" :max="720"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">小时</span>
                                </div>
                                <div class="field-help">
                                    免费种子剩余免费时间少于这个小时数就不再新增，避免刚下完免费就结束、后面白忙。填 0 表示不限制。
                                </div>
                            </el-form-item>
                            <el-form-item label="种子体积范围">
                                <el-input v-model="form.brush.size" clearable placeholder="例如 100 或 10-80">
                                    <template #suffix><span class="cfg-unit">GiB</span></template>
                                </el-input>
                                <div class="field-help">
                                    <strong style="color:#f56c6c;font-weight:700;">单值表示上限：填 <code>100</code> 表示只下 100 GiB 以内的，再大的包不会被加入。</strong>区间表示两端都卡：<code>10-80</code> 表示只下 10 GiB 到 80 GiB 之间（两个数写反了会自动对调）。留空不限制。这是选种门槛：整包体积不在范围内就不会被加入。太大的包会长时间占着并发位、还会把盘塞满。
                                </div>
                            </el-form-item>
                            <el-form-item label="做种人数范围">
                                <el-input v-model="form.brush.seeder" clearable placeholder="例如 30 或 10-50" />
                                <div class="field-help">
                                    <strong style="color:#f56c6c;font-weight:700;">单值表示上限：填 <code>30</code> 表示做种人数超过 30 就不下（人太多抢不到上传）。</strong>区间表示两端都卡：<code>10-50</code>（两个数写反了会自动对调）。留空不限制。
                                </div>
                            </el-form-item>

                            <el-form-item label="包含关键词">
                                <el-input v-model="form.brush.include" clearable placeholder="正则，例如 2160p|HDR；留空不限制" />
                                <div class="field-help">
                                    对种子标题做正则匹配，不区分大小写。写了就只下命中的种子，多个关键词用 <code>|</code> 分隔。正则写错保存时会直接报错。
                                </div>
                            </el-form-item>
                            <el-form-item label="排除关键词">
                                <el-input v-model="form.brush.exclude" clearable placeholder="正则，例如 1080p|DV|国语；命中就不下" />
                                <div class="field-help">
                                    标题命中这个正则就跳过。常用来避开不想要的规格或重编码版本，优先级高于包含关键词。
                                </div>
                            </el-form-item>
                            <el-form-item label="发布时间范围">
                                <el-input v-model="form.brush.pubtime" clearable placeholder="例如 60 或 10-120">
                                    <template #suffix><span class="cfg-unit">分钟</span></template>
                                </el-input>
                                <div class="field-help">
                                    <strong style="color:#f56c6c;font-weight:700;">单值表示上限：填 <code>60</code> 表示只下 60 分钟内发布的。</strong>区间表示两端都卡：<code>10-120</code>（两个数写反了会自动对调）。留空不限制。<br>
                                    时间取站点上的「发布时间」，不是本地入库时间；站点没给出发布时间的种子会被跳过（诊断里记为「缺少发布时间」）。
                                </div>
                            </el-form-item>
                        </div>
                    </el-form>
                </el-card>

                <!-- 4. 并发与带宽 -->
                <el-card class="cfg-card" shadow="never">
                    <template #header>
                        <div class="cfg-card-head"><strong>并发、磁盘与带宽</strong></div>
                    </template>
                    <el-form label-position="top">
                        <div class="form-grid cols-2">
                            <el-form-item label="下载位站点轮值">
                                <div class="cfg-switch">
                                    <el-switch v-model="form.brush.site_rotate_download" />
                                    <span class="cfg-state" :class="{ on: form.brush.site_rotate_download }">{{ form.brush.site_rotate_download ? '下载位按站点轮流分配' : '按全局评分挑种' }}</span>
                                </div>
                                <div class="field-help">
                                    同时开启 2 个以上站点时，每轮挑种按站点轮流取，避免某个高分站把并发位占满；多出来的位子每轮换站先拿。关闭则仍按全局评分竞争。修改后点右上角「保存」生效。
                                </div>
                            </el-form-item>
                            <el-form-item label="最大同时下载种子数">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.max_downloading_torrents"
                                        :min="1" :max="100"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">个</span>
                                </div>
                                <div class="field-help">
                                    只统计本工具加入到 qBittorrent、并且真的在下种的未完成任务。显示「等待」、排队、暂停的种子不占名额，下载速度一直很低的也不占（见下一项）。达到上限后不再新增，已完成或其他分类的种子不计入。多个下载器上的刷流种子合并计数。
                                </div>
                            </el-form-item>
                            <el-form-item label="低速种子不占下载位">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.download_speed_min"
                                        :min="0" :max="200" :step="0.1" :precision="1"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">MiB/s</span>
                                </div>
                                <div class="field-help">
                                    未完成种子的下载速度低于这个值、并且持续一个判定窗口以上，就不再占用「最大同时下载种子数」的名额，让新种子可以补进来。这个值约半条线的下行带宽：定得比带宽还高，位会被周期性全部腾空、并发超发，下载反而摊薄。这一步故意排在「低速下载持续就删」后面：死种先被删掉、位随删释放，只有「活着但偏慢」的种子才靠这条让位。填 0 表示关闭这条判断（只看状态，等待中/排队/暂停照样不占位）。
                                </div>
                            </el-form-item>
                            <el-form-item label="下载器速度闸">
                                <div class="number-action-row row-wrap">
                                    <span class="row-unit">下行 ≥</span>
                                    <el-input-number
                                        v-model="form.brush.max_global_dl_speed"
                                        :min="0" :max="10240" :step="10"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">上行 ≥</span>
                                    <el-input-number
                                        v-model="form.brush.max_global_up_speed"
                                        :min="0" :max="10240" :step="10"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">MiB/s 就不加种</span>
                                </div>
                                <div class="field-help">
                                    看的是 qB <b>整体</b>当前速度，不是单种速度。线已经跑满时再塞新种，只会把带宽摊薄到老种上，两边都进不了做种。多个下载器时，只有<b>全部下载器都达到闸门</b>才整轮停；单台跑满只跳过绑定它的站点，其它盘照常加种。盒子被限速、家宽跑满上行时最有价值。填 0 关闭（默认）；一般只填上行，按线路的八成分算。
                                </div>
                            </el-form-item>
                            <el-form-item label="最小剩余磁盘空间">
                                <SizeInput v-model="form.brush.min_disk_space" />
                                <div class="field-help">
                                    指 qBittorrent 通过 Web API 返回的剩余空间，通常是 qBittorrent 下载目录所在磁盘或 Docker 挂载卷。剩余空间低于这个值就只停止新增，已存在的任务仍按清理条件处理。如果种子体积上限接近或大于这个值，建议把下限调到“最大种子体积 + 10%～20% 余量”，否则磁盘快满时仍可能挑进一个装不下的包。
                                </div>
                            </el-form-item>
                            <el-form-item label="默认站点体积配额">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.site_quota"
                                        :min="0" :max="1000000" :step="100" :precision="0"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">GiB</span>
                                </div>
                                <div class="field-help">
                                    只对「没有在站点配置里单独填体积上限」的站点生效，是这些站点的默认额度；某个站要单独定，去「站点配置」里给那一站填「体积上限（GiB）」，填了就以站点自己的为准。口径是下载器里该站种子合计占用的体积（已完成 + 下载中一起算，按 qB 的站点标签统计）。抓种前、加种前都会核对：该站已占用 ≥ 上限就不抓；该站已占 + 这颗种子体积 &gt; 上限就跳过这一颗，报告里写「站点体积配额已满」。这里填 0 且站点也没单独填，就是不限制。保种场景用它把「永久保种」变成「有额度的保种」：额度内不删，超了先从死种和没价值的老种开始腾。
                                </div>
                            </el-form-item>
                        </div>
                    </el-form>
                </el-card>

                <!-- 5. 保种回收 -->
                <el-card class="cfg-card" shadow="never">
                    <template #header>
                        <div class="cfg-card-head">
                            <strong>保种回收</strong>
                            <el-button size="small" plain @click="clearDeleteConditions">全部关闭</el-button>
                        </div>
                    </template>
                    <el-form label-position="top">
                        <div class="form-grid">
                            <el-form-item label="做种时长达到就删">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.seed_time"
                                        :min="0" :max="720" :step="1" :precision="1"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">小时</span>
                                </div>
                                <div class="field-help">
                                    种子下载完成后做种满这么多小时就删除。填 0 表示不按做种时长删。这是「做够了就走」的主力条件，配合下面的分享率一起决定种子何时回收。
                                </div>
                            </el-form-item>
                            <el-form-item label="H&amp;R 种子做种时长达到才删">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.hr_seed_time"
                                        :min="0" :max="720" :step="1" :precision="1"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">小时</span>
                                </div>
                                <div class="field-help">
                                    带 H&amp;R 标记的种子走单独分支，只按做种时长回收，不套用普通种子的其他条件：这一项和站点详情页写明的时数里，达到更长的那个才删，分享率再高也不提前删。填 0 表示不额外加自己的时长要求，只按站点详情页写明的时数回收；站点也没写时数时就一直保留、不再按分享率删（分享率高也可能被判 H&amp;R），需要回收请把这里填上。删前仍会去站点核对这颗是不是 H&amp;R，本地没标记的也会被认出来并保留。
                                </div>
                            </el-form-item>
                            <el-form-item label="分享率达到就删（仅已完成种子）">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.seed_ratio"
                                        :min="0" :max="100" :step="0.1" :precision="2"
                                        controls-position="right" class="cfg-num" />
                                </div>
                                <div class="field-help">
                                    下载完成的种子分享率达到这个值就删除。未下完的种子不看分享率。填 1.0 时，实测做种 12 小时内只到 0.1~0.4，填 3.0 基本永不触发；这条只当暴涨种的兜底。填 0 表示不按分享率删。
                                </div>
                            </el-form-item>
                            <el-form-item label="保种总量达到就删最早的">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.seed_volume_gb"
                                        :min="0" :max="1000000" :step="100"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">GiB</span>
                                </div>
                                <div class="field-help">
                                    盘上<b>正在做种</b>的种子（已下完、没被你暂停）合计体积达到这个数，就按做种时长从长到短把最早的种子删掉，删到回到这个数以下为止——盘上保种量恒定，新的进、旧的出。填 0 表示不限制。
                                    只算正在做种的种子：<b>保护名单</b>里的、手动暂停的、H&amp;R 还没做满的都既不计入、也不会被这条删掉，所以它们再多也不会逼着去删别的种。仪表盘「做种体积」卡片是<b>把这些全算进去</b>的，按钮旁边那行「已用 / 上限」和日志里的数字才是这条规则真正看的量——对不上时先看仪表盘刷流诊断里的「不计入总量」那一行，差在哪几颗、多少 GiB 都写着。
                                    「做种时长」优先级更高：还没做满做种时长的种子<b>计入总量但不删</b>——它们还背着站点的做种义务，按容量回收掉等于把到期回收绕过去。所以总量超限、池子里又全是没做满时长的种子时，这一轮一颗都不删、加种也照旧暂停，等它们做满时长后自然进入回收队列。想按容量自由回收，把上面的「做种时长」填 0。
                                    和「站点体积配额」是两回事：配额超了是<b>不再加种</b>，这里超了是<b>删掉已经在保种的</b>；本项达成时加种也会暂停，避免刚加进来又马上按最早的删掉。
                                </div>
                            </el-form-item>
                            <el-form-item label="掉线下载器忽略时长">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.seed_pool_offline_ignore_hours"
                                        :min="0" :max="720" :step="1" :precision="1"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">小时</span>
                                </div>
                                <div class="field-help">
                                    只和上面的「保种总量」有关。多下载器时，<b>只要有一台读不到</b>，总量就算不全，加种会暂停（日志和仪表盘都会说明原因）——某台机器长期关着，加种就可能一直停着。填 0（默认）表示不忽略，维持「算不全就不加种」；填 6 这类数字表示某台<b>连续</b>读不到满 6 小时后，统计保种总量时先不计入它、加种恢复；它一读得到就立刻重新计入，不用重启。这条只放宽加种，不影响删种：删种只按读得到的部分算，少算只会少删，不会误删。
                                </div>
                            </el-form-item>
                            <el-form-item label="每轮最多删几颗">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.condition_delete_max_per_round"
                                        :min="0" :max="500" :step="5"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">颗</span>
                                </div>
                                <div class="field-help">
                                    约束「做种时长」「分享率」「保种总量」这三条：把保种时间改小、或保种总量超限以后，种子会按做种时长从长到短排队，每轮删这么多，剩下的下一轮继续，不会在同一秒把几百颗种子连文件一起删掉。填 0 表示不限制（老行为，改小阈值会整批立即删）。免费到期、促销失效、黑车慢车、低速、添加超时这些止损规则不受影响。另外，所有自动删种都会跳过保护名单里的种子，以及你在 qB 里手动暂停/停止的种子。
                                </div>
                            </el-form-item>
                            <el-form-item label="分享率口径">
                                <el-select v-model="form.brush.ratio_mode">
                                    <el-option value="download" label="上传 / 下载（qB 默认）" />
                                    <el-option value="size" label="上传 / 种子体积（贴近站点保种考核）" />
                                </el-select>
                                <div class="field-help">
                                    决定上面「分享率达到就删」怎么算。选「上传/下载」就是 qB 面板上的比值；选「上传/种子体积」对保种考核类站点更贴近它们的口径（大种难得涨、小种容易涨），换口径后同一个阈值松紧会变，先按默认用。
                                </div>
                            </el-form-item>
                            <div class="field-help cfg-note-full">
                                以上条件按顺序检查，命中任意一条即删除；H&amp;R 种子只走它自己的两条。
                            </div>
                        </div>
                    </el-form>
                </el-card>

                <!-- 6. 止损清理 -->
                <el-card class="cfg-card" shadow="never">
                    <template #header>
                        <div class="cfg-card-head"><strong>止损清理</strong></div>
                    </template>
                    <el-form label-position="top">
                        <div class="form-grid cols-2">
                            <div class="cfg-section">按速度止损</div>
                            <el-form-item label="低速下载持续就删">
                                <div class="number-action-row row-wrap">
                                    <el-input-number
                                        v-model="form.brush.slow_delete_speed"
                                        :min="0" :max="200" :step="0.1" :precision="1"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">MiB/s 以下</span>
                                    <el-input-number
                                        v-model="form.brush.slow_delete_minutes"
                                        :min="0" :max="1440" :step="5"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">分钟</span>
                                </div>
                                <div class="field-help">
                                    只管下载：没下完的种子，下载速度低于这个值、或者一直卡在「等待/排队」没能开始下载，持续这么多分钟就删掉，让位给新种。不看上传速度，也不会因为分享率低就删。自己一套阈值，和上面「低速种子不占下载位」互不影响；计时从掉速/进入等待那一刻算，中途速度回升或开始下载就清零。这个分钟数必须短于上面的判定窗口，否则会先让出下载位、种子却还留着，可能造成并发超发；填 0 分钟表示不删。H&R 种子和你手动暂停/停止的种子不参与这条（暂停是「先别下」，不算下不动）。
                                    <div v-if="slowDeleteOverWindow" style="color:#e6a23c;font-weight:600;margin-top:6px;">
                                        当前低速删种 {{ form.brush.slow_delete_minutes }} 分钟，不短于「低速种子不占下载位」的 {{ downloadCycleMinutes }} 分钟窗口；会先让出下载位、种子还没删，可能并发超发。建议把删种分钟改到窗口以内。
                                    </div>
                                </div>
                            </el-form-item>
                            <el-form-item label="低速上传持续就删">
                                <div class="cfg-switch">
                                    <el-switch v-model="form.brush.slow_up_delete_enabled" />
                                    <span class="cfg-state" :class="{ on: form.brush.slow_up_delete_enabled }">{{ form.brush.slow_up_delete_enabled ? '下完的种达到条件就删' : '关闭：不判任何种子' }}</span>
                                </div>
                                <div class="number-action-row row-wrap" style="margin-top:6px;">
                                    <el-input-number
                                        v-model="form.brush.slow_up_delete_speed"
                                        :min="0" :max="200" :step="0.05" :precision="2"
                                        :disabled="!form.brush.slow_up_delete_enabled"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">MiB/s 以下</span>
                                    <el-input-number
                                        v-model="form.brush.slow_up_delete_minutes"
                                        :min="0" :max="1440" :step="5"
                                        :disabled="!form.brush.slow_up_delete_enabled"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">分钟</span>
                                </div>
                                <div class="field-help">
                                    只管上传，且<strong style="color:#f56c6c;font-weight:700;">只监测已经下载完成的种子</strong>：下载中的种上传速度低是正常的（数据还没凑齐），拿它当下的速度判会误删抢手种；已下完的种挂着却只跑 0.0x MiB/s，才说明真没人要。上传速度低于这个值并持续这么多分钟，就删掉腾出保种位和带宽。盒子（seedbox）位子有限，一个种挂着只跑 0.0x MiB/s，留着纯占坑，不如换新热门种。计时从掉速那一刻算，中途上传回升就清零；下载侧的死种另有「低速下载持续就删」管，两条互不影响。H&amp;R 种子跳过，不会被这条提前删掉；你手动暂停/停止的种也跳过（暂停时上传恒为 0，那不是没人拉，恢复做种后重新计时）。左侧开关是这条逻辑的总开关：关着的时候完全不判，两个数字只是记住的草稿（灰掉不可改）；打开后还要求阈值和分钟都大于 0 才真删，双保险。实际判定精度取决于检查周期，分钟数建议填检查周期的整数倍。
                                </div>
                            </el-form-item>
                            <el-form-item label="黑车：下载快但不上传">
                                <div class="cfg-switch">
                                    <el-switch v-model="form.brush.black_car_enabled" />
                                    <span class="cfg-state" :class="{ on: form.brush.black_car_enabled }">{{ form.brush.black_car_enabled ? '启用' : '关闭' }}</span>
                                </div>
                                <div class="number-action-row row-wrap" style="margin-top:6px;">
                                    <span class="row-unit">下载 ≥</span>
                                    <el-input-number
                                        v-model="form.brush.black_car_dl_speed"
                                        :min="0" :max="1024" :step="0.5" :precision="1"
                                        :disabled="!form.brush.black_car_enabled"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">上传 &lt;</span>
                                    <el-input-number
                                        v-model="form.brush.black_car_up_speed"
                                        :min="0" :max="1024" :step="0.1" :precision="1"
                                        :disabled="!form.brush.black_car_enabled"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">持续</span>
                                    <el-input-number
                                        v-model="form.brush.black_car_minutes"
                                        :min="0" :max="1440" :step="5"
                                        :disabled="!form.brush.black_car_enabled"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">分钟</span>
                                </div>
                                <div class="field-help">
                                    专门治「下得飞快、一点也传不出去」的种：下行被它占满、下载位被它占着，上传却接近 0，是刷流里最亏的形态。两个条件必须<b>同时连续满足</b>这么多分钟才删，速度抖动不会误删。只判未下完的种子；H&amp;R 和保护名单跳过。
                                </div>
                            </el-form-item>
                            <el-form-item label="慢车：下载和上传双低">
                                <div class="cfg-switch">
                                    <el-switch v-model="form.brush.slow_car_enabled" />
                                    <span class="cfg-state" :class="{ on: form.brush.slow_car_enabled }">{{ form.brush.slow_car_enabled ? '启用' : '关闭' }}</span>
                                </div>
                                <div class="number-action-row row-wrap" style="margin-top:6px;">
                                    <span class="row-unit">下载 &lt;</span>
                                    <el-input-number
                                        v-model="form.brush.slow_car_dl_speed"
                                        :min="0" :max="1024" :step="0.1" :precision="1"
                                        :disabled="!form.brush.slow_car_enabled"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">上传 &lt;</span>
                                    <el-input-number
                                        v-model="form.brush.slow_car_up_speed"
                                        :min="0" :max="1024" :step="0.05" :precision="2"
                                        :disabled="!form.brush.slow_car_enabled"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">持续</span>
                                    <el-input-number
                                        v-model="form.brush.slow_car_minutes"
                                        :min="0" :max="1440" :step="5"
                                        :disabled="!form.brush.slow_car_enabled"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">分钟</span>
                                </div>
                                <div class="field-help">
                                    比单看下载速度更准：既下不快也传不出去，纯占位。要求两侧<b>同时</b>低于阈值并连续持续，避免抢手种在切换 peer 的瞬间被误删。它和「低速下载持续就删」不冲突：那条只看下载、且是单条件；这条要两个条件一起成立。H&amp;R、保护名单、以及你手动暂停/停止的种都不参与（暂停时两侧速度都是 0，不算「车太重」）。
                                </div>
                            </el-form-item>

                            <div class="cfg-section">按时间兜底</div>
                            <el-form-item label="无上传超时">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.max_no_activate_time"
                                        :min="0"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">分钟</span>
                                </div>
                                <div class="field-help">
                                    只看上传速度：已经下完的种子连续这么多分钟上传速度都是 0，就认定没人拉了，删掉腾位置。正在下载的种子不受这条影响（它们归「低速下载持续就删」管）。填 0 关闭：没上传的种交给「低速下载持续就删」和「免费结束前就删」处理。1-4 分钟会按 5 分钟处理，防止误删短暂没速度的任务。H&amp;R 种子不参与（照旧留着做种，只按 H&amp;R 做种时长回收）；你手动暂停/停止的种也不参与（暂停不是没人拉，恢复做种后重新按窗口算）。
                                </div>
                            </el-form-item>
                            <el-form-item label="免费时间结束前就删">
                                <el-select v-model="form.brush.free_end_delete_minutes">
                                    <el-option :value="0" label="关闭（不提前删）" />
                                    <el-option :value="10" label="提前 10 分钟" />
                                    <el-option :value="20" label="提前 20 分钟" />
                                    <el-option :value="30" label="提前 30 分钟" />
                                </el-select>
                                <div class="field-help">
                                    没下完的种子，在免费期结束前这么多分钟就删掉：免费一过流量开始计入下载量，半截文件继续挂着只会白烧分享率。没写免费截止时间的不动；H&amp;R 种子不参与（照旧留着下完做种）；你手动暂停/停止的种也不参与（暂停着本来就不产生下载量）。
                                </div>
                            </el-form-item>
                            <el-form-item label="添加超时">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.add_timeout_hours"
                                        :min="0" :max="720" :step="1" :precision="1"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">小时</span>
                                </div>
                                <div class="field-help">
                                    加入下载器后「真正在跑」的累计时长超过这么多小时还没下完，就删掉。计时取 qB 的累计活动时长：你在 qB 里手动暂停/停止的时段<b>不计入</b>（暂停多久都不会累计成超时，恢复后接着往上算）；排队、等待中（没连上 peer）的时段是<b>照算</b>的——这正是不下种会超时的原因。用来兜住「速度不为 0 但永远下不完」「反复重连 tracker」的种。你手动暂停/停止的种当前也不会被这条删。填 0 关闭，建议 24-48。
                                </div>
                            </el-form-item>

                            <div class="field-help cfg-note-full">
                                全部填 0 等于关闭条件删种，只保留本卡的「低速上传持续就删」「无上传超时」「低速下载持续就删」「免费结束前删种」几条老逻辑。
                                <br />
                                删种一律是「种子 + 已下载的数据文件」一起删（含未下载完的临时文件），不是只从下载器里摘掉种子。
                                删之前会先向站点重新汇报一次做种数据，再从下载器删除；删完会反查确认种子确实不在了，不确定就重试一次，仍失败会记一条 ERROR 日志。
                            </div>
                        </div>
                    </el-form>
                </el-card>

                <!-- 7. 保护与运行 -->
                <el-card class="cfg-card" shadow="never">
                    <template #header>
                        <div class="cfg-card-head"><strong>保护与运行</strong></div>
                    </template>
                    <el-form label-position="top">
                        <div class="form-grid">
                            <el-form-item label="保护标签 / 分类（不删）">
                                <el-input v-model="form.brush.keep_tags" placeholder="例如 keep,KEEP2,保种" />
                                <div class="field-help">
                                    qB 里带这些<b>标签</b>或属于这些<b>分类</b>的种子，不参与任何自动删种：做种时长、分享率、黑车慢车、低速、添加超时、无上传、免费到期、促销失效、站点已删种清理全部跳过。保种目录、手工留档的种子填这里。逗号分隔，大小写不敏感。
                                    <br />
                                    另外：你在 qB 里<b>手动暂停/停止</b>的种，不管在不在这个名单里，一律不会被自动删除（暂停就是「先留着」，删种会连文件一起删）。
                                </div>
                            </el-form-item>
                            <el-form-item label="删种时间窗">
                                <el-input v-model="form.brush.delete_window" placeholder="留空=全天；例如 8-22" />
                                <div class="field-help">
                                    只在窗内执行条件类删种（做种时长、分享率、保种总量、黑车慢车、低速、添加超时、无上传）。格式同工作时间：<code>8-22</code> 或 <code>20-23,0-6</code>。免费到期、促销失效、站点已删种清理这几条止损规则<b>不受</b>它约束，否则会白烧下载量。
                                </div>
                            </el-form-item>
                            <el-form-item label="qBittorrent 分类名">
                                <el-input v-model="form.brush.qb_category" placeholder="ptbrush" />
                                <div class="field-help">
                                    本工具加入的种子统一打这个分类，删种、统计、同时下载数都只认这个分类。改名前请确认下载器里没有同名分类，改完后老分类的种子不归本工具管。
                                </div>
                            </el-form-item>
                            <el-form-item label="加种失败退避">
                                <div class="cfg-inline">
                                    <el-input-number
                                        v-model="form.brush.fail_backoff_minutes"
                                        :min="0" :max="43200" :step="60"
                                        controls-position="right" class="cfg-num" />
                                    <span class="cfg-unit">分钟</span>
                                </div>
                                <div class="field-help">
                                    某个候选加种失败（取下载链接失败、种子内容下载失败、下载器拒收）后，这么多分钟内不再重试它，避免反复失败反复烧站点下载额度。填 0 表示不限制。
                                </div>
                            </el-form-item>
                            <el-form-item label="新种自动汇报">
                                <div class="cfg-switch">
                                    <el-switch v-model="form.brush.auto_reannounce" />
                                    <span class="cfg-state" :class="{ on: form.brush.auto_reannounce }">{{ form.brush.auto_reannounce ? '启用' : '关闭' }}</span>
                                </div>
                                <div class="number-action-row row-wrap" style="margin-top:6px;">
                                    <span class="row-unit">持续</span>
                                    <el-input-number
                                        v-model="form.brush.reannounce_minutes"
                                        :min="0" :max="60" :step="1"
                                        :disabled="!form.brush.auto_reannounce"
                                        controls-position="right" class="cfg-num-sm" />
                                    <span class="row-unit">分钟，每分钟一次</span>
                                </div>
                                <div class="field-help">
                                    新加进 qB 的种子，tracker 返回的 peer 名单是冷的；前几分钟每分钟汇报一次能更快拿到刚发布那批下游。只对<b>本工具这一轮新加</b>的种子生效，不影响老种。持续 0 分钟等于不汇报。
                                </div>
                            </el-form-item>
                        </div>
                    </el-form>
                </el-card>

                <div class="config-bottom-actions">
                    <el-button :loading="loading" plain @click="load">重新加载</el-button>
                    <el-button type="primary" :loading="saving" :disabled="!loaded" @click="save">保存</el-button>
                </div>
            </template>
        </div>
    `,
});
