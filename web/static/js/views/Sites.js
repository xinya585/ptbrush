import { defineComponent, computed, ref, watch, onMounted, onUnmounted } from 'vue';
import { ElMessage, ElMessageBox } from 'element-plus';
import { api } from '../api.js';
import CookieCloudCard from '../components/CookieCloudCard.js';

const TYPES = [
    { value: 'nexusphp', label: 'NexusPHP', hint: '填站点地址 + 浏览器 Cookie' },
    { value: 'mteam', label: 'M-Team', hint: '用 x-api-key 请求头鉴权' },
];

const STATUS_META = {
    ok: { label: '正常', color: '#22c55e' },
    error: { label: '异常', color: '#ef4444' },
    disabled: { label: '已停用', color: '#94a3b8' },
    unknown: { label: '待抓取', color: '#f59e0b' },
};

/** 从地址推导域名键，和后端 site_domain_of 保持同一套规则 */
function domainOf(url) {
    if (!url) return '';
    let host = '';
    try {
        host = new URL(String(url).includes('://') ? url : 'https://' + url).hostname.toLowerCase();
    } catch (e) {
        return '';
    }
    host = host.replace(/^www\./, '');
    const parts = host.split('.').filter(Boolean);
    if (!parts.length) return '';
    if (parts.length > 3) return parts.join('.');
    return parts.length >= 2 ? parts.slice(-2).join('.') : parts[0];
}

/** 字节 -> 人类可读，和后端 human_bytes 对齐 */
function humanBytes(n) {
    const v = Number(n) || 0;
    if (!v) return '';
    const units = [['PiB', 1024 ** 5], ['TiB', 1024 ** 4], ['GiB', 1024 ** 3], ['MiB', 1024 ** 2], ['KiB', 1024]];
    for (const [unit, size] of units) {
        if (v >= size) return `${(v / size).toFixed(3)} ${unit}`;
    }
    return `${Math.round(v)} B`;
}

function emptySite() {
    return {
        name: '',
        // 名字来源：'' 未标记 / 'library' 跟随站点库 / 'user' 用户自定义
        name_source: '',
        // 站点库里这个站的中文名（取不到为空），编辑弹窗「用库名」用
        library_name: '',
        type: '',
        base_url: '',
        // 上一次因为「选了站点库里某个站」自动填进来的地址；名字再换站时只覆盖这个值，
        // 用户自己手填/手改过的地址一律不动
        auto_url: '',
        // 同 auto_url，记自动选上的解析方式；名字改成库外的站时把它收回去
        auto_type: '',
        rss_url: '',
        cookie: '',
        api_key: '',
        token: '',
        headers: [],
        enabled: true,
        // 保存时是下载器别名；打开弹窗没文件名可用就落到第一个别名
        downloader: '',
        // 该站点专用的保存路径；留空则用所绑定下载器的默认路径
        save_path: '',
        // 本站种子写入 qB 的单种上传限速，单位 MiB/s；留空按默认 100，填 0 才跟随 qB 全局
        upload_limit: 100,
        // 站点优先级：数字越小越优先，候选比下载位多时先挑这个站的种；默认 5
        priority: 5,
        proxy: false,
        public: false,
        // 本站排除关键词：抓种时名字命中任意一个就跳过（逗号或换行分隔）
        filter: '',
        note: '',
        user_agent: '',
        // 超时（秒）：0 = 不限制；未填时后端按 30 秒走，新建表单也用 30 对齐
        timeout: 30,
        // 填了 RSS 地址时，默认用它当种子来源；详情页核对默认打开
        rss_fetch: true,
        rss_detail_check: true,
        // RSS 逐条核对前先用优惠历史筛（默认关）：只给「促销只写在 promotion.php」的站开，
        // 非免费条目不再逐颗开详情页（详情页是最贵的一次请求）
        rss_promo_prefilter: false,
        // 默认 50 条：站点 RSS 默认只给 10 条，新种几分钟就把免费种挤出窗口
        rss_rows: 50,
        // 列表页 + 优惠历史兜底（默认关）：给「促销只在 promotion.php 里」的站补一条通道，
        // RSS 窗口滑出去的免费种靠列表页第一页补回来，代价是每颗一次优惠历史请求
        list_promo_fallback: false,
        list_promo_max: 120,
        // 单站抓种周期（分钟）：0 = 跟随全局（每轮都抓）
        fetch_interval: 0,
        // 列表页抓取页数：只在列表页模式下生效（RSS 模式不看它）；1 = 只抓第一页
        pages: 1,
        limit_seconds: 0,
        limit_interval: 0,
        limit_count: 0,
        // 访问频率模式：'' = 默认（三项都 0 时按 3 秒间隔）；'custom' = 完全按三项，全 0 即不限速
        limit_mode: '',
        // 每日加种配额：本站每 24 小时最多加几个种，0 = 不启用（由用户自己填）
        daily_add_limit: 0,
        // 只用来展示「近 24 小时已加几个」，不参与保存
        daily_add_used: 0,
        // 站点体积上限（GiB）：0 = 不单独限制、跟随刷流配置里的默认值
        site_quota: 0,
        // 体积配额三态：'' = 跟随默认，'custom' = 用上面的数字，'unlimited' = 本站不限
        site_quota_mode: 'default',
        // 只用来展示「下载器里本站已占多少」，不参与保存
        site_used_gb: null,
    };
}

