import { defineComponent, ref, computed, watch, reactive, onMounted } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ElMessage, ElMessageBox } from 'element-plus';
import { api } from '../api.js';
import { promotionText } from '../promo.js';

function fmtTime(value) {
    if (!value) return '';
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return String(value).slice(0, 16).replace('T', ' ');
    const pad = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function fmtGiB(value) {
    const n = Number(value || 0);
    return n > 0 ? `${n} GiB` : '不限制';
}

function siteIconUrl(domain) {
    return `/api/sites/icon?domain=${encodeURIComponent(domain)}`;
}

// 后端 /api/share/sites 会带 icon（地址里带图标内容指纹版本号）：优先用它，
// 换完 logo 不用等浏览器缓存过期。只有老接口/没有该字段时才退回自己拼。
function siteIconOf(site) {
    return (site && site.icon) || siteIconUrl(site && site.domain);
}

export default defineComponent({
    name: 'Share',
    setup() {
        const route = useRoute();
        const router = useRouter();

        // 首页是站点列表；带 :domain 才是某个站的参数卡片
        const domain = computed(() => {
            const raw = route.params.domain;
            const value = Array.isArray(raw) ? raw[0] : raw;
            if (!value) return null;
            return value === 'general' ? '' : String(value).toLowerCase();
        });
        const isSites = computed(() => domain.value === null);
        const siteName = computed(() => {
            if (isSites.value) return '';
            const fromQuery = String(route.query.name || '');
            const hit = sites.value.find((s) => s.domain === domain.value);
            return fromQuery || (hit && hit.name) || domain.value || '通用参数';
        });

        // ---- 站点列表 ----
        const sites = ref([]);
        const general = ref(0);
        const sitesLoading = ref(false);
        const sitesError = ref('');
        const siteKeyword = ref('');
        const onlyConfigured = ref(false);
        const iconFailed = reactive(new Set());
        const iconMiss = (s) => iconFailed.has(s.domain);
        const onIconError = (s) => { iconFailed.add(s.domain); };

        const visibleSites = computed(() => {
            const kw = siteKeyword.value.trim().toLowerCase();
            return sites.value
                .filter((s) => {
                    if (onlyConfigured.value && !s.configured) return false;
                    if (!kw) return true;
                    return String(s.name || '').toLowerCase().includes(kw) || s.domain.includes(kw);
                })
                .slice()
                .sort((a, b) => {
                    if (a.configured !== b.configured) return a.configured ? -1 : 1;
                    return String(a.name || a.domain).localeCompare(String(b.name || b.domain), 'zh');
                });
        });
        const siteTotal = computed(() => sites.value.filter((s) => s.count > 0).length);
        const shareTotal = computed(() => sites.value.reduce((sum, s) => sum + Number(s.count || 0), 0) + general.value);

        async function loadSites(attempt) {
            const tried = attempt || 0;
            sitesLoading.value = true;
            sitesError.value = '';
            try {
                const data = await api.get('/api/share/sites');
                sites.value = data.items || [];
                general.value = Number(data.general || 0);
                if (data.error) sitesError.value = data.error;
                if (domain.value) {
                    // 从备用域名进来（如 bj.chddiy.xyz）时归到主域名，名字、图标、发布才对得上
                    const cur = domain.value;
                    const hit = sites.value.find((s) => s.domain === cur)
                        || sites.value.find((s) => (s.aliases || []).includes(cur));
                    if (hit && hit.domain !== cur) {
                        router.replace({ path: `/share/site/${hit.domain}`, query: { name: hit.name } });
                    }
                }
                if (!sites.value.length && tried < 2) {
                    // 刚登录或容器刚重启时可能拿到空数据，退避补两次
                    setTimeout(() => loadSites(tried + 1), 800 * (tried + 1));
                }
            } catch (e) {
                if (tried < 2) {
                    setTimeout(() => loadSites(tried + 1), 800 * (tried + 1));
                    return;
                }
                sitesError.value = e.message || '连不上参数广场';
                sites.value = [];
                general.value = 0;
            } finally {
                sitesLoading.value = false;
            }
        }

        function openSite(site) {
            const name = site ? site.name : '通用参数';
            const key = site ? site.domain : 'general';
            router.push({ path: `/share/site/${key}`, query: { name } });
        }

        // ---- 某个站的参数 ----
        const items = ref([]);
        const total = ref(0);
        const loading = ref(false);
        const loadingMore = ref(false);
        const sort = ref('new');
        const keyword = ref('');
        const failed = ref('');
        const hasMore = computed(() => items.value.length < total.value);
        const PAGE_SIZE = 48;

        function fetchPage(offset) {
            const q = encodeURIComponent(keyword.value.trim());
            const site = encodeURIComponent(domain.value);
            return api.get(`/api/share/list?site=${site}&sort=${sort.value}&q=${q}&limit=${PAGE_SIZE}&offset=${offset}`);
        }

        async function loadList() {
            if (isSites.value) return;
            loading.value = true;
            failed.value = '';
            try {
                const data = await fetchPage(0);
                items.value = data.items || [];
                total.value = Number(data.total || 0);
            } catch (e) {
                failed.value = e.message || '连不上参数广场';
                items.value = [];
                total.value = 0;
            } finally {
                loading.value = false;
            }
        }

        // 一页 48 条，看完再点「加载更多」接着拉。以前写死 limit=48 且不翻页：
        // 页面顶上写着「共 120 套」，下面永远只有 48 张卡，剩下的谁也看不到。
        async function loadMore() {
            if (loadingMore.value || loading.value) return;
            if (items.value.length >= total.value) return;
            loadingMore.value = true;
            try {
                const data = await fetchPage(items.value.length);
                // 翻页期间广场上有人发布/下架会让 offset 错位，按 id 去重：宁少一条，不重复渲染
                const seen = new Set(items.value.map((it) => it.id));
                (data.items || []).forEach((it) => {
                    if (it.id && !seen.has(it.id)) {
                        seen.add(it.id);
                        items.value.push(it);
                    }
                });
                total.value = Number(data.total || total.value);
            } catch (e) {
                ElMessage.error(e.message || '加载更多失败');
            } finally {
                loadingMore.value = false;
            }
        }

        // ---- 详情 / 套用 ----
        const detailVisible = ref(false);
        const detailItem = ref(null);
        const preview = ref(null);
        const detailLoading = ref(false);
        const applying = ref(false);
        const saving = ref(false);
        const slot = ref(1);

        // ---- 发布 ----
        const publishVisible = ref(false);
        const publishSlot = ref(0);
        const publishSite = ref('');
        const publishName = ref('');
        const publishNote = ref('');
        const publishIpPublic = ref(false);
        const publishing = ref(false);
        const presets = ref([]);
        const currentPreset = ref({ id: '', name: '' });

        // 自定义位：名字直接读「快速开始」里用户起的名字，空位也标出来
        const customSlots = computed(() => {
            const customs = presets.value.filter((p) => p.custom).map((p) => ({
                slot: Number(p.slot || String(p.id || '').split('-')[1] || 0),
                name: p.name || '',
                empty: !!p.empty,
            })).filter((s) => s.slot >= 1);
            if (customs.length) return customs;
            return [1, 2, 3].map((s) => ({ slot: s, name: `自定义位 ${s}`, empty: false }));
        });

        const currentSlotName = computed(() => currentPreset.value.name || '');

        async function loadPresets() {
            try {
                const data = await api.get('/api/presets');
                presets.value = data.presets || [];
                const cur = data.current || {};
                currentPreset.value = { id: cur.preset_id || '', name: cur.preset_name || '' };
            } catch (e) {
                presets.value = [];
            }
        }

        const siteOptions = computed(() => {
            const opts = [{ value: 'general', label: '通用（不限站点）' }];
            sites.value
                .slice()
                .sort((a, b) => String(a.name).localeCompare(String(b.name), 'zh'))
                .forEach((s) => opts.push({ value: s.domain, label: s.name === s.domain ? s.domain : `${s.name}（${s.domain}）` }));
            return opts;
        });

        const summaryText = computed(() => {
            if (!detailItem.value) return '';
            return `${detailItem.value.params} 项参数 · 已被套用 ${detailItem.value.imports} 次`;
        });

        const chips = computed(() => {
            const b = (detailItem.value && detailItem.value.brush) || {};
            const out = [];
            if (b.promotions) out.push(promotionText(b.promotions) || '促销');
            if (b.size) out.push(`体积 ${b.size} GiB`);
            if (b.seeder) out.push(/^\d+$/.test(String(b.seeder)) ? `做种 ≤ ${b.seeder}` : `做种 ${b.seeder}`);
            if (b.pubtime) out.push(`${b.pubtime} 分钟内`);
            if (b.exclude_hr) out.push('排除 H&R');
            if (b.max_downloading_torrents !== undefined) out.push(`下载位 ${b.max_downloading_torrents}`);
            if (b.site_quota !== undefined) out.push(`站点配额 ${fmtGiB(b.site_quota)}`);
            if (Number(b.seed_time) > 0) out.push(`做种 ${b.seed_time} 小时删`);
            if (Number(b.seed_time) === 0) out.push('不按做种时长删');
            return out;
        });

        async function openDetail(item) {
            detailItem.value = item;
            preview.value = null;
            detailVisible.value = true;
            detailLoading.value = true;
            try {
                const [detail, diff] = await Promise.all([
                    api.get(`/api/share/detail/${item.id}`),
                    api.post('/api/share/preview', { name: item.name, brush: item.brush }),
                ]);
                detailItem.value = { ...item, ...detail.item };
                preview.value = diff;
            } catch (e) {
                ElMessage.error(e.message || '加载失败');
            } finally {
                detailLoading.value = false;
            }
        }

        async function applyPack() {
            const item = detailItem.value;
            if (!item) return;
            try {
                await ElMessageBox.confirm(
                    '会覆盖刷流配置里的促销、体积、做种、删种条件等参数；站点、下载器、保存目录、分类名不受影响。',
                    `套用「${item.name}」`,
                    { type: 'warning', confirmButtonText: '套用参数', cancelButtonText: '取消' }
                );
            } catch {
                return;
            }
            applying.value = true;
            try {
                const res = await api.post('/api/share/apply', {
                    name: item.name,
                    brush: item.brush,
                    share_id: item.id,
                });
                const changed = res.changed ? `更新 ${res.changed} 项` : '当前配置本来就一致';
                // 广场参数同样会过 validate_config_dict：越界值被夹到边界（刷流间隔 1 → 5）、
                // 文本值被规范化（做种人数 0 → 不限制），这里必须和「快速开始」套用套餐一样说清，
                // 否则用户以为填进去的就是生效值
                const clampNote = res.clamped && res.clamped.length
                    ? `；${res.clamped.join('、')} 超出允许范围，已按边界执行`
                    : '';
                const normNote = res.normalized && res.normalized.length
                    ? `；以下参数按规则规范化：${res.normalized.join('、')}`
                    : '';
                ElMessage.success(`已套用「${item.name}」：${changed}（共 ${res.total} 项）${clampNote}${normNote}`);
                detailVisible.value = false;
                await Promise.all([loadList(), loadPresets()]);
            } catch (e) {
                ElMessage.error(e.message || '套用失败');
            } finally {
                applying.value = false;
            }
        }

        async function saveSlot() {
            const item = detailItem.value;
            if (!item) return;
            const target = customSlots.value.find((s) => s.slot === Number(slot.value));
            if (target && !target.empty) {
                try {
                    await ElMessageBox.confirm(
                        `「${target.name}」里已经有参数，继续会覆盖它。当前刷流配置不受影响。`,
                        '覆盖这个自定义位？',
                        { type: 'warning', confirmButtonText: '覆盖', cancelButtonText: '换一个' }
                    );
                } catch {
                    return;
                }
            }
            saving.value = true;
            try {
                const res = await api.post('/api/share/save', {
                    slot: slot.value,
                    name: item.name,
                    brush: item.brush,
                    share_id: item.id,
                });
                ElMessage.success(`已存到「${res.preset.name || slotLabel(slot.value)}」，当前配置没动`);
                detailVisible.value = false;
                await Promise.all([loadList(), loadPresets()]);
            } catch (e) {
                ElMessage.error(e.message || '保存失败');
            } finally {
                saving.value = false;
            }
        }

        // ---- 发布 ----
        async function openPublish() {
            publishSlot.value = 0;
            // 通用页（domain 为空串）也要显示成「通用（不限站点）」，不能落到占位符
            publishSite.value = domain.value || 'general';
            publishNote.value = '';
            publishIpPublic.value = false;
            if (!sites.value.length) await loadSites();
            if (!presets.value.length) await loadPresets();
            publishName.value = buildPublishName(publishSlot.value);
            publishVisible.value = true;
        }

        function siteLabelForPublish() {
            if (!publishSite.value || publishSite.value === 'general') return '';
            const hit = sites.value.find((s) => s.domain === publishSite.value);
            return hit ? hit.name : publishSite.value;
        }

        function slotLabel(slotValue) {
            const hit = customSlots.value.find((s) => s.slot === Number(slotValue));
            return hit ? hit.name : `自定义位 ${slotValue}`;
        }

        // 名字默认跟着「分享哪套」走：当前配置用当前匹配到的套餐名，自定义位用用户起的名字
        function buildPublishName(slotValue) {
            const site = siteLabelForPublish();
            const tag = slotValue ? slotLabel(slotValue) : (currentPreset.value.name || '刷流参数');
            const full = site ? `${site} · ${tag}` : (tag || '我的刷流参数');
            return full.slice(0, 24);  // 服务端按 24 字截断，先在界面上截，避免看到的和服务端存的不一致
        }

        function onPublishSlotChange(value) {
            publishName.value = buildPublishName(value);
        }

        function onPublishSiteChange() {
            publishName.value = buildPublishName(publishSlot.value);
        }

        async function doPublish() {
            const name = publishName.value.trim();
            if (!name) {
                ElMessage.warning('给这套参数起个名字');
                return;
            }
            publishing.value = true;
            try {
                await api.post('/api/share/publish', {
                    slot: publishSlot.value || null,
                    name,
                    note: publishNote.value.trim(),
                    site: publishSite.value === 'general' ? '' : (publishSite.value || ''),
                    ip_public: publishIpPublic.value,
                });
                ElMessage.success('已分享到参数广场');
                publishVisible.value = false;
                if (isSites.value) await loadSites();
                else await loadList();
            } catch (e) {
                ElMessage.error(e.message || '分享失败');
            } finally {
                publishing.value = false;
            }
        }

        // ---- 我的分享 ----
        const mineVisible = ref(false);
        const mine = ref([]);

        function siteLabelOf(value) {
            if (!value) return '通用';
            const hit = sites.value.find((s) => s.domain === value);
            return hit ? hit.name : value;
        }

        async function openMine() {
            mineVisible.value = true;
            if (!sites.value.length) await loadSites();
            try {
                const data = await api.get('/api/share/mine');
                mine.value = data.items || [];
            } catch (e) {
                ElMessage.error(e.message || '读取失败');
            }
        }

        async function removeMine(item) {
            try {
                await ElMessageBox.confirm(`会从参数广场移除「${item.name}」，别人就下载不到了。`, '删除我的分享', {
                    type: 'warning',
                    confirmButtonText: '删除',
                    cancelButtonText: '取消',
                });
            } catch {
                return;
            }
            try {
                await api.delete(`/api/share/${item.id}`);
                ElMessage.success('已删除');
                mine.value = mine.value.filter((it) => it.id !== item.id);
                if (isSites.value) await loadSites();
                else await loadList();
            } catch (e) {
                ElMessage.error(e.message || '删除失败');
            }
        }

        watch(
            () => route.fullPath,
            () => {
                if (isSites.value) loadSites();
                else loadList();
            }
        );

        onMounted(() => {
            // 站点目录在两种页面上都用得到（站点名、发布下拉），先统一拉一次
            loadSites();
            if (!isSites.value) loadList();
            loadPresets();
        });

        return {
            isSites, domain, siteName, siteIconUrl, siteIconOf,
            sites, general, sitesLoading, sitesError, siteKeyword, onlyConfigured, iconMiss, onIconError,
            visibleSites, siteTotal, shareTotal, loadSites, openSite,
            items, total, loading, sort, keyword, failed, loadList,
            loadingMore, hasMore, loadMore,
            detailVisible, detailItem, preview, detailLoading, applying, saving, slot, customSlots,
            presets, currentSlotName, loadPresets,
            publishVisible, publishSlot, publishSite, publishName, publishNote, publishIpPublic, publishing,
            mineVisible, mine, siteOptions, siteLabelOf,
            summaryText, chips, fmtTime, fmtGiB,
            openDetail, applyPack, saveSlot, openPublish, onPublishSlotChange, onPublishSiteChange, doPublish,
            openMine, removeMine,
        };
    },
    template: `
        <div class="sites-page sh-page" v-loading="isSites ? sitesLoading : loading">
            <div class="sites-header">
                <div>
                    <div class="sites-title">参数广场</div>
                    <div class="sites-sub" v-if="isSites">
                        按站点分区：点一个站进去看别人调好的参数，预览差异后一键套用；自己调顺手了也能分享出去。
                    </div>
                    <div class="sites-sub" v-else>
                        {{ siteName }} 的分享参数，共 {{ total }} 套；套用前会先列出和你当前配置的差异。
                    </div>
                </div>
                <div class="sh-actions">
                    <el-button v-if="!isSites" @click="$router.push('/share')">返回站点列表</el-button>
                    <el-button @click="openMine">我的分享</el-button>
                    <el-button v-if="isSites" @click="loadSites">刷新</el-button>
                    <el-button v-else @click="loadList">刷新</el-button>
                    <el-button type="primary" @click="openPublish">分享我的参数</el-button>
                </div>
            </div>

            <div class="sh-notice">
                <b>只共享刷流参数。</b>
                站点列表、Cookie、API Key、下载器地址、保存目录、qB 分类名都不会上传；提交时会按白名单
                逐项校验，越界的值直接拒绝。分享者 IP 默认打码成 <code>1.2.3.x</code>，
                由分享者自己决定是否公开完整地址。
            </div>

            <!-- 第一页：站点列表 -->
            <template v-if="isSites">
                <el-alert v-if="sitesError" type="warning" :closable="false" show-icon
                    :title="'暂时拉不到每个站的分享数：' + sitesError"
                    description="站点目录来自本机站点库，照常可以点进去看；等网络恢复后点「刷新」补上数字。" />

                <div class="sh-toolbar">
                    <el-input v-model="siteKeyword" size="small" clearable placeholder="搜索站点名称或域名"
                        style="max-width: 280px" />
                    <el-checkbox v-model="onlyConfigured" size="small">只看已配置站点</el-checkbox>
                    <span class="sh-count">共 {{ shareTotal }} 套 · {{ siteTotal }} 个站点有人分享 · 收录 {{ sites.length }} 个站</span>
                </div>

                <div class="sh-site-grid">
                    <div class="sh-site-card sh-site-general" @click="openSite(null)">
                        <div class="sh-site-logo sh-site-logo-text">通</div>
                        <div class="sh-site-main">
                            <div class="sh-site-name">通用参数</div>
                            <div class="sh-site-sub">不绑定站点，任何站都能套</div>
                        </div>
                        <span class="sh-site-count">{{ general }} 套</span>
                    </div>

                    <div class="sh-site-card" v-for="s in visibleSites" :key="s.domain" @click="openSite(s)">
                        <img v-if="!iconMiss(s)" class="sh-site-logo" :src="siteIconOf(s)" :alt="s.name" loading="lazy" decoding="async"
                            @error="onIconError(s)" />
                        <div v-else class="sh-site-logo sh-site-logo-text">{{ String(s.name || s.domain).slice(0, 1) }}</div>
                        <div class="sh-site-main">
                            <div class="sh-site-name">{{ s.name }}</div>
                            <div class="sh-site-sub">
                                {{ s.domain }}<span v-if="s.configured" class="sh-site-tag">已配置</span>
                            </div>
                        </div>
                        <span class="sh-site-count" :class="{ 'is-zero': !s.count }">{{ s.count ? s.count + ' 套' : '暂无' }}</span>
                    </div>
                </div>

                <div v-if="!visibleSites.length && !sitesLoading" class="sh-empty">
                    没有匹配的站点，换个关键词再试试。
                </div>
            </template>

            <!-- 第二页：这个站的参数卡片 -->
            <template v-else>
                <div class="sh-toolbar">
                    <el-radio-group v-model="sort" size="small" @change="loadList">
                        <el-radio-button label="new">最新</el-radio-button>
                        <el-radio-button label="hot">最热</el-radio-button>
                    </el-radio-group>
                    <el-input v-model="keyword" size="small" clearable placeholder="搜索名称或说明"
                        style="max-width: 260px" @keyup.enter="loadList" @clear="loadList" />
                    <span class="sh-count">共 {{ total }} 套</span>
                </div>

                <el-alert v-if="failed" type="error" :closable="false" show-icon
                    :title="failed" description="参数广场走公网接口；本机连不上时不影响刷流，稍后再刷新。" />

                <div v-if="!items.length && !loading && !failed" class="sh-empty">
                    这个站还没有人分享。<template v-if="domain">调好一套本站的参数后点右上角「分享我的参数」，第一个放上来。</template>
                </div>

                <div class="sh-grid">
                    <div class="sh-card" v-for="it in items" :key="it.id" @click="openDetail(it)">
                        <div class="sh-card-head">
                            <div class="sh-card-title">{{ it.name }}</div>
                            <span class="sh-badge">{{ it.params }} 项</span>
                        </div>
                        <div class="sh-card-note" v-if="it.note">{{ it.note }}</div>
                        <div class="sh-card-note sh-muted" v-else>分享者没有写说明</div>
                        <div class="sh-card-meta">
                            <span class="sh-ip" :title="it.ip_public ? '分享者公开了完整地址' : '已打码'">{{ it.ip || '未知来源' }}</span>
                            <span>{{ fmtTime(it.created_at) }}</span>
                            <span>套用 {{ it.imports }} 次</span>
                        </div>
                        <div class="sh-card-acts">
                            <el-button size="small" type="primary" plain @click.stop="openDetail(it)">看参数</el-button>
                        </div>
                    </div>
                </div>

                <div v-if="hasMore" class="sh-more">
                    <el-button :loading="loadingMore" @click="loadMore">加载更多（还有 {{ total - items.length }} 套）</el-button>
                </div>
            </template>

            <el-dialog v-model="detailVisible" :title="detailItem ? detailItem.name : '参数详情'" width="min(680px, 94vw)">
                <div v-if="detailItem" v-loading="detailLoading">
                    <div class="sh-detail-meta">
                        <span>{{ summaryText }}</span>
                        <span class="sh-ip">{{ detailItem.ip }}</span>
                        <span>{{ fmtTime(detailItem.created_at) }}</span>
                        <span v-if="detailItem.client_version">客户端 {{ detailItem.client_version }}</span>
                    </div>
                    <div class="sh-card-note" v-if="detailItem.note">{{ detailItem.note }}</div>
                    <div class="sh-chips">
                        <span class="sh-chip" v-for="(c, i) in chips" :key="i">{{ c }}</span>
                    </div>
                    <div class="sh-preview" v-if="preview">
                        <div class="sh-preview-head">
                            和当前配置相比会改 <b>{{ preview.changed }}</b> 项，共 {{ preview.total }} 组。
                        </div>
                        <div class="sh-preview-empty" v-if="!preview.items.length">
                            这套参数和你现在的刷流配置一致，套用不会改动任何值。
                        </div>
                        <div class="sh-preview-list" v-else>
                            <div class="sh-preview-row" v-for="(row, i) in preview.items" :key="i">
                                <span class="sh-preview-name">{{ row.label }}</span>
                                <span class="sh-preview-old">{{ row.current }}</span>
                                <span class="sh-preview-arrow">→</span>
                                <span class="sh-preview-new">{{ row.target }}</span>
                            </div>
                        </div>
                    </div>
                </div>
                <template #footer>
                    <div class="sh-detail-foot">
                        <div class="sh-slot">
                            存到
                            <el-select v-model="slot" size="small" style="width: 132px">
                                <el-option v-for="s in customSlots" :key="s.slot"
                                    :label="s.name + (s.empty ? '（空位）' : '')" :value="s.slot" />
                            </el-select>
                            <el-button size="small" :loading="saving" @click="saveSlot">只保存</el-button>
                        </div>
                        <div>
                            <el-button @click="detailVisible = false">关闭</el-button>
                            <el-button type="primary" :loading="applying" @click="applyPack">套用到当前配置</el-button>
                        </div>
                    </div>
                </template>
            </el-dialog>

            <el-dialog v-model="publishVisible" title="分享我的参数" width="min(560px, 94vw)">
                <el-form label-width="96px">
                    <el-form-item label="适用站点">
                        <el-select v-model="publishSite" filterable style="width: 100%" placeholder="选一个站，或选通用"
                            @change="onPublishSiteChange">
                            <el-option v-for="opt in siteOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
                        </el-select>
                    </el-form-item>
                    <el-form-item label="分享哪套">
                        <el-select v-model="publishSlot" style="width: 100%" @change="onPublishSlotChange">
                            <el-option :label="currentSlotName ? '当前刷流配置（匹配「' + currentSlotName + '」）' : '当前刷流配置'"
                                :value="0" />
                            <el-option v-for="s in customSlots" :key="s.slot" :disabled="s.empty"
                                :label="s.name + (s.empty ? '（空位）' : '')" :value="s.slot" />
                        </el-select>
                    </el-form-item>
                    <el-form-item label="参数名称">
                        <el-input v-model="publishName" maxlength="24" show-word-limit placeholder="例如：彩虹岛保种 6T" />
                    </el-form-item>
                    <el-form-item label="一句话说明">
                        <el-input v-model="publishNote" maxlength="60" show-word-limit placeholder="可选，例如：只刷免费种，配额 6000 GiB" />
                    </el-form-item>
                    <el-form-item label="公开 IP">
                        <el-switch v-model="publishIpPublic" />
                        <span class="sh-hint">
                            {{ publishIpPublic ? '会显示你现在的出口地址完整内容' : '默认打码，别人只看到 1.2.3.x' }}
                        </span>
                    </el-form-item>
                </el-form>
                <div class="sh-hint sh-hint-block">
                    上传的只有促销、体积、做种、删种条件、配额这类数值；站点和 Cookie 不在白名单里，不会被上传。
                    选「通用」时不绑定站点，谁都能用。
                </div>
                <template #footer>
                    <el-button @click="publishVisible = false">取消</el-button>
                    <el-button type="primary" :loading="publishing" @click="doPublish">分享</el-button>
                </template>
            </el-dialog>

            <el-dialog v-model="mineVisible" title="我的分享" width="min(620px, 94vw)">
                <div class="sh-empty" v-if="!mine.length">本机还没有分享记录。</div>
                <div class="sh-mine-row" v-for="it in mine" :key="it.id">
                    <div class="sh-mine-main">
                        <b>{{ it.name }}</b>
                        <span class="sh-muted">{{ fmtTime(it.created_at) }}</span>
                    </div>
                    <div class="sh-mine-side">
                        <span class="sh-chip sh-chip-mini">{{ siteLabelOf(it.site) }}</span>
                        <span class="sh-muted" v-if="it.note">{{ it.note }}</span>
                        <el-button link type="danger" @click="removeMine(it)">删除</el-button>
                    </div>
                </div>
                <template #footer>
                    <el-button @click="mineVisible = false">关闭</el-button>
                </template>
            </el-dialog>
        </div>
    `,
});