export default defineComponent({
    name: 'Sites',
    components: { CookieCloudCard },
    setup() {
        const sites = ref([]);
        const siteTypes = ref(TYPES);
        // 下载器别名列表：站点绑定哪个 qB 从这里选
        const downloaders = ref([]);
        const loading = ref(false);
        const refreshing = ref(false);
        // 站点配置库（pre-dessert-sites）每周一 04:19 自动同步一次：图标 + 适配变化
        const libReport = ref(null);
        const libLoading = ref(false);
        // 站点库里的「名称 → 域名」清单：新建站点的名称下拉用它，选中就顺手填地址
        const libSites = ref([]);
        const libLoaded = ref(false);
        // 单站刷新按域名列出「正在刷的站」：以前只存一个 key，同时刷两站时
        // 先回来的那个会把 key 清空，另一个站的按钮提前解禁、还能再点一次
        const refreshingKeys = ref([]);
        const saving = ref(false);
        const testing = ref(false);

        const modal = ref(false);
        const draft = ref(null);
        // 解析方式：默认自动推断（有 API Key 原本按 M-Team），也可以手动选 PeerGo 这类新站
        const isApiKeySite = computed(() => !!((draft.value && draft.value.api_key) || '').trim());
        const TYPE_LABELS = { '': '自动（按凭证推断）', nexusphp: 'NexusPHP（Cookie）', mteam: 'M-Team（API Key）', peergo: 'PeerGo（API Key + Cookie）', gazelle: 'Gazelle（音乐站，Cookie）', rss: 'RSS 订阅' };
        const typeLabel = computed(() => TYPE_LABELS[(draft.value && draft.value.type) || ''] || '自动（按凭证推断）');
        const oldDomain = ref('');
        const apiTab = ref('cookie');
        const limitPanel = ref(false);
        const pmIconFail = ref(false);
        // 弹窗里每条说明默认只露两行，需要时统一展开（记忆在本地，和刷流配置页一致）
        const helpOpen = ref((localStorage.getItem('ptbrush_site_help') || '') === '1');
        // 打开弹窗时按本地记忆恢复展开状态：以前这里每次强制收起，
        // 用户点过「展开说明」、下次进弹窗又被收起来，localStorage 写了却没人读，等于白记
        function restoreHelpPref() {
            try {
                helpOpen.value = (localStorage.getItem('ptbrush_site_help') || '') === '1';
            } catch (e) {
                helpOpen.value = false;
            }
        }
        function toggleHelp() {
            helpOpen.value = !helpOpen.value;
            localStorage.setItem('ptbrush_site_help', helpOpen.value ? '1' : '0');
        }
        // 「填了 RSS 之后怎么跑」那一整块默认收起：有 RSS 的站点每次打开弹窗都被它推下去
        const rssNoteOpen = ref(false);

        const keyword = ref('');
        const statusFilter = ref('all');
        const sortKey = ref('name');
        const menuKey = ref('');
        const proxyBusy = ref('');

        const sortedSites = computed(() => {
            let arr = sites.value.slice();
            const kw = keyword.value.trim().toLowerCase();
            if (kw) {
                arr = arr.filter(s => (s.name || '').toLowerCase().includes(kw) || (s.domain || '').toLowerCase().includes(kw));
            }
            if (statusFilter.value !== 'all') {
                arr = arr.filter(s => s.status === statusFilter.value);
            }
            // 只保留两种排序：中文名称（中文排序规则，等同拼音序）、上传量
            const byName = (a, b) => String(a.name || '').localeCompare(String(b.name || ''), 'zh-Hans-CN');
            if (sortKey.value === 'upload') arr.sort((a, b) => (b.uploaded_bytes || 0) - (a.uploaded_bytes || 0) || byName(a, b));
            else arr.sort(byName);
            return arr;
        });

        const libChanged = computed(() => ((libReport.value && libReport.value.adapters_changed) || []).length);
        const libText = computed(() => {
            const r = libReport.value;
            if (!r) return '';
            const icons = r.icons || {};
            const total = (icons.filled || []).length + (icons.updated || []).length + (icons.same || 0);
            const stamp = String(r.time || '').slice(5, 16);
            if (!r.ok) return `站点库同步失败（${stamp}）：${String(r.message || '').slice(0, 40)}`;
            // 上游没变：这次根本没下载解压，别显示「图标 0 张」误导成丢图了
            if (r.skipped) return `站点库无变化 ${stamp} ｜ 已跳过下载`;
            let text = `站点库已同步 ${stamp} ｜ 图标 ${total} 张`;
            // 上次没抓到图的站按 1/3/7 天退避，这里给个明确的「还在等」
            const retryN = Object.keys(r.icon_retry || {}).length;
            if (retryN) text += ` ｜ 待重试 ${retryN} 个`;
            const renamed = (r.names_updated || []).length;
            if (renamed) text += ` ｜ 站名跟随库 ${renamed} 个`;
            if (libChanged.value) text += ` ｜ 适配变化 ${libChanged.value} 个，去日志看`;
            return text;
        });

        const counts = computed(() => {
            const total = sites.value.length;
            const ok = sites.value.filter(s => s.status === 'ok').length;
            const bad = sites.value.filter(s => s.status === 'error').length;
            return { total, ok, bad };
        });

        // 进度条分母：所有站点里最大的上传量（上传/下载共用一个分母，量级更直观）
        const maxUp = computed(() => Math.max(0, ...sites.value.map(s => Number(s.uploaded_bytes) || 0)));
        const maxDown = computed(() => Math.max(0, ...sites.value.map(s => Number(s.downloaded_bytes) || 0)));

        function pct(value, base) {
            const v = Number(value) || 0;
            if (!v || !base) return 0;
            return Math.max(3, Math.min(100, (v / base) * 100));
        }

        function barStyle(dir, value) {
            // 上传/下载共用一个分母（见上面 maxUp 的注释），dir 只决定颜色
            const base = maxUp.value || maxDown.value;
            const p = pct(value, base);
            const color = dir === 'up' ? '#1f6feb' : '#f5a623';
            return { background: `linear-gradient(to right, ${color} 0%, ${color} ${p}%, #f0f2f5 ${p}%, #f0f2f5 100%)` };
        }

        function statusMeta(site) {
            return STATUS_META[site.status] || STATUS_META.unknown;
        }

        function statusTitle(site) {
            if (site.status === 'disabled') return '已停用，不抓种也不刷流';
            if (site.status === 'ok') return `站点数据正常${site.updated_at ? '（' + site.updated_at + '）' : ''}`;
            if (site.status === 'error') return site.message || '抓取失败';
            return '还没有抓到账号数据，点「刷新」试一下';
        }

        function upText(site) {
            return site.uploaded || '—';
        }
        function downText(site) {
            return site.downloaded || '—';
        }
        function ratioText(site) {
            return site.ratio || '—';
        }
        function seedingText(site) {
            return site.seeding ? `${site.seeding}` : '0';
        }
        function initialOf(site) {
            return String(site.name || '?').trim().slice(0, 2).toUpperCase();
        }
        function iconBroken(site) {
            site._iconBroken = true;
        }
        function browse(site) {
            const url = site.base_url || site.rss_url;
            if (!url) {
                ElMessage.warning('这个站点没有填地址，无法打开');
                return;
            }
            window.open(url, '_blank');
        }

        function apiPath(key) {
            return `/api/sites/${encodeURIComponent(key)}`;
        }

        async function load() {
            loading.value = true;
            try {
                const data = await api.get('/api/sites');
                sites.value = data.sites || [];
            } catch (e) {
                ElMessage.error(e.message || '读取站点失败');
            } finally {
                loading.value = false;
            }
        }

        // 下载器别名：拿不到就只剩「主下载器」一个选项，不影响站点保存
        async function loadDownloaders() {
            try {
                const data = await api.get('/api/downloaders');
                downloaders.value = (data && data.downloaders) || [];
            } catch (e) {
                downloaders.value = [];
            }
        }

        async function loadSupport() {
            try {
                const data = await api.get('/api/sites/support');
                if (data.types && data.types.length) siteTypes.value = data.types;
            } catch (e) {
                /* 类型元数据拿不到就用内置的三种，不影响主流程 */
            }
        }

        // 全量刷新：走批量接口，抓完再拉一次列表（快照都写进库了）
        // mode: 'manual' 手动点按钮 / 'hour' 整点自动刷 / 'silent' 进页面补刷（不弹提示）
        async function refreshAll(mode) {
            refreshing.value = true;
            try {
                await api.get('/api/sites/overview?refresh=1');
                await load();
                markHourRefreshed();
                if (mode === 'hour') ElMessage.success('整点自动刷新：站点数据已更新');
                else if (!mode) ElMessage.success('站点数据已刷新');
            } catch (e) {
                ElMessage.error(e.message || '刷新失败');
            } finally {
                refreshing.value = false;
            }
        }

        // 整点刷新：页面开着就每到 xx:00:05 强制拉一遍全部站点（?refresh=1 会绕过缓存）
        function hourStartOf(ts) {
            return Math.floor(ts / 3600000) * 3600000;
        }

        // localStorage 在隐私模式/禁用存储时会抛错，这里包一层，坏了只影响补刷不影响页面
        const HOUR_KEY = 'ptbrush.sites.lastForceRefresh';
        function markHourRefreshed() {
            try { localStorage.setItem(HOUR_KEY, String(Date.now())); } catch (e) {}
        }
        function lastRefreshAt() {
            try { return Number(localStorage.getItem(HOUR_KEY) || 0) || 0; } catch (e) { return 0; }
        }

        let hourTimer = null;
        function scheduleHourlyRefresh() {
            if (hourTimer) clearTimeout(hourTimer);
            const now = new Date();
            const next = new Date(now.getTime());
            next.setHours(now.getHours() + 1, 0, 0, 0);
            // 留 5 秒缓冲，避免和整点的其它定时任务（刷流/删种巡检）撞在同一个瞬间
            const delay = Math.max(1000, next.getTime() - now.getTime() + 5000);
            hourTimer = setTimeout(async () => {
                hourTimer = null;
                if (!refreshing.value) await refreshAll('hour');
                scheduleHourlyRefresh();
            }, delay);
        }

        // 站点配置库：读上次同步结果；手动「立即更新」走同一个后台函数（约 3–16 秒）
        async function loadLib() {
            try {
                const data = await api.get('/api/sites/predessert');
                libReport.value = (data && data.report) || null;
            } catch (e) {
                libReport.value = null;
            }
        }

        async function syncLib() {
            if (libLoading.value) return;
            libLoading.value = true;
            try {
                await api.post('/api/sites/predessert/sync', {});
                await loadLib();
                await load();
                if (libChanged.value) ElMessage.warning(`站点库已更新：${libChanged.value} 个站点的解析规则有变化，具体看日志`);
                else ElMessage.success('站点库已更新：图标已同步，解析规则无变化');
            } catch (e) {
                ElMessage.error(e.message || '站点库更新失败');
            } finally {
                libLoading.value = false;
            }
        }

        // 进页面/切回标签页时，如果本小时还没强制刷过就补刷一次（浏览器把后台定时器节流了也能兜住）
        async function catchUpHourly() {
            const last = lastRefreshAt();
            if (last >= hourStartOf(Date.now())) return;
            if (refreshing.value) return;
            await refreshAll('silent');
        }

        // 标签页被挂起时定时器会被浏览器节流，回来时对一下时间，错过整点就补刷一次
        function onVisibility() {
            if (document.visibilityState !== 'visible') return;
            scheduleHourlyRefresh();
            catchUpHourly();
        }

        // 单站刷新：只打这一个站，不影响其它站
        async function refreshOne(site) {
            const key = site.domain || site.name;
            if (!key || refreshingKeys.value.includes(key)) return;
            refreshingKeys.value = refreshingKeys.value.concat([key]);
            try {
                const res = await api.post(`${apiPath(site.domain)}/refresh`, {});
                if (res && res.site) {
                    const idx = sites.value.findIndex(s => s.domain === site.domain);
                    if (idx >= 0) sites.value[idx] = res.site;
                    if (res.site.status === 'ok') ElMessage.success(`${res.site.name} 数据已更新`);
                    else ElMessage.warning(`${res.site.name}：${res.site.message || '抓取失败'}`);
                }
            } catch (e) {
                ElMessage.error(e.message || '刷新失败');
            } finally {
                refreshingKeys.value = refreshingKeys.value.filter(k => k !== key);
            }
        }

        // 卡片代理按钮：只切换开关，不触发整站刷新
        async function toggleProxy(site) {
            if (proxyBusy.value) return;
            const key = site.domain || site.name;
            const next = !site.proxy;
            proxyBusy.value = key;
            try {
                const res = await api.post(`${apiPath(key)}/proxy`, { proxy: next });
                if (res && res.ok) {
                    site.proxy = !!res.proxy;
                    ElMessage.success(`${site.name} ${res.proxy ? '已开启' : '已关闭'}系统代理`);
                } else {
                    ElMessage.warning((res && res.message) || '代理开关保存失败');
                }
            } catch (e) {
                ElMessage.error(e.message || '代理开关保存失败');
            } finally {
                proxyBusy.value = '';
            }
        }

        function openEdit(site) {
            menuKey.value = '';
            oldDomain.value = site.domain || '';
            // 铺数据那次 watch 不算改名（见 libOpenName 注释）
            libOpenName.value = String(site.name || '');
            libTouched.value = false;
            // 站点库上次没拉到（页面刚起来时后端还没就绪等）就趁这次再拉一次
            loadLibSites();
            pmIconFail.value = false;
            rssNoteOpen.value = false;
            // 上一次的凭据报错不跨站点残留；说明展开状态按本地记忆恢复
            restoreHelpPref();
            secretError.value = '';
            secretState.value = 'idle';
            const aliases = downloaders.value.map(d => d.alias);
            const bound = (site.downloader || '').trim();
            draft.value = {
                ...emptySite(),
                ...JSON.parse(JSON.stringify(site)),
                rss_url: site.rss_url || '',
                user_agent: site.user_agent || '',
                // 没绑过、或存的别名已不存在（改名/删除）时，落到第一个别名
                downloader: aliases.length ? (aliases.includes(bound) ? bound : aliases[0]) : bound,
                // 每日加种配额与「近 24 小时已加」都要按数字处理，旧接口没回传时落到 0
                daily_add_limit: Math.max(0, Number(site.daily_add_limit) || 0),
                daily_add_used: Math.max(0, Number(site.daily_add_used) || 0),
                // 站点体积上限：三态；只有「老接口/老配置连模式都没给」时才按数字推断，
                // 后端明确给出 default 时以模式为准（数字可能只是切回跟随默认后残留的旧值）
                site_quota: Math.max(0, Number(site.site_quota) || 0),
                site_quota_mode: site.site_quota_mode === 'unlimited' || site.site_quota_mode === 'custom'
                    || site.site_quota_mode === 'default'
                    ? site.site_quota_mode
                    : (Number(site.site_quota) > 0 ? 'custom' : 'default'),
                site_used_gb: site.site_used_gb === null || site.site_used_gb === undefined
                    ? null : Math.max(0, Number(site.site_used_gb) || 0),
                // 列表页兜底：后端未配置时回 0，界面上要看到默认的 120 而不是空框
                list_promo_fallback: !!site.list_promo_fallback,
                list_promo_max: Math.max(0, Number(site.list_promo_max) || 0) || 120,
            };
            apiTab.value = site.has_api_key && !site.has_cookie ? 'api' : 'cookie';
            // 访问频率：只有显式 custom，或老配置里确实填过数，才算「开着」。
            // 老配置里三项都是 0 但 request_interval 有值（默认 3 秒）的站，实际在按那个间隔限速，
            // 这里把它显示出来，避免界面看着是关着、保存一次却把间隔悄悄改掉。
            const hasLimit = !!(Number(site.limit_seconds) || Number(site.limit_interval) || Number(site.limit_count));
            const legacyGap = Number(site.request_interval) || 0;
            if (site.limit_mode === 'custom' || hasLimit) {
                draft.value.limit_mode = 'custom';
            } else if (legacyGap > 0) {
                draft.value.limit_mode = 'custom';
                draft.value.limit_seconds = legacyGap;
            } else {
                draft.value.limit_mode = '';
            }
            limitPanel.value = draft.value.limit_mode === 'custom';
            modal.value = true;
            // 存过凭据才有必要取明文；新站/没存过就保持空，直接填就行
            if (site.has_cookie || site.has_api_key || site.has_token) {
                loadSecret(site);
            }
        }

        function openNew() {
            menuKey.value = '';
            oldDomain.value = '';
            // 新站点名初始为空，铺数据那次 watch 同样不算用户输入
            libOpenName.value = '';
            libTouched.value = false;
            loadLibSites();
            pmIconFail.value = false;
            draft.value = {
                ...emptySite(),
                downloader: downloaders.value[0] ? downloaders.value[0].alias : '',
            };
            apiTab.value = 'cookie';
            limitPanel.value = false;
            rssNoteOpen.value = false;
            restoreHelpPref();
            secretError.value = '';
            secretState.value = 'idle';
            modal.value = true;
        }

        function closeModal() {
            modal.value = false;
            draft.value = null;
            oldDomain.value = '';
        }

        function toggleMenu(site) {
            menuKey.value = menuKey.value === site.domain ? '' : site.domain;
        }

        function headerValue(key) {
            const h = ((draft.value && draft.value.headers) || []).find(x => (x.key || '').toLowerCase() === key.toLowerCase());
            return h ? h.value || '' : '';
        }

        function setHeaderValue(key, value) {
            if (!draft.value) return;
            const list = (draft.value.headers || []).map(h => ({ ...h }));
            const idx = list.findIndex(h => (h.key || '').toLowerCase() === key.toLowerCase());
            if (value) {
                if (idx >= 0) list[idx].value = value;
                else list.push({ key, value });
            } else if (idx >= 0) {
                list.splice(idx, 1);
            }
            draft.value.headers = list;
        }

        // 当前选中下载器的默认保存路径，用来给站点弹窗做占位提示
        const currentDownloaderDefaultPath = computed(() => {
            const alias = ((draft.value && draft.value.downloader) || '').trim();
            const found = (downloaders.value || []).find(d => (d.alias || '') === alias);
            return (found && found.save_path) || '';
        });
        const savePathPlaceholder = computed(() => {
            const fallback = currentDownloaderDefaultPath.value;
            return fallback ? `留空则用下载器默认：${fallback}` : '留空则用下载器的默认保存路径';
        });

        function shortHost(url) {
            return String(url || '')
                .replace(/^https?:\/\//, '')
                .replace(/\/$/, '')
                .split('/')[0];
        }

        function secretPlaceholder(value, fallback, saved) {
            // 明文不再随列表接口下发：有存过就提示点「查看」加载，没存过才是粘贴提示
            if (!((value || '').trim()) && saved) return '已保存；点「查看」加载明文后再改';
            return fallback;
        }

        // 凭据按需取：列表接口只给「有没有」，编辑框打开（或点「查看」）时才拿明文
        const secretBusy = ref(false);
        const secretError = ref('');
        // 明文的加载状态：idle 没存过凭据 / loading / ok 已拿到明文 / failed 没取到。
        // 只有 ok 时「输入框空着」才等于「用户要清空」；否则提交 *** 让后端沿用原值，
        // 免得一次保存把加载失败的站点登录态抹掉（见 buildPayload）。
        const secretState = ref('idle');
        // 请求序号：连续打开两个站时，先发的请求晚回来不能写进后开的那个站
        // （否则会出现 A 站的 Cookie 被填进 B 站编辑框、一保存就把 B 站凭据改掉）
        let secretSeq = 0;

        async function loadSecret(site, force) {
            const key = (site && (site.domain || site.name)) || '';
            if (!key || !draft.value) return;
            const seq = ++secretSeq;
            secretBusy.value = true;
            secretError.value = '';
            secretState.value = 'loading';
            try {
                const res = await api.get(`/api/sites/${encodeURIComponent(key)}/secret`);
                const d = draft.value;
                if (seq !== secretSeq || !d) return;
                // 打开弹窗是后台悄悄加载：用户已经开始输入时不要覆盖；
                // 点「查看」是显式要看，按服务端值刷一遍
                if (force || !(d.cookie || '').trim()) d.cookie = (res && res.cookie) || '';
                if (force || !(d.api_key || '').trim()) d.api_key = (res && res.api_key) || '';
                if (force || !(d.token || '').trim()) d.token = (res && res.token) || '';
                if (Array.isArray(res && res.headers)) {
                    const loaded = res.headers.map(h => ({ key: (h && h.key) || '', value: (h && h.value) || '' }));
                    if (force || !(d.headers || []).length) d.headers = loaded;
                }
                secretState.value = 'ok';
            } catch (e) {
                if (seq !== secretSeq) return;
                secretState.value = 'failed';
                secretError.value = e.message || '凭据加载失败，可以点「查看」重试';
            } finally {
                if (seq === secretSeq) secretBusy.value = false;
            }
        }

        function resolveType(d) {
            const explicit = ((d && d.type) || '').trim().toLowerCase();
            if (explicit && ['nexusphp', 'mteam', 'peergo', 'rss', 'gazelle'].includes(explicit)) return explicit;
            const apiKey = ((d && d.api_key) || '').trim();
            if (apiKey) return 'mteam';
            const baseUrl = ((d && d.base_url) || '').trim();
            if (!baseUrl && ((d && d.rss_url) || '').trim()) return 'rss';
            return 'nexusphp';
        }

        function buildPayload() {
            const d = draft.value || {};
            const rssUrl = (d.rss_url || '').trim();
            // 优先级留空才回默认 5；填 0 是合法值（最高优先级），不能被当成「没填」
            const priorityRaw = d.priority === '' || d.priority === null || d.priority === undefined ? 5 : Number(d.priority);
            // 凭据（Cookie / API Key / Token）：列表接口不下发明文，靠 /secret 按需取。
            // 明文还没取到（没加载完或加载失败）时输入框是空的，这时空值不能当成
            // 「用户要清空」——提交 *** 让后端沿用原值，否则一次保存就把站点登录态抹掉。
            // 只有明文确实加载成功（secretState==='ok'），空输入框才代表清空。
            const secretReady = secretState.value === 'ok';
            const keepSaved = (has, value) => !secretReady && has === true && !String(value || '').trim();
            return {
                old_domain: oldDomain.value,
                name: (d.name || '').trim(),
                // 名字来源：手动改过名字 → user（库更新不覆盖）；点「用库名」→ library（跟着库走）
                name_source: d.name_source || '',
                type: resolveType(d),
                base_url: (d.base_url || '').trim(),
                enabled: d.enabled !== false,
                downloader: (d.downloader || '').trim(),
                save_path: (d.save_path || '').trim(),
                // 上传限速：单位 MiB/s，0 = 不限速，留空按默认 100
                upload_limit: (d.upload_limit === '' || d.upload_limit === null || d.upload_limit === undefined) ? 100 : Number(d.upload_limit),
                // 站点优先级：0-999，数字小的先挑。
                // 注意别写成 Number(d.priority) || 5：0 是合法值（最高优先级），
                // 会被 || 当成假值悄悄改成 5，用户设了 P0 保存后变 P5。
                priority: Math.max(0, Math.min(999, Math.round(Number.isFinite(priorityRaw) ? priorityRaw : 5))),
                cookie: keepSaved(d.has_cookie, d.cookie) ? '***' : (d.cookie || ''),
                api_key: keepSaved(d.has_api_key, d.api_key) ? '***' : (d.api_key || ''),
                // proxy 是站点开关：打开后走常规设置里的全局代理
                proxy: !!d.proxy,
                token: keepSaved(d.has_token, d.token) ? '***' : (d.token || ''),
                // public 已从界面下线，不上报，保存时沿用配置文件里的原值
                // 本站排除关键词：抓种阶段按种子名命中即跳过（只对本站生效）
                filter: (d.filter || '').trim(),
                note: d.note || '',
                // 访问频率限流：开着就是 custom（三项照填，全 0 = 不限速）；
                // 关着写 0 并清掉 custom，回到「默认 3 秒间隔」的老语义，避免保存一次就把节流弄没
                limit_mode: limitPanel.value ? 'custom' : '',
                limit_seconds: limitPanel.value ? (Number(d.limit_seconds) || 0) : 0,
                limit_interval: limitPanel.value ? (Number(d.limit_interval) || 0) : 0,
                limit_count: limitPanel.value ? (Number(d.limit_count) || 0) : 0,
                // 每日加种配额：0 = 不启用，正数由用户自己填
                daily_add_limit: Math.max(0, Number(d.daily_add_limit) || 0),
                // 站点体积上限：三态，只有「自定义」才带数字，其余一律 0（不写 site_quota）
                site_quota_mode: d.site_quota_mode === 'custom' || d.site_quota_mode === 'unlimited' ? d.site_quota_mode : '',
                site_quota: d.site_quota_mode === 'custom' ? Math.max(0, Number(d.site_quota) || 0) : 0,
                headers: (d.headers || []).map(h => ({ key: h.key, value: h.value || '' })),
                options: {
                    rss_url: rssUrl,
                    // 填了 RSS 就用它抓种；详情页核对默认开（cookie 才有用武之地）
                    rss_fetch: rssUrl ? !!d.rss_fetch : false,
                    rss_detail_check: !!d.rss_detail_check,
                    // 预筛只对「优惠历史可信」的站开；没开就照旧逐条开详情页
                    rss_promo_prefilter: rssUrl ? !!d.rss_promo_prefilter : false,
                    rss_rows: Number(d.rss_rows) || 50,
                    // 列表页 + 优惠历史兜底：只有 RSS 站点才带上，默认关
                    list_promo_fallback: rssUrl ? !!d.list_promo_fallback : false,
                    list_promo_max: Math.max(0, Math.round(Number(d.list_promo_max) || 0)) || 120,
                    // 单站抓种周期：0 = 每个抓种周期都抓
                    fetch_interval: Number(d.fetch_interval) || 0,
                    // 列表页抓取页数：1 = 只抓第一页（适配器里再 max(1) 兜一次底）
                    pages: Math.max(1, Math.round(Number(d.pages) || 1)),
                    user_agent: d.user_agent || '',
                    // 超时：清空输入框要回落到默认 30 秒，不能变成 0（= 不限制）。
                    // 以前写 Number(d.timeout) || 0，空框/非数字一律变 0，请求一旦挂住就再没有超时，
                    // 整轮抓种被拖死；要「不限制」得明确填 0。
                    timeout: (d.timeout === '' || d.timeout === null || d.timeout === undefined
                        || !Number.isFinite(Number(d.timeout)))
                        ? 30
                        : Math.max(0, Math.round(Number(d.timeout) || 0)),
                },
            };
        }

        // 「用库名」：把名字换回站点库里的中文名，并把来源标成 library，
        // 之后库里改名会自动跟着变（手动改过名字则来源是 user，库更新不覆盖）
        function useLibName() {
            const d = draft.value;
            if (!d || !d.library_name) return;
            d.name = d.library_name;
            d.name_source = 'library';
        }

        // ---- 站点名称下拉：站点库里的「名字 ↔ 域名」，选中就把地址与解析方式填上 ----
        // 站点库由 pre-dessert-sites 每周同步，接口只给名称/域名/备用域名/解析方式，
        // 没有收录的站（新兴站、私站）照旧手打名字，下拉允许自由输入。
        function loadLibSites() {
            if (libLoaded.value) return;
            api.get('/api/sites/library').then((res) => {
                const list = Array.isArray(res && res.sites) ? res.sites.slice() : [];
                // 接口按编码序返回，中文会乱；这里按中文排序规则（等同拼音序）重排一次
                list.sort((a, b) => String(a.name || '').localeCompare(String(b.name || ''), 'zh-Hans-CN'));
                libSites.value = list;
                libLoaded.value = true;
            }).catch(() => {
                // 站点库没同步成功 / 接口异常时不卡住新建流程：下拉退化成纯输入。
                // 这里不能置 libLoaded：一旦置了，整页生命周期内再也不重试，
                // 后面真修好了库也得刷新页面才有下拉；留成 false，下次打开弹窗再试一次。
                libSites.value = [];
            });
        }

        // 上一次处理过的站点名（用来判断「换站」时地址该不该跟着改）
        const libLastName = ref('');
        // 弹窗刚打开时的那次 name 变化只是「把已有站点铺进去」，
        // 不能当成用户改名：否则打开编辑、什么都不动直接保存，
        // 会把用户自定义的名字来源悄悄翻成「跟随站点库」，以后库里改名就把他的站改了。
        // 用「打开时的站名 + 是否已经发生过用户改名」判断，而不是一次性开关：
        // 新建弹窗里初值就是空串，watch 可能一次都不触发（上一份 draft 也是空），
        // 用一次性开关会把用户随后选中的第一个站当成「铺数据」白白吞掉。
        const libOpenName = ref('');
        const libTouched = ref(false);
        const libByName = computed(() => {
            const map = new Map();
            (libSites.value || []).forEach((item) => {
                const key = String(item.name || '').trim().toLowerCase();
                if (key && !map.has(key)) map.set(key, item);
            });
            return map;
        });

        function libHit(name) {
            const key = String(name || '').trim().toLowerCase();
            return key ? (libByName.value.get(key) || null) : null;
        }

        function libUrlOf(entry) {
            const domain = String((entry && entry.domain) || '').trim().toLowerCase();
            return domain ? `https://${domain}` : '';
        }

        // 只覆盖「空着的」或「上一次自动填进来的」地址：用户手填/手改过的地址不碰，
        // 免得选个站把人家已配置的地址冲掉
        function applyLibEntry(entry, prevEntry) {
            const d = draft.value;
            if (!d || !entry) return;
            const url = libUrlOf(entry);
            const cur = String(d.base_url || '').trim();
            // 编辑已有站点时，存下来的地址可能正好等于它原来那个站的库内域名，
            // 这种也算「跟库走」，换站才能跟着改地址
            const prevUrl = libUrlOf(prevEntry);
            const followable = !cur || cur === d.auto_url || (!!prevUrl && cur === prevUrl);
            if (url && followable) {
                d.base_url = url;
                d.auto_url = url;
            }
            // 解析方式只在「自动推断」时才替用户选，手选过的不动
            if (!String(d.type || '').trim() && entry.type) {
                d.type = entry.type;
                d.auto_type = entry.type;
            }
            if (entry.name) d.library_name = entry.name;
        }

        // 名字从库里的站改成库外的名字（新站/私站/自己加后缀）：把自动填进来的地址与解析方式收回去，
        // 否则会带着上一个站的域名保存，测种/刷流一路报 Cookie 失效
        function dropAutoEntry() {
            const d = draft.value;
            if (!d) return;
            const cur = String(d.base_url || '').trim();
            if (d.auto_url && cur === d.auto_url) {
                d.base_url = '';
                d.auto_url = '';
            }
            if (d.auto_type && String(d.type || '') === d.auto_type) d.type = '';
            d.auto_type = '';
            d.library_name = '';
        }

        watch(() => (draft.value ? draft.value.name : ''), (name) => {
            const d = draft.value;
            if (!d) return;
            const prevEntry = libHit(libLastName.value);
            libLastName.value = name;
            if (!libTouched.value && name === libOpenName.value) {
                // 弹窗打开时铺数据的那一次：只记名字，不改来源、不动地址
                libTouched.value = true;
                return;
            }
            libTouched.value = true;
            const entry = libHit(name);
            if (entry) {
                // 名字与库里的中文名完全一致 → 跟随站点库（库里改名会自动跟上）
                d.name_source = String(name || '').trim() === String(entry.name || '') ? 'library' : 'user';
                applyLibEntry(entry, prevEntry);
            } else if (String(name || '').trim()) {
                d.name_source = 'user';
                dropAutoEntry();
            }
        });

        function validate() {
            const d = draft.value || {};
            const name = (d.name || '').trim();
            if (!name) {
                ElMessage.warning('站点名称不能为空');
                return false;
            }
            const type = resolveType(d);
            if (type === 'nexusphp' && !(d.base_url || '').trim()) {
                ElMessage.warning('NexusPHP 站必须填域名');
                return false;
            }
            if (type === 'rss' && !(d.rss_url || '').trim()) {
                ElMessage.warning('RSS 站必须填 RSS 地址');
                return false;
            }
            // PeerGo 必须有 API Key，但「已存过 Key、这次没取到明文」不能算没填：
            // 列表接口不下发明文，loadSecret 还没回来或失败时输入框本来就是空的，
            // 这时保存会提交 *** 沿用原值；按空值拦下来，老站连改个名字都存不下去。
            const apiKeyTyped = !!(d.api_key || '').trim();
            const apiKeyKeptSaved = d.has_api_key === true && secretState.value !== 'ok';
            if (type === 'peergo' && !apiKeyTyped && !apiKeyKeptSaved) {
                ElMessage.warning('PeerGo 站需要 API Key（读账号和种子列表），Cookie 用于下载种子');
                return false;
            }
            if (d.base_url && !domainOf(d.base_url)) {
                ElMessage.warning('域名格式不对，示例：https://pt.example.com');
                return false;
            }
            return true;
        }

        async function saveDraft() {
            if (!validate()) return;
            saving.value = true;
            try {
                const payload = buildPayload();
                let res;
                if (oldDomain.value) {
                    res = await api.put('/api/sites', payload);
                } else {
                    delete payload.old_domain;
                    res = await api.post('/api/sites', payload);
                }
                if (res && res.site) {
                    const idx = sites.value.findIndex(s => s.domain === (oldDomain.value || res.site.domain));
                    if (idx >= 0) sites.value[idx] = res.site;
                    else sites.value.push(res.site);
                }
                ElMessage.success(oldDomain.value ? '站点已保存' : `已新增站点「${payload.name}」`);
                closeModal();
                await load();
            } catch (e) {
                ElMessage.error(e.message || '保存失败');
            } finally {
                saving.value = false;
            }
        }

        async function testDraft() {
            if (!draft.value) return;
            testing.value = true;
            try {
                const res = await api.post('/api/sites/test', buildPayload());
                const r = (res && res.result) || {};
                if (res && res.ok) {
                    ElMessage.success(`连接正常：${r.username || '已登录'}，上传 ${r.uploaded || '—'}，下载 ${r.downloaded || '—'}`);
                } else {
                    ElMessage.error(r.message || '测试失败');
                }
            } catch (e) {
                ElMessage.error(e.message || '请求失败');
            } finally {
                testing.value = false;
            }
        }

        // 批量删除：一次删全部 / 只删最近一次刷新失败的站点
        const bulkDeleting = ref('');

        function escHtml(text) {
            return String(text == null ? '' : text)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;');
        }

        async function bulkDelete(mode) {
            const list = mode === 'all'
                ? sites.value.slice()
                : sites.value.filter(s => s.status === 'error');
            if (!list.length) {
                ElMessage.info(mode === 'all' ? '当前没有站点' : '没有刷新失败的站点');
                return;
            }
            const names = list.map(s => s.name || s.domain).join('、');
            const title = mode === 'all' ? '删除全部站点' : '删除无效站点';
            const tip = mode === 'all'
                ? `<div>将删除全部 <b>${list.length}</b> 个站点：</div>
                   <div style="margin-top:6px;color:#606266;">${escHtml(names)}</div>
                   <div style="margin-top:10px;color:#909399;font-size:12px;">站点配置、Cookie / API Key、参与刷流的引用一并清除；已下载的种子和历史统计保留。此操作不可撤销。</div>`
                : `<div>将删除最近一次刷新失败的 <b>${list.length}</b> 个站点：</div>
                   <div style="margin-top:6px;color:#606266;">${escHtml(names)}</div>
                   <div style="margin-top:10px;color:#909399;font-size:12px;">Cookie / API Key 与刷流引用一并清除；已下载的种子和历史统计保留。从没抓取过的站点不算无效，会保留。</div>`;
            try {
                await ElMessageBox.confirm(tip, title, {
                    type: 'warning',
                    dangerouslyUseHTMLString: true,
                    confirmButtonText: mode === 'all' ? '全部删除' : '删除',
                    cancelButtonText: '取消',
                });
            } catch (e) {
                return;
            }
            bulkDeleting.value = mode;
            try {
                const res = await api.post('/api/sites/bulk-delete', { mode });
                if (!res || res.ok === false) {
                    ElMessage.warning((res && res.message) || '没有删除任何站点');
                } else if (res.note) {
                    // 删掉的正好是「参与刷流」名单里最后几个站时，后端会把名单改成
                    // 「一个都不参与」（否则空名单等于全站参与），原因必须说出来
                    ElMessage.warning(res.note);
                } else {
                    ElMessage.success(res.message || `已删除 ${list.length} 个站点`);
                }
                if (res && res.skipped_unknown) {
                    ElMessage.info(`另有 ${res.skipped_unknown} 个站点还没抓取过数据，未计入无效`);
                }
                await load();
            } catch (e) {
                ElMessage.error(e.message || '批量删除失败');
            } finally {
                bulkDeleting.value = '';
            }
        }

        function removeInvalid() {
            return bulkDelete('invalid');
        }

        function removeAll() {
            return bulkDelete('all');
        }

        // 顶部「更多」下拉：低频/危险操作收进去，免得一排红按钮抢视线
        function onMore(cmd) {
            if (cmd === 'qbsync') return openQbSync();
            if (cmd === 'del-invalid') return removeInvalid();
            if (cmd === 'del-all') return removeAll();
            return undefined;
        }

        async function removeSite(site) {
            menuKey.value = '';
            try {
                await ElMessageBox.confirm(
                    `删除站点「${site.name || site.domain}」？已下载的种子不会被清理，Cookie 会一起删掉。`,
                    '删除站点',
                    { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
                );
            } catch (e) {
                return;
            }
            try {
                const res = await api.delete(apiPath(site.domain || site.name));
                // 只在本地摘卡片是不够的：后端删站时的键可能是「显式 domain」，也可能是从
                // base_url / rss_url 推出来的域名，甚至退回站点名。没配域名的站按 domain 比
                // 永远不相等，卡片会留在页面上、点进去又报 404。这里用后端回的 removed
                // （名字 + 实际键）比对，最后再拉一次列表兜住所有边角情况。
                const gone = (res && res.removed) || {};
                const goneKey = String(gone.domain || '');
                const goneName = String(gone.name || '');
                sites.value = sites.value.filter(s => {
                    if (goneKey && s.domain === goneKey) return false;
                    if (goneName && (s.name || '') === goneName) return false;
                    return !(s.domain === site.domain && (site.domain || '') !== '');
                });
                // 删掉的正好是「参与刷流」名单里最后一个站时，后端会把名单改成
                // 「一个都不参与」（否则空名单等于全站参与），这里必须把原因说出来
                if (res && res.note) ElMessage.warning(res.note);
                else ElMessage.success(`已删除站点「${site.name}」`);
                await load();
            } catch (e) {
                ElMessage.error(e.message || '删除失败');
            }
        }

        // 点页面其它地方收起卡片「更多」菜单；命名函数，卸载时能摘掉监听
        // （以前用匿名箭头函数，每次进页面都挂一个新的、离开也不摘，切几次页就越积越多）
        function closeMenuOnOutside() {
            menuKey.value = '';
        }

        onMounted(() => {
            load();
            loadSupport();
            loadDownloaders();
            loadLib();
            loadLibSites();
            document.addEventListener('click', closeMenuOnOutside);
            scheduleHourlyRefresh();
            document.addEventListener('visibilitychange', onVisibility);
            // 页面挂在整点之外打开时，只要本小时还没刷过就先强制刷一遍
            catchUpHourly();
        });

        onUnmounted(() => {
            if (hourTimer) clearTimeout(hourTimer);
            document.removeEventListener('visibilitychange', onVisibility);
            document.removeEventListener('click', closeMenuOnOutside);
        });

        // ---- 上传限速风险提醒 / 免责说明 ----
        const NOTICE_KEY = 'ptb.uploadLimitNoticeAck';
        const noticeOpen = ref(false);
        const noticeAck = ref(true);
        try {
            noticeAck.value = localStorage.getItem(NOTICE_KEY) === '1';
        } catch (e) {
            noticeAck.value = false;
        }
        // 0 表示跟随 qB 全局，不算“限速”；数值大小本身不判风险，交给站点规则判断
        function openNotice() {
            noticeOpen.value = true;
        }

        function ackNotice() {
            noticeAck.value = true;
            noticeOpen.value = false;
            try {
                localStorage.setItem(NOTICE_KEY, '1');
            } catch (e) {
                /* localStorage 不可用时只在本次会话生效 */
            }
        }

        function limitText(site) {
            const raw = (site ? site.upload_limit : null);
            // 没填（null / undefined / 空串）：后端加种时按默认 100 MiB/s 写进 qB，
            // 这里以前显示「跟随全局」，跟编辑弹窗（默认填 100）和实际生效值都对不上。
            if (raw === null || raw === undefined || raw === '') return '默认 100 MiB/s';
            const v = Number(raw);
            if (!Number.isFinite(v)) return '默认 100 MiB/s';
            // 填 0 才是「不单独限速、跟随 qB 全局」
            if (v <= 0) return '跟随 qB 全局';
            return `${v} MiB/s`;
        }

        // 卡片副标题用：类型短名（配置里没写 type 时按凭据给个大类，别显示空）
        const TYPE_SHORT = { nexusphp: 'NexusPHP', mteam: 'M-Team', peergo: 'PeerGo', gazelle: 'Gazelle', rss: 'RSS' };
        function typeShort(site) {
            const t = String((site && site.type) || '');
            if (t) return TYPE_SHORT[t] || t;
            if (site && site.has_api_key) return 'API';
            return '自动识别';
        }
        // 抓种来源：填了 RSS 且没关「用 RSS 抓种」就是 RSS 模式，否则按列表页。
        // 例外：gazelle（海豚这类音乐站）适配器只解析 torrents.php 列表页、根本不读 RSS，
        // 站点上留着 rss_url 也不能显示成「RSS 抓种」——那会让人以为改 RSS 地址能救抓种。
        function isRssSite(site) {
            if (site && String(site.type || '').toLowerCase() === 'gazelle') return false;
            return !!(site && String(site.rss_url || '').trim()) && site.rss_fetch !== false;
        }
        // 近 24 小时已加种 / 每日上限；上限为 0 时只显示已加数
        function dailyText(site) {
            const used = Math.max(0, Number(site && site.daily_add_used) || 0);
            const lim = Math.max(0, Number(site && site.daily_add_limit) || 0);
            return lim > 0 ? `${used} / ${lim}` : `${used}`;
        }
        function gbText(v) {
            const n = Number(v);
            if (!Number.isFinite(n) || n < 0) return '—';
            if (n >= 1024) return `${(n / 1024).toFixed(2)} TiB`;
            return `${n >= 100 ? n.toFixed(0) : n.toFixed(1)} GiB`;
        }
        // 站点体积：三态。只有明确配了上限才显示「已占 / 上限」，否则只报已占
        function quotaText(site) {
            const mode = String((site && site.site_quota_mode) || '');
            const used = site ? site.site_used_gb : null;
            const usedTxt = (used === null || used === undefined) ? '—' : gbText(used);
            if (mode === 'unlimited') return '不限';
            const q = Number(site && site.site_quota) || 0;
            if (mode === 'custom' && q > 0) return `${usedTxt} / ${gbText(q)}`;
            return (used === null || used === undefined) ? '' : usedTxt;
        }

        // ---- 模拟抓取：单站跑一次抓种，结果显示在抽屉里，不落库、不动下载器 ----
        const probeOpen = ref(false);
        const probeBusy = ref(false);
        const probeSite = ref(null);
        const probeResult = ref(null);
        const probeError = ref('');
        const probeLimit = ref(20);

        function payloadOf(site) {
            // options 那段是裸读 site.*，这里统一兜一次空站点，避免抽屉被清空时整页报错
            site = site || {};
            const rssUrl = ((site && site.rss_url) || '').trim();
            // 凭据照 buildPayload 的哨兵口径发：列表接口不下发 Cookie/API Key/Token 明文
            // （只有 has_cookie 这类布尔），下面若直接读 site.cookie 就永远是空串；
            // 后端 build_site 把「带了这个键且值为空」当成用户主动清空，于是模拟抓取
            // 一路裸奔：详情页 403、只拿到登录页，界面就报「Cookie 已失效 / 测种无数据」，
            // 而真实刷流（走库里原值）其实一切正常。有原值就发 *** 让后端沿用。
            const keepSaved = (has, value) => (has === true ? '***' : (value || ''));
            return {
                old_domain: (site && site.domain) || '',
                name: (site && site.name) || '',
                type: (site && site.type) || '',
                base_url: (site && site.base_url) || '',
                cookie: keepSaved(site && site.has_cookie, site && site.cookie),
                api_key: keepSaved(site && site.has_api_key, site && site.api_key),
                token: keepSaved(site && site.has_token, site && site.token),
                headers: ((site && site.headers) || []).map(h => ({ key: h.key, value: h.value || '' })),
                options: {
                    rss_url: rssUrl,
                    rss_fetch: rssUrl ? !!site.rss_fetch : false,
                    rss_detail_check: !!site.rss_detail_check,
                    rss_promo_prefilter: rssUrl ? !!site.rss_promo_prefilter : false,
                    rss_rows: Number(site.rss_rows) || 50,
                    // 和编辑框同一口径：兜底开关/上限要一起发，否则「模拟抓取」看不出
                    // 开了兜底之后能补到哪些 RSS 窗口外的免费种。
                    list_promo_fallback: rssUrl ? !!site.list_promo_fallback : false,
                    list_promo_max: Math.max(0, Math.round(Number(site.list_promo_max) || 0)) || 120,
                    fetch_interval: Number(site.fetch_interval) || 0,
                    user_agent: (site && site.user_agent) || '',
                    // 和 buildPayload 同一口径：没给超时按默认 30 秒，别落成 0（= 不限制）。
                    // 注意 null / 空串经 Number() 会变成 0 且 isFinite 为真，必须先判空，
                    // 否则列表里 timeout 是 null 时模拟抓取一直在「不限超时」下跑，站点一慢就卡住。
                    timeout: (site.timeout === null || site.timeout === undefined || site.timeout === '')
                        ? 30
                        : (Number.isFinite(Number(site.timeout))
                            ? Math.max(0, Math.round(Number(site.timeout)))
                            : 30),
                },
            };
        }

        function openProbe(site) {
            // 换站点就作废上一次还没回来的结果，避免 A 站的结果落到 B 站的抽屉里
            probeSite.value = site;
            probeResult.value = null;
            probeError.value = '';
            probeOpen.value = true;
            runProbe();
        }

        // 模拟抓取的请求序号 + 待跑标记：
        // 在一个站还在抓的时候点了另一个站，等前一个回来再按新站点补跑一次
        let probeSeq = 0;
        let probePending = false;

        async function runProbe() {
            if (!probeSite.value) return;
            if (probeBusy.value) { probePending = true; return; }
            const seq = ++probeSeq;
            const site = probeSite.value;
            probeBusy.value = true;
            probeError.value = '';
            const started = Date.now();
            try {
                const body = payloadOf(site);
                body.limit = probeLimit.value;
                const res = await api.post('/api/sites/probe', body);
                if (seq !== probeSeq) return;
                probeResult.value = res;
                if (!res.ok) probeError.value = res.error || '抓取失败';
            } catch (e) {
                if (seq !== probeSeq) return;
                probeError.value = e.message || '请求失败';
                probeResult.value = null;
            } finally {
                // 少于 400ms 的返回会让 loading 一闪而过，看起来像没执行
                const wait = 400 - (Date.now() - started);
                if (wait > 0) await new Promise(r => setTimeout(r, wait));
                if (seq === probeSeq) probeBusy.value = false;
                if (probePending) { probePending = false; if (probeOpen.value) runProbe(); }
            }
        }

        function probeLeftText(hours) {
            const v = Number(hours);
            if (!Number.isFinite(v)) return '—';
            if (v <= 0) return '已过期';
            if (v < 1) return `${Math.round(v * 60)} 分钟`;
            if (v < 48) return `${v.toFixed(1)} 小时`;
            return `${(v / 24).toFixed(1)} 天`;
        }

        function probeSizeText(item) {
            return (item && item.size_text) || humanBytes((item && item.size) || 0);
        }

        // ---- 同步 qB 种子：把手工加进分类、软件不认识的种子补齐（站点 + 免费期 + H&R）----
        const qbsOpen = ref(false);
        const qbsBusy = ref(false);
        const qbsResult = ref(null);
        const qbsError = ref('');
        // 默认干跑：打开抽屉先只读扫描，「写入种子库」才真正落库。
        // 以前默认 true，点开「同步 qB 种子」就直接写库（占下载位、被删种规则接管），
        // 和抽屉里写的「扫描只读；写入后这些种子才会被统计」以及 dry 状态自相矛盾。
        const qbsApply = ref(false);

        const QBS_STATUS_META = {
            applied: { text: '已补齐', type: 'success' },
            dry: { text: '可补齐（未写入）', type: 'warning' },
            no_detail: { text: '站点无详情页', type: 'warning' },
            no_tid: { text: '缺种子 ID', type: 'danger' },
            unknown_site: { text: '站点未配置', type: 'danger' },
            detail_failed: { text: '详情页失败', type: 'danger' },
            error: { text: '失败', type: 'danger' },
        };

        function qbsMeta(status) {
            return QBS_STATUS_META[status] || { text: status || '—', type: 'info' };
        }

        function qbsLeftText(hours) {
            const v = Number(hours);
            if (!Number.isFinite(v)) return '—';
            if (v <= 0) return '已过期';
            if (v < 1) return `${Math.round(v * 60)} 分钟`;
            if (v < 48) return `${v.toFixed(1)} 小时`;
            return `${(v / 24).toFixed(1)} 天`;
        }

        function qbsPromoText(row) {
            const p = String((row && row.promotion) || '').toLowerCase();
            if (!p || p === 'none') return row && row.status === 'applied' ? '非免费' : '—';
            if (p === 'free') return '免费';
            if (p === 'free_2x') return '免费 2X';
            if (p === '2x') return '2X';
            if (p === 'half_down') return '50% 下载';
            if (p === 'refund') return '返还';
            return p;
        }

        function qbsHrText(row) {
            if (!row || !row.hit_and_run) return '否';
            const h = Number(row.hr_hours) || 0;
            return h ? `是（${Math.round(h)} 小时）` : '是';
        }

        function qbsSizeText(row) {
            return humanBytes(Number((row && row.size) || 0));
        }

        async function runQbSync() {
            if (qbsBusy.value) return;
            qbsBusy.value = true;
            qbsError.value = '';
            const started = Date.now();
            try {
                const res = await api.post('/api/sites/qb-sync', { apply: qbsApply.value, limit: 200 });
                qbsResult.value = res;
                if (!res.ok) qbsError.value = res.error || '同步失败';
            } catch (e) {
                qbsError.value = e.message || '请求失败';
                qbsResult.value = null;
            } finally {
                const wait = 400 - (Date.now() - started);
                if (wait > 0) await new Promise(r => setTimeout(r, wait));
                qbsBusy.value = false;
            }
        }

        function openQbSync() {
            qbsOpen.value = true;
            if (!qbsResult.value) runQbSync();
        }

        async function qbsToApply() {
            qbsApply.value = true;
            try {
                await runQbSync();
            } finally {
                // 写完立刻回到干跑：之后点「重新扫描」不该又写一遍库
                qbsApply.value = false;
            }
            if (qbsResult.value && qbsResult.value.applied) {
                ElMessage.success(`已补齐 ${qbsResult.value.applied} 颗种子`);
                load();
            }
        }

        // 访问频率开关：关掉回到「默认 3 秒间隔」，打开先进自定义并给一个安全间隔，
        // 要彻底不限速再把「相邻间隔」改成 0（三项全 0 = 不限速，面板底部写着）
        function toggleLimitPanel(on) {
            limitPanel.value = !!on;
            const d = draft.value;
            if (!d) return;
            if (!on) {
                d.limit_mode = '';
                return;
            }
            d.limit_mode = 'custom';
            if (!(Number(d.limit_seconds) || Number(d.limit_interval) || Number(d.limit_count))) {
                d.limit_seconds = 3;
            }
        }

        return {
            sites, siteTypes, isApiKeySite, typeLabel, loading, refreshing, refreshingKeys, saving, testing,
            modal, draft, oldDomain, apiTab, limitPanel, pmIconFail,
            helpOpen, toggleHelp, rssNoteOpen,
            keyword, statusFilter, sortKey, menuKey, proxyBusy,
            sortedSites, counts, maxUp, maxDown,
            load, refreshAll, refreshOne, openEdit, openNew, closeModal, toggleMenu, toggleProxy,
            libReport, libLoading, libText, libChanged, loadLib, syncLib,
            libSites, libLoaded, libHit, libUrlOf,
            browse, statusMeta, statusTitle, upText, downText, ratioText, seedingText,
            initialOf, iconBroken, barStyle, domainOf, humanBytes,
            headerValue, setHeaderValue, secretPlaceholder, secretBusy, secretError, loadSecret,
            saveDraft, testDraft, removeSite, useLibName,
            downloaders, shortHost, savePathPlaceholder,
            bulkDeleting, removeInvalid, removeAll, onMore,
            noticeOpen, noticeAck, openNotice, ackNotice, limitText,
            typeShort, isRssSite, dailyText, quotaText,
            toggleLimitPanel,
            probeOpen, probeBusy, probeSite, probeResult, probeError, probeLimit,
            openProbe, runProbe, probeLeftText, probeSizeText,
            qbsOpen, qbsBusy, qbsResult, qbsError, qbsApply,
            qbsMeta, qbsLeftText, qbsPromoText, qbsHrText, qbsSizeText,
            openQbSync, runQbSync, qbsToApply,
};
    },
    template: `
        <div class="sites-page" v-loading="loading">
            <div class="sites-header">
                <div>
                    <div class="sites-title">
                        站点配置
                        <el-button link type="warning" size="small" class="sites-title-link" @click="openNotice">限速须知</el-button>
                    </div>
                    <div class="sites-sub">
                        共 {{ counts.total }} 个站点 · 正常 {{ counts.ok }} 个
                        <span v-if="counts.bad" class="sites-sub-bad">· 异常 {{ counts.bad }} 个</span>
                    </div>
                    <div v-if="libText" class="sites-lib">
                        <span :class="{ 'sites-lib-warn': libChanged || (libReport && !libReport.ok) }">{{ libText }}</span>
                        <a href="#" @click.prevent="syncLib">{{ libLoading ? '更新中…' : '立即更新' }}</a>
                    </div>
                    <div v-else-if="libLoading" class="sites-lib">站点库同步中…</div>
                </div>
                <div class="sites-actions">
                    <el-input v-model="keyword" placeholder="搜索站点名 / 域名" clearable style="width:180px;" />
                    <el-select v-model="statusFilter" style="width:120px;">
                        <el-option value="all" label="全部状态" />
                        <el-option value="ok" label="正常" />
                        <el-option value="error" label="异常" />
                        <el-option value="unknown" label="待抓取" />
                    </el-select>
                    <el-select v-model="sortKey" style="width:152px;">
                        <el-option value="name" label="按名称（中文）" />
                        <el-option value="upload" label="按上传量" />
                    </el-select>
                    <el-button :loading="refreshing" title="每整点自动刷新一次，也可手动点" @click="refreshAll">刷新数据</el-button>
                    <el-button type="primary" @click="openNew">新增站点</el-button>
                    <el-dropdown trigger="click" @command="onMore">
                        <el-button plain title="低频与批量操作">更多</el-button>
                        <template #dropdown>
                            <el-dropdown-menu>
                                <el-dropdown-item command="qbsync">同步 qB 种子</el-dropdown-item>
                                <el-dropdown-item command="del-invalid" :disabled="!counts.bad">
                                    删除无效站点{{ counts.bad ? '（' + counts.bad + '）' : '' }}
                                </el-dropdown-item>
                                <el-dropdown-item command="del-all" divided :disabled="!sites.length">删除全部站点</el-dropdown-item>
                            </el-dropdown-menu>
                        </template>
                    </el-dropdown>
                </div>
            </div>

            <el-alert
                v-if="!noticeAck"
                class="limit-notice"
                type="warning"
                show-icon
                :closable="false">
                <template #title>
                    <span class="limit-notice-title">上传限速要按站点规则填：设得太高容易超速，被判刷流异常甚至封号</span>
                </template>
                <div class="limit-notice-body">
                    PT 站最常见的封号原因是超速和刷流——短时间爆出大量上传、异常流量模式会被判「刷流 / 作弊」，轻则警告清流量，重则封号；但压得太低也不安全，长期低速会拉低分享率、影响 H&amp;R 考核。填之前先看站点规则里的速度上限和分享率要求；不确定就保持默认 100 MiB/s，或填 0 跟随 qB 全局。
                    <a href="#" @click.prevent="openNotice">查看须知与免责说明</a>
                </div>
                <div class="limit-notice-actions">
                    <el-button size="small" type="warning" plain @click="ackNotice">我已了解</el-button>
                </div>
            </el-alert>

            <CookieCloudCard @changed="load" />

            <div v-if="!sites.length && !loading" class="sites-empty">
                <div class="sites-empty-title">还没有配置站点</div>
                <div class="sites-empty-sub">点右上角「新增站点」，填站点地址和 Cookie 就能开始刷流。</div>
                <el-button type="primary" plain @click="openNew">新增站点</el-button>
            </div>

            <div v-else class="pt-site-grid">
                <div
                    v-for="site in sortedSites"
                    :key="site.domain || site.name"
                    class="ptc"
                    :class="[ 'st-' + site.status, { 'is-off': !site.enabled } ]"
                    @click="openEdit(site)">
                    <div class="ptc-topline"></div>

                    <div class="ptc-head">
                        <div class="ptc-icon">
                            <img
                                v-if="site.icon && !site._iconBroken"
                                :src="site.icon"
                                @error="iconBroken(site)" />
                            <span v-else class="ptc-icon-letter">{{ initialOf(site) }}</span>
                        </div>
                        <div class="ptc-title-wrap">
                            <div class="ptc-title" :title="site.base_url || site.rss_url">{{ site.name }}</div>
                            <div class="ptc-sub">
                                <span class="ptc-sub-domain" :title="site.domain">{{ site.domain || shortHost(site.base_url || site.rss_url) }}</span>
                                <span class="ptc-sub-sep">·</span>
                                <span>{{ typeShort(site) }}</span>
                            </div>
                        </div>
                        <div class="ptc-badges">
                            <span class="ptc-badge" :class="{ 'is-rss': isRssSite(site) }">{{ isRssSite(site) ? 'RSS' : '列表页' }}</span>
                            <span class="ptc-badge is-proxy" v-if="site.proxy">代理</span>
                        </div>
                    </div>

                    <div class="ptc-metrics">
                        <div class="ptc-row">
                            <span class="ptc-arrow up">↑</span>
                            <span class="ptc-track" :style="barStyle('up', site.uploaded_bytes)"></span>
                            <span class="ptc-value">{{ upText(site) }}</span>
                        </div>
                        <div class="ptc-row">
                            <span class="ptc-arrow down">↓</span>
                            <span class="ptc-track" :style="barStyle('down', site.downloaded_bytes)"></span>
                            <span class="ptc-value">{{ downText(site) }}</span>
                        </div>
                    </div>

                    <div class="ptc-foot">
                        <span class="ptc-foot-item">分享率 {{ ratioText(site) }}</span>
                        <span class="ptc-foot-item">做种 {{ seedingText(site) }}</span>
                        <span class="ptc-foot-item" title="本站种子写入 qB 的单种上传限速，请按站点规则设置">限速 {{ limitText(site) }}</span>
                    </div>

                    <div class="ptc-extra">
                        <span class="ptc-extra-item" title="近 24 小时本站已加种数 / 每日加种上限（上限 0 = 不限制）">
                            24h 加种 <b>{{ dailyText(site) }}</b>
                        </span>
                        <span class="ptc-extra-item" v-if="quotaText(site)" title="本站种子在下载器里已占体积 / 站点体积上限（未设上限时只显示已占）">
                            体积 <b>{{ quotaText(site) }}</b>
                        </span>
                    </div>

                    <div v-if="site.message" class="ptc-msg" :class="{ 'ptc-msg-info': site.status !== 'error' }">
                        {{ site.message }}
                    </div>

                    <div class="ptc-ops" @click.stop>
                        <button class="ptc-op" title="在新标签页打开站点" @click="browse(site)">
                            <svg class="ptc-op-icon" viewBox="0 0 24 24" aria-hidden="true">
                                <path d="M14 4h6v6" />
                                <path d="M20 4 11 13" />
                                <path d="M18 14v4a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4" />
                            </svg>
                            <span>浏览</span>
                        </button>
                        <button
                            class="ptc-op"
                            :class="{ 'is-busy': refreshingKeys.includes(site.domain || site.name) }"
                            :disabled="refreshingKeys.includes(site.domain || site.name)"
                            title="刷新这个站点的账号数据"
                            @click="refreshOne(site)">
                            <svg class="ptc-op-icon" viewBox="0 0 24 24" aria-hidden="true">
                                <path d="M20 11a8 8 0 1 0-1.3 5.2" />
                                <path d="M20 4v7h-7" />
                            </svg>
                            <span>刷新</span>
                        </button>
                        <button
                            class="ptc-op ptc-op-probe"
                            title="按当前配置模拟抓取一次，只读不落库"
                            @click="openProbe(site)">
                            <svg class="ptc-op-icon" viewBox="0 0 24 24" aria-hidden="true">
                                <path d="M10 3v4M14 3v4" />
                                <path d="M6 9h12v4a6 6 0 0 1-12 0z" />
                                <path d="M12 19v3" />
                            </svg>
                            <span>测种</span>
                        </button>
                        <button
                            class="ptc-op ptc-op-proxy"
                            :class="{ on: site.proxy, 'is-busy': proxyBusy === (site.domain || site.name) }"
                            :disabled="proxyBusy === (site.domain || site.name)"
                            :title="site.proxy ? '已开启系统代理，点击关闭' : '已关闭系统代理，点击开启'"
                            @click="toggleProxy(site)">
                            <svg class="ptc-op-icon" viewBox="0 0 24 24" aria-hidden="true">
                                <circle cx="12" cy="12" r="8.5" />
                                <path d="M3.5 12h17" />
                                <path d="M12 3.5c2.4 2.6 2.4 14.4 0 17M12 3.5c-2.4 2.6-2.4 14.4 0 17" />
                            </svg>
                            <span>代理</span>
                        </button>
                        <button class="ptc-op danger" title="删除站点" @click="removeSite(site)">
                            <svg class="ptc-op-icon" viewBox="0 0 24 24" aria-hidden="true">
                                <path d="M4 7h16" />
                                <path d="M9 7V5h6v2" />
                                <path d="M6.5 7l.9 13h9.2l.9-13" />
                                <path d="M10 11v5M14 11v5" />
                            </svg>
                            <span>删除</span>
                        </button>
                        <button class="ptc-op" title="编辑站点" @click="openEdit(site)">
                            <svg class="ptc-op-icon" viewBox="0 0 24 24" aria-hidden="true">
                                <path d="M4 20h4l10-10-4-4L4 16v4z" />
                                <path d="M13.5 6.5l4 4" />
                            </svg>
                            <span>编辑</span>
                        </button>
                    </div>
                </div>
            </div>

            <div v-if="modal" class="pt-modal-mask" @click.self="closeModal">
                <div class="pt-modal sm-modal" v-if="draft" :class="{ 'help-open': helpOpen }">
                    <div class="sm-head">
                        <div class="sm-head-main">
                            <div class="ptc-icon sm-icon">
                                <img
                                    v-if="oldDomain && !pmIconFail"
                                    :src="'/api/sites/icon?domain=' + oldDomain"
                                    @error="pmIconFail = true" />
                                <span v-else class="ptc-icon-letter">{{ (draft.name || '新').slice(0, 2).toUpperCase() }}</span>
                            </div>
                            <div class="sm-head-text">
                                <div class="sm-title">
                                    {{ oldDomain ? '编辑站点' : '新增站点' }}
                                    <span class="sm-chip" v-if="isApiKeySite">{{ draft.type === 'peergo' ? 'PeerGo' : 'M-Team' }}</span>
                                </div>
                                <div class="sm-sub">
                                    <span class="sm-name">{{ draft.name || '未命名站点' }}</span>
                                    <span class="sm-sub-sep">·</span>
                                    <span>{{ domainOf(draft.base_url) || domainOf(draft.rss_url) || '未填站点地址' }}</span>
                                </div>
                            </div>
                        </div>
                        <div class="sm-head-ops">
                            <label class="sm-enable" :class="{ 'is-off': draft.enabled === false }">
                                <el-switch v-model="draft.enabled" size="small" />
                                <span>{{ draft.enabled === false ? '已停用' : '启用中' }}</span>
                            </label>
                            <button class="sm-ghost" @click="toggleHelp">{{ helpOpen ? '收起说明' : '展开说明' }}</button>
                            <button class="sm-x" title="关闭" @click="closeModal">✕</button>
                        </div>
                    </div>

                    <div class="sm-stats">
                        <div class="sm-stat">
                            <span class="sm-stat-k">解析器</span>
                            <span class="sm-stat-v">{{ typeShort(draft) }}</span>
                        </div>
                        <div class="sm-stat">
                            <span class="sm-stat-k" title="滚动 24 小时内的加种数（不是自然日 0 点起算），下面的配额也按同一窗口">近 24h 加种</span>
                            <span class="sm-stat-v">{{ draft.daily_add_used }}{{ draft.daily_add_limit > 0 ? ' / ' + draft.daily_add_limit : '（不限）' }}</span>
                        </div>
                        <div class="sm-stat">
                            <span class="sm-stat-k">体积占用</span>
                            <span class="sm-stat-v">{{ draft.site_used_gb === null ? '未知' : draft.site_used_gb + ' GiB' }}</span>
                        </div>
                        <div class="sm-stat">
                            <span class="sm-stat-k">抓取来源</span>
                            <span class="sm-stat-v">{{ isRssSite(draft) ? 'RSS · ' + (draft.rss_rows || 50) + ' 条' : '列表 · ' + (draft.pages || 1) + ' 页' }}</span>
                        </div>
                        <div class="sm-stat">
                            <span class="sm-stat-k">优先级</span>
                            <span class="sm-stat-v">P{{ draft.priority }}</span>
                        </div>
                    </div>

                    <div class="sm-body">
                        <section class="sm-card">
                            <div class="sm-card-h">
                                <span class="sm-ic"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9" /><path d="M12 11v5M12 7.6v.6" /></svg></span>
                                <span class="sm-card-t">基本信息</span>
                                <span class="sm-card-hint">名称 · 地址 · 优先级</span>
                            </div>
                            <div class="sm-card-b">
                                <div class="sm-grid">
                                    <div class="sm-f">
                                        <div class="sm-l">
                                            站点名称
                                            <span class="sm-src" :class="draft.name_source === 'library' ? 'lib' : 'own'">{{ draft.name_source === 'library' ? '跟随站点库' : (draft.name_source === 'user' ? '自定义' : '未标记') }}</span>
                                        </div>
                                        <el-select
                                            v-model="draft.name"
                                            filterable
                                            allow-create
                                            default-first-option
                                            clearable
                                            placeholder="选择或输入站点名称，自动填域名"
                                            class="sm-lib-pick"
                                            style="width:100%;">
                                            <el-option
                                                v-for="item in libSites"
                                                :key="item.domain + '|' + item.name"
                                                :label="item.name"
                                                :value="item.name">
                                                <span class="sm-lib-opt">
                                                    <span class="sm-lib-opt-name">{{ item.name }}</span>
                                                    <span class="sm-lib-opt-dom">{{ item.domain }}</span>
                                                    <span v-if="item.added" class="sm-lib-opt-flag">已添加</span>
                                                </span>
                                            </el-option>
                                        </el-select>
                                        <div v-if="libHit(draft.name)" class="sm-help sm-lib-hit">
                                            站点库里对上「{{ libHit(draft.name).name }}」：地址
                                            <b>{{ libUrlOf(libHit(draft.name)) || '库内无域名' }}</b>
                                            <template v-if="libHit(draft.name).type">，解析方式 {{ libHit(draft.name).type }}</template>
                                            ，已自动填好，可再手改。
                                        </div>
                                        <div class="sm-help">
                                            下拉里是站点库已收录的 <b>{{ libSites.length }}</b> 个站，选中会顺手把域名与解析方式填上；
                                            库里没有的站（新站、私站、改名站）直接输入名字即可。
                                            <template v-if="draft.library_name && draft.library_name !== draft.name">
                                                站点库里的名字是「{{ draft.library_name }}」，
                                                <a class="sm-link" href="#" @click.prevent="useLibName">用库名</a>
                                            </template>
                                            跟随站点库时库里改名会自动同步；手动改过就只认你起的名字，库更新不再覆盖。会写进种子名，建好后尽量别再改。
                                        </div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-l">解析方式</div>
                                        <el-select v-model="draft.type" placeholder="自动（按凭证推断）" style="width:100%;">
                                            <el-option label="自动（按凭证推断）" value="" />
                                            <el-option label="NexusPHP（Cookie）" value="nexusphp" />
                                            <el-option label="M-Team（API Key）" value="mteam" />
                                            <el-option label="PeerGo（API Key + Cookie）" value="peergo" />
                                            <el-option label="Gazelle（音乐站，Cookie）" value="gazelle" />
                                            <el-option label="RSS 订阅" value="rss" />
                                        </el-select>
                                        <div class="sm-help">
                                            NexusPHP：传统 PT 站，填地址 + 浏览器 Cookie；M-Team：走 x-api-key，只填 Key；PeerGo：新版 React 站（如 rousi.pro），Key 读列表 + Cookie 下种；Gazelle：音乐站（如 DIC Music），免费种按列表页 tl_free 认。
                                        </div>
                                    </div>
                                </div>
                                <div class="sm-grid">
                                    <div class="sm-f wide">
                                        <div class="sm-l">站点域名</div>
                                        <el-input v-model="draft.base_url" placeholder="https://pt.example.com" />
                                        <div class="sm-help">域名键由地址自动推导，改地址会重建键；图标 / 统计 / 账号快照都按域名存。</div>
                                    </div>
                                </div>
                                <div class="sm-grid">
                                    <div class="sm-f">
                                        <div class="sm-l">优先级</div>
                                        <el-input-number v-model="draft.priority" :min="0" :max="999" :step="1" step-strictly controls-position="right" class="st-num" />
                                        <div class="sm-help">越小越优先，默认 5；候选比下载位多时先挑优先级高的站（关闭「下载位轮值」才生效）。</div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-l">上传限速（MiB/s）</div>
                                        <el-input-number v-model="draft.upload_limit" :min="0" :max="100000" :step="10" :precision="1" controls-position="right" class="st-num" />
                                        <div class="sm-help">加种时写进 qB 的单种上传限速，默认 100；填 0 跟随 qB 全局设置。</div>
                                        <div class="sm-help warn">对照站点规则里的速度上限填：超速、刷流是封号主因，压得过低会影响分享率与 H&amp;R。</div>
                                        <a class="sm-link" href="#" @click.prevent="openNotice">限速须按站点规则设置 · 查看须知与免责</a>
                                    </div>
                                </div>
                            </div>
                        </section>

                        <section class="sm-card">
                            <div class="sm-card-h">
                                <span class="sm-ic"><svg viewBox="0 0 24 24"><path d="M4 11a8 8 0 0 1 8-8M4 17a14 14 0 0 1 14-14" /><circle cx="5" cy="19" r="1.6" /></svg></span>
                                <span class="sm-card-t">抓取来源</span>
                                <span class="sm-card-hint">RSS 或列表页</span>
                            </div>
                            <div class="sm-card-b">
                                <div class="sm-f">
                                    <div class="sm-l">RSS 地址</div>
                                    <div class="rss-addr-row">
                                        <el-input v-model="draft.rss_url" placeholder="https://pt.example.com/torrentrss.php?rows=50&amp;passkey=..." />
                                        <!-- 条数只留下面「每次抓几条」一个输入框：这里以前还有个 50/100/150/200
                                             的下拉，两个控件写同一个值，改完一个再看另一个对不上，容易以为没生效。 -->
                                    </div>
                                    <div class="sm-help">抓种条数在下面「每次抓几条」里填（常用 50 / 100 / 200），保存后生效并覆盖地址里的 <b>rows=</b>；默认 <b>50</b>，少于 20 容易漏免费种。</div>
                                    <div v-if="(draft.rss_url || '').trim()" class="rss-run-note">
                                        <div class="rss-run-note-title">
                                            <span>填了 RSS 之后的运行方式</span>
                                            <button class="rss-note-toggle" @click="rssNoteOpen = !rssNoteOpen">
                                                {{ rssNoteOpen ? '收起' : '展开' }}
                                            </button>
                                        </div>
                                        <div class="rss-run-note-sum">抓种只认这条 RSS，Cookie 只核对详情，选种只在本轮条目里挑。</div>
                                        <div v-show="rssNoteOpen" class="rss-run-note-body">
                                            <ol>
                                                <li><b>抓种只认这一条 RSS</b>：每个抓种周期拉一次这个地址，只拿「有哪些新种」，条数按上面选的条数覆盖。</li>
                                                <li><b>Cookie 只负责核对详情</b>：逐条打开 details.php 确认促销、免费剩余、H&amp;R、做种数、体积，不再去列表页翻。</li>
                                                <li><b>刷流选种只在这批里挑</b>：直接从本轮 RSS 条目中筛，不会再回候选库捞历史旧种，老种子留着做种不会重复下载。</li>
                                                <li><b>本轮为空就空着</b>：RSS 没新种或撞上站点的限流，这一轮不选种，等下个周期，绝不啃旧种子凑数。</li>
                                            </ol>
                                            <div class="rss-count-note">
                                                <div class="rss-count-note-title">条数直接决定能抓到多少种</div>
                                                <p><b>RSS 只给最近 N 条</b>，N 太小时新种几分钟就把免费种挤出窗口，整段漏抓。实测：地址里 rows=10，同一个站只抓到 6 条免费种；把条数提到 50 条，同一个站抓到 33 条。</p>
                                                <p><b>N 也不是越大越好</b>：每条都要用 Cookie 开一次详情页核对促销、免费剩余和 H&amp;R，请求数≈条数。条数开太大，单轮会明显变慢，还容易被站点当成扫站而限流。</p>
                                                <p class="rss-count-note-advice">建议 <b>50</b>：出种快的站可以到 <b>100</b>，低于 <b>20</b> 基本会漏免费种。</p>
                                                <p class="rss-count-note-advice"><b>只对 NexusPHP 站生效</b>：M-Team（API Key）、PeerGo、Gazelle（音乐站）三类解析器走各自的站点接口直接拉免费种列表，RSS 地址填了不会被使用，也不会报错。</p>
                                            </div>
                                            <div class="rss-run-note-foot">留空则退回站点列表页抓取；填了但不想用，把下面的「用 RSS 抓种」关掉即可，RSS 地址会留在配置里。</div>
                                        </div>
                                    </div>
                                    <div v-else class="sm-help">
                                        留空则按站点列表页抓取全部新种。填上 RSS 后，抓种、核对、选种会整体切到 RSS 流程。
                                    </div>
                                </div>
                                <div class="sm-grid c3" v-if="(draft.rss_url || '').trim()">
                                    <div class="sm-f">
                                        <div class="sm-toggle" :class="{ 'is-on': draft.rss_fetch !== false }">
                                            <div class="sm-toggle-row">
                                                <el-switch v-model="draft.rss_fetch" size="small" />
                                                <span class="sm-toggle-name">用 RSS 抓种</span>
                                            </div>
                                            <div class="sm-help">关掉仍按列表页抓，RSS 只留在配置里。</div>
                                        </div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-toggle" :class="{ 'is-on': draft.rss_detail_check !== false }">
                                            <div class="sm-toggle-row">
                                                <el-switch v-model="draft.rss_detail_check" size="small" />
                                                <span class="sm-toggle-name">详情页核对</span>
                                            </div>
                                            <div class="sm-help">用 Cookie 逐条读详情页确认促销与 H&amp;R；关掉只看标题，易把非免费当免费。</div>
                                        </div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-l">每次抓几条</div>
                                        <el-input-number v-model="draft.rss_rows" :min="0" :max="200" :step="10" controls-position="right" class="st-num" />
                                        <div class="sm-help">建议 50；填 0 或不填按 50 处理。</div>
                                    </div>
                                </div>
                                <!-- 兜底单独一行：三列网格里塞五项会空一格，两块兜底说明也容易和上面的开关混着看 -->
                                <div class="sm-grid c3">
                                    <div class="sm-f">
                                        <div class="sm-toggle" :class="{ 'is-on': !!draft.rss_promo_prefilter }">
                                            <div class="sm-toggle-row">
                                                <el-switch v-model="draft.rss_promo_prefilter" size="small" />
                                                <span class="sm-toggle-name">先用优惠历史筛</span>
                                            </div>
                                            <div class="sm-help">逐条开详情页前，先用 1 次 promotion.php 判促销：判不到免费的老条目不进详情页，单轮明显变短。只给「促销只写在优惠历史里」的站开（如瓷器）；发帖不足 10 分钟的新种仍照旧读详情页。</div>
                                        </div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-toggle" :class="{ 'is-on': !!draft.list_promo_fallback }">
                                            <div class="sm-toggle-row">
                                                <el-switch v-model="draft.list_promo_fallback" size="small" />
                                                <span class="sm-toggle-name">列表页兜底</span>
                                            </div>
                                            <div class="sm-help">给「促销只在优惠历史里」的站补抓 RSS 窗口外的免费种；每颗一次请求，判过没促销的 30 分钟内不重读。</div>
                                        </div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-l">兜底核对上限</div>
                                        <el-input-number v-model="draft.list_promo_max" :min="0" :max="500" :step="10" controls-position="right" class="st-num" />
                                        <div class="sm-help">每轮最多核对多少颗的优惠历史，0 或不填按 120。</div>
                                    </div>
                                </div>
                            </div>
                        </section>

                        <section class="sm-card">
                            <div class="sm-card-h">
                                <span class="sm-ic"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9" /><path d="M12 7.5V12l3 1.8" /></svg></span>
                                <span class="sm-card-t">抓种调度</span>
                                <span class="sm-card-hint">周期 · 超时 · 过滤</span>
                            </div>
                            <div class="sm-card-b">
                                <div class="sm-grid c3">
                                    <div class="sm-f">
                                        <div class="sm-l">抓种周期（分钟）</div>
                                        <el-input-number v-model="draft.fetch_interval" :min="0" :max="1440" :step="10" controls-position="right" class="st-num" />
                                        <div class="sm-help">0 = 每轮都抓；填了就按这个间隔抓本站（敏感站填 30、60）。</div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-l">超时（秒）</div>
                                        <el-input-number v-model="draft.timeout" :min="0" :max="300" controls-position="right" class="st-num" />
                                        <div class="sm-help">单次请求超时，0 = 不限制（站点慢建议留 30）。</div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-l">抓取页数</div>
                                        <el-input-number v-model="draft.pages" :min="1" :max="20" controls-position="right" class="st-num" />
                                        <div class="sm-help">列表页翻几页，1 = 只抓第一页；RSS 模式不看这项。</div>
                                    </div>
                                </div>
                                <div class="sm-grid c3">
                                    <div class="sm-f">
                                        <div class="sm-l">本站排除关键词</div>
                                        <el-input v-model="draft.filter" placeholder="例如 演唱会, 综艺" />
                                        <div class="sm-help">命中任一关键词即跳过，逗号或换行分隔；与全局排除规则叠加。</div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-l">备注</div>
                                        <el-input v-model="draft.note" placeholder="例如 主刷站 / 只刷免费种" />
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-l">站点 User-Agent</div>
                                        <el-input v-model="draft.user_agent" placeholder="留空则用默认 UA" />
                                        <div class="sm-help">建议和拿 Cookie 的浏览器保持一致。</div>
                                    </div>
                                </div>
                            </div>
                        </section>

                        <section class="sm-card">
                            <div class="sm-card-h">
                                <span class="sm-ic"><svg viewBox="0 0 24 24"><path d="M12 4v10M8.5 10.5 12 14l3.5-3.5" /><path d="M5 17.5V19h14v-1.5" /></svg></span>
                                <span class="sm-card-t">下载与保存</span>
                                <span class="sm-card-hint">推给哪个下载器</span>
                            </div>
                            <div class="sm-card-b">
                                <div class="sm-grid">
                                    <div class="sm-f">
                                        <div class="sm-l">下载器</div>
                                        <el-select v-model="draft.downloader" placeholder="选择下载器" style="width:100%;">
                                            <el-option
                                                v-for="d in downloaders"
                                                :key="d.alias"
                                                :value="d.alias"
                                                :label="d.alias + (d.url ? ' · ' + shortHost(d.url) : '')" />
                                        </el-select>
                                        <div class="sm-help">种子推给哪个 qBittorrent。选项来自「下载器配置」页的别名；没选过就默认用第一个。</div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-l">保存路径</div>
                                        <el-input v-model="draft.save_path" :placeholder="savePathPlaceholder" clearable />
                                        <div class="sm-help">这个站点的种子落到哪个目录（qB 所在机器上的绝对路径）。留空就用下载器的默认保存路径。</div>
                                    </div>
                                </div>
                            </div>
                        </section>

                        <section class="sm-card">
                            <div class="sm-card-h">
                                <span class="sm-ic"><svg viewBox="0 0 24 24"><path d="M12 3.5 5 6.5v5c0 4 3 7.4 7 9 4-1.6 7-5 7-9v-5l-7-3z" /><path d="M9.2 12.2l2 2 3.6-3.8" /></svg></span>
                                <span class="sm-card-t">代理与配额</span>
                                <span class="sm-card-hint">代理 · 频率 · 额度</span>
                            </div>
                            <div class="sm-card-b">
                                <div class="sm-grid c3">
                                    <div class="sm-f">
                                        <div class="sm-toggle" :class="{ 'is-on': draft.proxy }">
                                            <div class="sm-toggle-row">
                                                <el-switch v-model="draft.proxy" size="small" />
                                                <span class="sm-toggle-name">使用系统代理</span>
                                            </div>
                                        <div class="sm-help">抓种、账号刷新与下载都走「常规设置 → 代理」的全局代理；没配置时直连。</div>
                                        </div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-toggle" :class="{ 'is-on': limitPanel }">
                                            <div class="sm-toggle-row">
                                                <el-switch :model-value="limitPanel" @update:model-value="v => toggleLimitPanel(v)" size="small" />
                                                <span class="sm-toggle-name">访问频率限制</span>
                                            </div>
                                            <div class="sm-help">关掉按默认 3 秒间隔请求；打开后按下面三项来。</div>
                                        </div>
                                    </div>
                                    <div class="sm-f">
                                        <div class="sm-toggle" :class="{ 'is-on': draft.daily_add_limit > 0 }">
                                            <div class="sm-toggle-row">
                                                <el-switch
                                                    :model-value="draft.daily_add_limit > 0"
                                                    @update:model-value="v => draft.daily_add_limit = v ? (draft.daily_add_limit > 0 ? draft.daily_add_limit : 1) : 0"
                                                    size="small" />
                                                <span class="sm-toggle-name">每日加种配额</span>
                                            </div>
                                            <div v-if="draft.daily_add_limit > 0" class="st-switch-num">
                                                <el-input-number v-model="draft.daily_add_limit" :min="1" :max="999" :controls="false" class="st-num" />
                                                <span class="st-switch-unit">个 / 24 小时</span>
                                            </div>
                                            <div class="sm-help" v-if="draft.daily_add_limit > 0">
                                                近 24 小时已加 {{ draft.daily_add_used }} 个；加满后整站跳过。
                                            </div>
                                            <div class="sm-help" v-else>滚动 24 小时内加满即整站跳过。</div>
                                        </div>
                                    </div>
                                </div>

                                <div v-if="limitPanel" class="st-limit">
                                    <div class="st-limit-cards">
                                        <div class="st-limit-col">
                                            <div class="st-limit-card">
                                                <span class="st-limit-tag">单位周期（秒）</span>
                                                <div class="st-limit-body">
                                                    <span class="st-limit-ico">
                                                        <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
                                                            <circle cx="12" cy="12" r="9" />
                                                            <path d="M12 7.5v5l3 1.8" />
                                                        </svg>
                                                    </span>
                                                    <el-input-number v-model="draft.limit_interval" :min="0" :max="86400" :controls="false" class="st-limit-input" />
                                                </div>
                                            </div>
                                            <div class="st-limit-hint">限流的时间单位</div>
                                        </div>
                                        <div class="st-limit-col">
                                            <div class="st-limit-card">
                                                <span class="st-limit-tag">周期内访问次数</span>
                                                <div class="st-limit-body">
                                                    <span class="st-limit-ico">
                                                        <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
                                                            <rect x="3.5" y="5" width="17" height="14" rx="2.5" />
                                                            <path d="M7.5 9.5h5M7.5 13h9M7.5 16.5h6" />
                                                        </svg>
                                                    </span>
                                                    <el-input-number v-model="draft.limit_count" :min="0" :max="1000" :controls="false" class="st-limit-input" />
                                                </div>
                                            </div>
                                            <div class="st-limit-hint">周期内允许的次数</div>
                                        </div>
                                        <div class="st-limit-col">
                                            <div class="st-limit-card">
                                                <span class="st-limit-tag">访问间隔（秒）</span>
                                                <div class="st-limit-body">
                                                    <span class="st-limit-ico">
                                                        <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
                                                            <path d="M7 3.5h10M7 20.5h10M8 3.5c0 4 4 5.5 4 5.5s4-1.5 4-5.5M8 20.5c0-4 4-5.5 4-5.5s4 1.5 4 5.5" />
                                                            <path d="M10.2 9.4h3.6v1.1h-3.6z" fill="currentColor" stroke="none" />
                                                            <path d="M12 12v1.2" />
                                                        </svg>
                                                    </span>
                                                    <el-input-number v-model="draft.limit_seconds" :min="0" :max="3600" :controls="false" class="st-limit-input" />
                                                </div>
                                            </div>
                                            <div class="st-limit-hint">每次访问的最小间隔</div>
                                        </div>
                                    </div>
                                    <div class="st-limit-foot">
                                        关掉时按默认 3 秒间隔请求；打开后完全按上面三项来，三项都填 0 就是彻底不限速。
                                        抓种、下载种子、刷新账号数据共用这一份额度；站点回 429 时会自动整站冷却，不影响其它站点。
                                    </div>
                                </div>

                                <div class="sm-quota">
                                    <div class="st-limit-head">
                                        <span class="st-limit-head-text">站点体积上限</span>
                                        <span class="st-daily-badge" v-if="draft.site_quota_mode === 'custom' && draft.site_quota > 0">
                                            下载器里本站已占 {{ draft.site_used_gb === null ? '未知' : draft.site_used_gb + ' GiB' }} / {{ draft.site_quota }} GiB
                                        </span>
                                        <span class="st-daily-badge st-daily-badge-off" v-else-if="draft.site_quota_mode === 'unlimited'">
                                            {{ draft.site_used_gb === null ? '本站已占未知' : '本站已占 ' + draft.site_used_gb + ' GiB' }} · 本站不限
                                        </span>
                                        <span class="st-daily-badge st-daily-badge-off" v-else>
                                            {{ draft.site_used_gb === null ? '本站已占未知' : '本站已占 ' + draft.site_used_gb + ' GiB' }} · 跟随默认上限
                                        </span>
                                    </div>
                                    <div class="st-limit">
                                        <div class="st-limit-cards">
                                            <div class="st-limit-col">
                                                <div class="st-limit-card">
                                                    <span class="st-limit-tag">配额模式</span>
                                                    <div class="st-limit-body">
                                                        <el-radio-group v-model="draft.site_quota_mode" size="small">
                                                            <el-radio-button label="default">跟随默认</el-radio-button>
                                                            <el-radio-button label="unlimited">本站不限</el-radio-button>
                                                            <el-radio-button label="custom">自定义上限</el-radio-button>
                                                        </el-radio-group>
                                                    </div>
                                                </div>
                                            </div>
                                            <div class="st-limit-col" v-if="draft.site_quota_mode === 'custom'">
                                                <div class="st-limit-card">
                                                    <span class="st-limit-tag">本站合计占用上限（GiB）</span>
                                                    <div class="st-limit-body">
                                                        <span class="st-limit-ico">
                                                            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
                                                                <ellipse cx="12" cy="6" rx="7" ry="2.6" />
                                                                <path d="M5 6v6c0 1.4 3.1 2.6 7 2.6s7-1.2 7-2.6V6" />
                                                                <path d="M5 12v6c0 1.4 3.1 2.6 7 2.6s7-1.2 7-2.6v-6" />
                                                            </svg>
                                                        </span>
                                                        <el-input-number v-model="draft.site_quota" :min="0" :max="1000000" :step="100" :precision="0" :controls="false" class="st-limit-input" />
                                                    </div>
                                                </div>
                                                <div class="st-limit-hint">只对这一站生效；填 0 等同于「跟随默认」</div>
                                            </div>
                                        </div>
                                        <div class="st-limit-foot">
                                            「跟随默认」用「刷流配置 - 默认站点体积配额」的值，「本站不限」优先级最高。
                                            占用按 qB 站点标签统计（已完成 + 下载中）：抓种前已占满这一轮就不抓，加种前会超上限就跳过这一颗。
                                        </div>
                                    </div>
                                </div>
                            </div>
                        </section>

                        <section class="sm-card">
                            <div class="sm-card-h">
                                <span class="sm-ic"><svg viewBox="0 0 24 24"><circle cx="8.5" cy="12" r="3.2" /><path d="M11.7 12H20M17 12v3M14 12v2.2" /></svg></span>
                                <span class="sm-card-t">凭证</span>
                                <span class="sm-card-hint">Cookie / API Key</span>
                            </div>
                            <div class="sm-card-b">
                                <el-tabs v-model="apiTab" class="st-tabs">
                                    <el-tab-pane label="COOKIE" name="cookie">
                                        <div class="sm-f">
                                            <div class="sm-l">
                                                站点 Cookie
                                                <el-button v-if="draft.has_cookie" link size="small" :loading="secretBusy" @click="loadSecret(draft, true)">查看</el-button>
                                            </div>
                                            <el-input
                                                v-model="draft.cookie"
                                                type="textarea"
                                                :rows="5"
                                                :placeholder="secretPlaceholder(draft.cookie, '粘贴浏览器里该站点的整条 Cookie', draft.has_cookie)" />
                                            <div class="sm-help">F12 → 网络 → 任意请求 → 请求头里的整条 Cookie。清空后保存 = 删除已存的 Cookie（不想动就别清空，直接保存）。</div>
                                            <div v-if="secretError" class="sm-help warn">{{ secretError }}</div>
                                        </div>
                                    </el-tab-pane>
                                    <el-tab-pane label="API" name="api">
                                        <div class="sm-grid">
                                            <div class="sm-f wide">
                                                <div class="sm-l">请求头 Authorization</div>
                                                <el-input
                                                    :model-value="headerValue('Authorization')"
                                                    placeholder="Bearer xxxxxxxx"
                                                    @update:model-value="v => setHeaderValue('Authorization', v)" />
                                                <div class="sm-help">少数站点用 Authorization 头鉴权。</div>
                                            </div>
                                        </div>
                                        <div class="sm-grid">
                                            <div class="sm-f">
                                                <div class="sm-l">
                                                    API Key
                                                    <el-button v-if="draft.has_api_key" link size="small" :loading="secretBusy" @click="loadSecret(draft, true)">查看</el-button>
                                                </div>
                                                <el-input v-model="draft.api_key" :placeholder="secretPlaceholder(draft.api_key, '例如 M-Team 的 x-api-key', draft.has_api_key)" />
                                            </div>
                                            <div class="sm-f">
                                                <div class="sm-l">
                                                    备用令牌 Token
                                                    <el-button v-if="draft.has_token" link size="small" :loading="secretBusy" @click="loadSecret(draft, true)">查看</el-button>
                                                </div>
                                                <el-input v-model="draft.token" :placeholder="secretPlaceholder(draft.token, '一般留空', draft.has_token)" />
                                                <div class="sm-help">有 API Key 时优先用 API Key。M-Team 只填 API Key 只能读账号名，要读上传 / 下载量必须填 Cookie。清空后保存 = 删除已存的 Key。</div>
                                            </div>
                                        </div>
                                    </el-tab-pane>
                                </el-tabs>
                            </div>
                        </section>
                    </div>

                    <div class="sm-foot">
                        <el-button :loading="testing" @click="testDraft">测试此站点</el-button>
                        <div class="sm-foot-right">
                            <el-button @click="closeModal">取消</el-button>
                            <el-button type="primary" :loading="saving" @click="saveDraft">保存</el-button>
                        </div>
                    </div>
                </div>
            </div>

            <el-dialog v-model="noticeOpen" title="上传限速须知与免责说明" width="660px" class="limit-doc-dialog">
                <div class="limit-doc">
                    <p class="limit-doc-h">一、限速是怎么生效的</p>
                    <p>每个站点的「上传限速」只作用于本站点的种子：加种成功后，PTBrush 把该数值写成 qBittorrent 里这个种子的单独上传限速。填 0 表示不单独限速，跟随 qB 的全局设置；默认 100 MiB/s。内存里已经在跑的旧种子不会回溯改限速，只对之后新加的种子生效。</p>

                    <p class="limit-doc-h">二、为什么必须按站点规则填</p>
                    <p>PT 站对上传 / 下载速度上限、并发连接、盒子使用、分享率和 H&amp;R 都有约定。最常见的处罚来源是<b>超速和刷流</b>：短时间内爆出大量上传、秒传、异常流量模式，会被判「刷流 / 作弊 / 流量异常」，轻则警告、清空流量，重则直接封号；靠上传量结算的刷流站对这类行为尤其敏感。</p>
                    <p>反过来说，限速也不是压得越低越安全：长期低速会拉低分享率，影响 H&amp;R 和保号考核，同样会吃警告。关键是落在站点允许的范围里，而不是一味求快或求稳。</p>

                    <p class="limit-doc-h">三、建议做法</p>
                    <p>1. 先在目标站的规则页确认：允许的单种 / 账号上传速度上限、下载速度上限、并发与盒子限制、分享率和 H&amp;R 要求。<br>
                        2. 不确定就保持默认 100 MiB/s，或填 0 跟随全局；前提是 qB 全局上传速度本身没有超过站点上限。<br>
                        3. 建议先在 1～2 个非关键站小范围试跑几天，观察站点的上传速率统计和是否有警告，再推广到主站。<br>
                        4. 站点明确禁止刷流 / 限制盒子速度时，不要开刷流，或者把速度压到站点允许的范围内再跑。</p>

                    <p class="limit-doc-h">四、免责声明</p>
                    <p class="limit-doc-danger">限速值由你在站点配置中自行填写。PTBrush 只负责把这个数值写入 qBittorrent，不读取、不判断、也不替代任何站点的规则。因限速设置过高（超速、被判刷流）或过低（分享率、H&amp;R 不达标）、站点规则变更、或在禁止刷流 / 限速的站点使用该功能，所产生的警告、降级、清空流量、封禁、分享率与 H&amp;R 损失等后果，均由使用者自行承担，本工具不承担任何责任。是否启用、如何取值，请自行判断并遵守各站点规则。</p>
                </div>
                <template #footer>
                    <el-button @click="noticeOpen = false">关闭</el-button>
                    <el-button type="primary" @click="ackNotice">我已知悉</el-button>
                </template>
            </el-dialog>

            <el-drawer v-model="qbsOpen" size="78%" :destroy-on-close="false" class="probe-drawer">
                <template #header>
                    <div class="probe-head">
                        <div class="probe-title">同步 qB 种子</div>
                        <div class="probe-sub" v-if="qbsResult">
                            分类内 {{ qbsResult.total }} 颗 · 已认识 {{ qbsResult.recognized }} 颗
                            · 本次识别 {{ qbsResult.ready }} 颗<template v-if="qbsResult.applied">（已写入 {{ qbsResult.applied }} 颗）</template>
                            · 待处理 {{ qbsResult.blocked }} 颗
                            · 耗时 {{ qbsResult.elapsed }}s
                        </div>
                    </div>
                </template>

                <div class="probe-body" v-loading="qbsBusy" element-loading-text="正在导出种子并核对详情页，颗数多会慢一些…">
                    <el-alert v-if="qbsError" :title="qbsError" type="error" show-icon :closable="false" style="margin-bottom:12px;" />

                    <div class="probe-toolbar">
                        <el-button size="small" type="primary" :loading="qbsBusy" @click="runQbSync">重新扫描</el-button>
                        <el-button
                            size="small"
                            type="success"
                            plain
                            :loading="qbsBusy"
                            :disabled="!qbsResult || !qbsResult.ready"
                            @click="qbsToApply">写入种子库</el-button>
                        <span class="probe-tip">软件每 5 分钟自动跑一次同样的纳管流程；这里是立即手动触发。写入后这些种子才进做种体积、今日下载计费，并受限速与删种/保种规则管理</span>
                    </div>

                    <div class="probe-hint">
                        识别方式：读每颗种子 <b>.torrent</b> 里的 comment（PT 站通常写的就是详情页地址）→ 解析出站点与种子 ID → 读详情页补促销、免费截止、H&amp;R。
                        comment 里没有链接时，用 tracker 域名匹配已配置站点，再按种子名到站内搜索；仍拿不到 ID 的会列在下面，需要站点配置或手动处理。
                        定时任务对「认不出 / 失败」的种子会退避（6 小时内不重试、连续 5 次失败后不再自动重试），本页的「重新扫描」不受这个限制。
                    </div>

                    <template v-if="qbsResult">
                        <div class="probe-stats">
                            <div class="probe-stat">
                                <div class="probe-stat-k">本次识别</div>
                                <div class="probe-stat-v">
                                    <el-tag size="small" type="success" effect="plain">可补齐 {{ qbsResult.ready }}</el-tag>
                                    <el-tag size="small" type="success">已写入 {{ qbsResult.applied }}</el-tag>
                                    <el-tag size="small" type="danger" effect="plain">待处理 {{ qbsResult.blocked }}</el-tag>
                                    <el-tag size="small" type="info">失败 {{ qbsResult.failed }}</el-tag>
                                </div>
                            </div>
                            <div class="probe-stat">
                                <div class="probe-stat-k">下载位影响</div>
                                <div class="probe-stat-v">
                                    <span class="probe-stat-note" style="display:block;">
                                        写入前：{{ qbsResult.recognized }} 颗受管 · 未识别 {{ qbsResult.unknown }} 颗不占下载位
                                    </span>
                                    <span class="probe-stat-note" style="display:block;">
                                        写入后：未完成的种子会计入「下载位」上限，达到上限自动停止加种
                                    </span>
                                </div>
                            </div>
                        </div>

                        <el-table
                            :data="qbsResult.items"
                            size="small"
                            border
                            max-height="calc(100vh - 420px)"
                            class="probe-table">
                            <el-table-column type="index" width="46" label="#" />
                            <el-table-column prop="name" label="种子名" min-width="300" show-overflow-tooltip />
                            <el-table-column prop="site" label="站点" width="110">
                                <template #default="{ row }">{{ row.site || '—' }}</template>
                            </el-table-column>
                            <el-table-column prop="torrent_id" label="种子 ID" width="92">
                                <template #default="{ row }">{{ row.torrent_id || '—' }}</template>
                            </el-table-column>
                            <el-table-column prop="source" label="识别来源" width="112">
                                <template #default="{ row }">{{ row.source || '—' }}</template>
                            </el-table-column>
                            <el-table-column label="促销" width="96">
                                <template #default="{ row }">{{ qbsPromoText(row) }}</template>
                            </el-table-column>
                            <el-table-column label="体积" width="100">
                                <template #default="{ row }">{{ qbsSizeText(row) }}</template>
                            </el-table-column>
                            <el-table-column label="免费剩余" width="106">
                                <template #default="{ row }">
                                    <span :class="{ 'probe-expired': row.free_left_hours !== null && row.free_left_hours <= 0 }">
                                        {{ qbsLeftText(row.free_left_hours) }}
                                    </span>
                                </template>
                            </el-table-column>
                            <el-table-column label="H&amp;R" width="104">
                                <template #default="{ row }">{{ qbsHrText(row) }}</template>
                            </el-table-column>
                            <el-table-column label="状态" width="126">
                                <template #default="{ row }">
                                    <el-tag size="small" :type="qbsMeta(row.status).type">{{ qbsMeta(row.status).text }}</el-tag>
                                </template>
                            </el-table-column>
                            <el-table-column prop="message" label="说明" min-width="180" show-overflow-tooltip />
                        </el-table>
                    </template>
                    <el-empty v-else-if="!qbsBusy && !qbsError" description="还没有结果，点「重新扫描」开始" />
                </div>
            </el-drawer>

            <el-drawer v-model="probeOpen" size="82%" :destroy-on-close="false" class="probe-drawer">
                <template #header>
                    <div class="probe-head">
                        <div class="probe-title">模拟抓取 · {{ probeSite && probeSite.name }}</div>
                        <div class="probe-sub" v-if="probeResult">
                            来源 {{ probeResult.mode === 'rss' ? 'RSS + 详情页核对' : probeResult.mode === 'page' ? '站点列表页' : probeResult.mode }}
                            <template v-if="probeResult.list_promo_fallback">（含列表页兜底）</template>
                            · 抓到 {{ probeResult.count }} 条
                            <template v-if="probeResult.sample && probeResult.sample > probeResult.count">（按 {{ probeResult.sample }} 条取样）</template>
                            · 按刷流设置通过 {{ probeResult.passed }} 条
                            · 耗时 {{ probeResult.elapsed }}s
                        </div>
                    </div>
                </template>

                <div class="probe-body" v-loading="probeBusy" element-loading-text="正在抓取，RSS 模式会逐条核对详情页…">
                    <el-alert v-if="probeError" :title="probeError" type="error" show-icon :closable="false" style="margin-bottom:12px;" />

                    <div class="probe-toolbar">
                        <span class="probe-label">最多抓</span>
                        <el-input-number v-model="probeLimit" :min="5" :max="100" :step="5" size="small" controls-position="right" style="width:110px;" />
                        <span class="probe-label">条</span>
                        <el-button size="small" type="primary" :loading="probeBusy" @click="runProbe">重新抓取</el-button>
                        <span class="probe-tip">只读测试：不写种子库、不加进下载器、不改配置</span>
                    </div>

                    <template v-if="probeResult">
                        <div class="probe-stats">
                            <div class="probe-stat">
                                <div class="probe-stat-k">促销分布</div>
                                <div class="probe-stat-v">
                                    <el-tag v-for="(n, k) in probeResult.promotions" :key="k" size="small" style="margin:0 6px 4px 0;">
                                        {{ k === 'free' ? '免费' : k === 'free_2x' ? '2X免费' : k === '2x' ? '2X上传' : k === 'half_down' ? '50%下载' : k === 'refund' ? '返还' : k === 'none' ? '无促销' : k }} × {{ n }}
                                    </el-tag>
                                </div>
                            </div>
                            <div class="probe-stat">
                                <div class="probe-stat-k">免费剩余</div>
                                <div class="probe-stat-v">
                                    <el-tag size="small" type="danger" effect="plain">已过期 {{ probeResult.free.expired }}</el-tag>
                                    <el-tag size="small" type="warning" effect="plain">不足 1h {{ probeResult.free.lt1h }}</el-tag>
                                    <el-tag size="small" type="warning">1–6h {{ probeResult.free.h1_6 }}</el-tag>
                                    <el-tag size="small" type="success" effect="plain">6h 以上 {{ probeResult.free.gt6h }}</el-tag>
                                    <el-tag size="small" type="info">无截止时间 {{ probeResult.free.none }}</el-tag>
                                </div>
                            </div>
                            <div class="probe-stat">
                                <div class="probe-stat-k">按刷流设置会被拦</div>
                                <div class="probe-stat-v">
                                    <span v-if="!Object.keys(probeResult.reasons).length" class="probe-ok">全部通过</span>
                                    <el-tag v-for="(n, k) in probeResult.reasons" :key="k" size="small" type="danger" effect="plain" style="margin:0 6px 4px 0;">{{ k }} × {{ n }}</el-tag>
                                </div>
                                <div class="probe-stat-note">
                                    促销 {{ (probeResult.filter.promotions || []).join(' / ') || '未限制' }}
                                    · 排除 H&amp;R {{ probeResult.filter.exclude_hr ? '是' : '否' }}
                                    · 免费期需 ≥ {{ probeResult.filter.min_free_hours }} 小时
                                </div>
                            </div>
                        </div>

                        <div class="probe-hint">
                            「刷流判定」只复算促销、H&amp;R、免费剩余时长三项，与正式抓种同一口径；体积、做种数、发布时间在挑种下载时生效，表里已列出，可自行核对。
                            <template v-if="probeResult.mode === 'rss'">
                                RSS 模式实际条数上限由 RSS 地址里的 <b>rows</b> 参数决定，想一次多看几条就把 rows 调大。
                            </template>
                        </div>

                        <el-table
                            :data="probeResult.items"
                            size="small"
                            border
                            max-height="calc(100vh - 430px)"
                            class="probe-table">
                            <el-table-column type="index" width="46" label="#" />
                            <el-table-column prop="name" label="种子名" min-width="300" show-overflow-tooltip />
                            <el-table-column label="促销" width="92">
                                <template #default="{ row }">
                                    <el-tag size="small" :type="row.promotion === 'free' ? 'success' : row.promotion === 'free_2x' ? 'warning' : 'info'">
                                        {{ row.promotion === 'free' ? '免费' : row.promotion === 'free_2x' ? '2X免费' : row.promotion === '2x' ? '2X上传' : row.promotion === 'half_down' ? '50%下载' : row.promotion === 'refund' ? '返还' : row.promotion === 'none' ? '无促销' : row.promotion }}
                                    </el-tag>
                                </template>
                            </el-table-column>
                            <el-table-column label="体积" width="104">
                                <template #default="{ row }">{{ probeSizeText(row) }}</template>
                            </el-table-column>
                            <el-table-column label="做种 / 下载" width="110">
                                <template #default="{ row }">
                                    <span class="probe-seed">{{ row.seeders }}</span> / <span class="probe-leech">{{ row.leechers }}</span>
                                </template>
                            </el-table-column>
                            <el-table-column prop="created" label="发布时间" width="140" />
                            <el-table-column label="免费剩余" width="112">
                                <template #default="{ row }">
                                    <span :class="{ 'probe-expired': row.free_left_hours !== null && row.free_left_hours <= 0 }">
                                        {{ probeLeftText(row.free_left_hours) }}
                                    </span>
                                </template>
                            </el-table-column>
                            <el-table-column label="H&amp;R" width="92">
                                <template #default="{ row }">
                                    <span v-if="row.hit_and_run">是{{ row.hr_hours ? ' · ' + row.hr_hours + 'h' : '' }}</span>
                                    <span v-else>否</span>
                                </template>
                            </el-table-column>
                            <el-table-column prop="score" label="评分" width="76" />
                            <el-table-column label="刷流判定" width="118">
                                <template #default="{ row }">
                                    <el-tag v-if="row.allowed" size="small" type="success">可加种</el-tag>
                                    <el-tag v-else size="small" type="danger" effect="plain">{{ row.reason }}</el-tag>
                                </template>
                            </el-table-column>
                        </el-table>
                    </template>
                    <el-empty v-else-if="!probeBusy && !probeError" description="还没有结果，点「重新抓取」开始" />
                </div>
            </el-drawer>
        </div>
    `,
});


