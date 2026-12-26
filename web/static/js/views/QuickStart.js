import { defineComponent, ref, computed, onMounted } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage, ElMessageBox } from 'element-plus';
import { api } from '../api.js';

export default defineComponent({
    name: 'QuickStart',
    setup() {
        const router = useRouter();
        const summary = ref({
            sites: { total: 0, cookie_ok: 0 },
            downloaders: { total: 0, alias: '' },
            brush: { preset_id: '', preset_name: '', matched: false, params: 0 },
            steps: [],
        });
        const presets = ref([]);
        const selectedId = ref('');
        const loading = ref(false);
        const importing = ref('');
        const savingId = ref('');
        const renamingId = ref('');
        const importingFileId = ref('');
        const exportingId = ref('');
        const importTarget = ref(null);
        const importFileInput = ref(null);
        const preview = ref(null);
        const previewVisible = ref(false);
        const previewLoading = ref(false);

        const pending = computed(() => (summary.value.steps || []).filter(s => !s.done));
        const appliedId = computed(() => (summary.value.brush && summary.value.brush.preset_id) || '');
        const builtinCount = computed(() => presets.value.filter(p => !p.custom).length);
        const customCount = computed(() => presets.value.filter(p => p.custom).length);
        const heroTitle = computed(() => {
            if (!summary.value.sites.total) return '先加你自己的站点，再套刷流参数';
            if (!summary.value.brush.matched) return '选一套参数，3 分钟跑起来';
            return '刷流参数已就位，按需微调';
        });

        async function load() {
            loading.value = true;
            try {
                const [s, p] = await Promise.all([
                    api.get('/api/quickstart/summary'),
                    api.get('/api/presets'),
                ]);
                summary.value = s;
                presets.value = p.presets || [];
                selectedId.value = (s.brush && s.brush.preset_id) || '';
            } catch (e) {
                ElMessage.error(e.message || '加载失败');
            } finally {
                loading.value = false;
            }
        }

        function selectPack(pack) {
            selectedId.value = pack.id;
        }

        async function openPreview(pack) {
            if (pack.empty) {
                ElMessage.info('这个自定义位还没有保存参数，先点「保存当前参数」');
                return;
            }
            selectedId.value = pack.id;
            previewLoading.value = true;
            try {
                preview.value = await api.post(`/api/presets/${pack.id}/preview`, {});
                previewVisible.value = true;
            } catch (e) {
                ElMessage.error(e.message || '预览失败');
            } finally {
                previewLoading.value = false;
            }
        }

        async function doImport(pack, skipConfirm = false) {
            if (pack.empty) {
                ElMessage.info('这个自定义位还没有保存参数，先点「保存当前参数」');
                return;
            }
            selectedId.value = pack.id;
            if (!skipConfirm) {
                try {
                    await ElMessageBox.confirm(
                        `会覆盖刷流配置里的促销、体积、做种、删种条件等参数；站点、下载器、保存目录、分类名不受影响。是否继续？`,
                        `套用「${pack.name}」`,
                        { type: 'warning', confirmButtonText: '套用参数', cancelButtonText: '取消' }
                    );
                } catch {
                    return;
                }
            }
            importing.value = pack.id;
            try {
                const res = await api.post(`/api/presets/${pack.id}/import`, {});
                const changed = res.changed ? `更新 ${res.changed} 项` : '当前配置本来就一致';
                // 套餐里的越界值（如刷流间隔填 1、下载位填 0）由后端夹到边界后写入，
                // 提示里要说清，别让人以为填进去的就是生效值
                const clampNote = res.clamped && res.clamped.length
                    ? `；${res.clamped.join('、')} 超出允许范围，已按边界执行`
                    : '';
                // 文本参数也会被规范化（如做种人数填 0 = 不限制，落盘为空值），一起说明
                const normNote = res.normalized && res.normalized.length
                    ? `；以下参数按规则规范化：${res.normalized.join('、')}`
                    : '';
                ElMessage.success(`已套用「${res.preset.name}」：${changed}（共 ${res.total} 项）${clampNote}${normNote}`);
                await load();
                if (previewVisible.value) previewVisible.value = false;
            } catch (e) {
                ElMessage.error(e.message || '套用失败');
            } finally {
                importing.value = '';
            }
        }

        async function saveCustom(pack) {
            const defaultName = pack.empty ? `自定义套餐 ${pack.slot}` : (pack.name || `自定义套餐 ${pack.slot}`);
            let value;
            try {
                const ret = await ElMessageBox.prompt(
                    '会把当前已保存的刷流配置写入这个位置，之后可预览、应用或用新参数覆盖。站点、下载器、保存目录不会受影响。',
                    pack.empty ? '保存当前参数' : `覆盖「${pack.name}」`,
                    {
                        confirmButtonText: '保存',
                        cancelButtonText: '取消',
                        inputValue: defaultName,
                        inputValidator: (v) => (v && v.trim() ? true : '名称不能为空'),
                    }
                );
                value = ret.value.trim();
            } catch (e) {
                if (e === 'cancel' || e === 'close') return;
                ElMessage.error(e.message || '保存失败');
                return;
            }
            savingId.value = pack.id;
            try {
                const res = await api.post(`/api/presets/custom/${pack.slot}/save`, { name: value });
                ElMessage.success(`已保存自定义套餐「${res.preset.name}」`);
                selectedId.value = `custom-${pack.slot}`;
                await load();
            } catch (e) {
                ElMessage.error(e.message || '保存失败');
            } finally {
                savingId.value = '';
            }
        }

        async function renameCustom(pack) {
            let value;
            try {
                const ret = await ElMessageBox.prompt(
                    '只修改显示名称，不会改变这个位置里保存的刷流参数。',
                    `修改「${pack.name}」的名称`,
                    {
                        confirmButtonText: '保存',
                        cancelButtonText: '取消',
                        inputValue: pack.name || `自定义套餐 ${pack.slot}`,
                        inputValidator: (v) => (v && v.trim() ? true : '名称不能为空'),
                    }
                );
                value = ret.value.trim();
            } catch (e) {
                if (e === 'cancel' || e === 'close') return;
                ElMessage.error(e.message || '改名失败');
                return;
            }
            if (value === pack.name) return;
            renamingId.value = pack.id;
            try {
                const res = await api.post(`/api/presets/custom/${pack.slot}/rename`, { name: value });
                ElMessage.success(`已改名为「${res.preset.name}」`);
                selectedId.value = `custom-${pack.slot}`;
                await load();
            } catch (e) {
                ElMessage.error(e.message || '改名失败');
            } finally {
                renamingId.value = '';
            }
        }

        async function clearCustom(pack) {
            try {
                await ElMessageBox.confirm(
                    `会清空「${pack.name}」，但这个位置还能继续保存新参数。`,
                    '清空自定义套餐',
                    { type: 'warning', confirmButtonText: '清空', cancelButtonText: '取消' }
                );
            } catch {
                return;
            }
            try {
                await api.delete(`/api/presets/custom/${pack.slot}`);
                ElMessage.success('自定义位已清空');
                await load();
            } catch (e) {
                ElMessage.error(e.message || '清空失败');
            }
        }

        function safeFilePart(value) {
            return String(value || '自定义套餐')
                .replace(/[\\/:*?"<>|\r\n]/g, '_')
                .replace(/\s+/g, ' ')
                .trim()
                .slice(0, 40) || '自定义套餐';
        }

        function downloadJson(data, filename) {
            const blob = new Blob([JSON.stringify(data, null, 2)], {
                type: 'application/json;charset=utf-8',
            });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        }

        function chooseImport(pack) {
            importTarget.value = pack;
            const input = importFileInput.value;
            if (!input) return;
            input.value = '';
            input.click();
        }

        async function onImportFile(event) {
            const input = event.target;
            const file = input.files && input.files[0];
            input.value = '';
            const pack = importTarget.value;
            if (!file || !pack) return;
            if (file.size > 1024 * 1024) {
                ElMessage.error('文件太大，自定义套餐文件一般不到 10 KiB');
                return;
            }
            let data;
            try {
                data = JSON.parse(await file.text());
            } catch {
                ElMessage.error('文件不是有效的 JSON');
                return;
            }
            if (!data || data.format !== 'ptbrush-custom-preset' || !data.brush || typeof data.brush !== 'object') {
                ElMessage.error('这不是 PTBrush 自定义套餐文件');
                return;
            }
            const name = String(data.name || '').trim();
            if (!name) {
                ElMessage.error('自定义套餐文件里没有名称');
                return;
            }
            try {
                await ElMessageBox.confirm(
                    pack.empty
                        ? `将把「${name}」导入到「自定义套餐 ${pack.slot}」。只写这个自定义位，不改当前刷流配置。`
                        : `会用「${name}」覆盖当前「${pack.name}」。只写这个自定义位，不改当前刷流配置。`,
                    pack.empty ? '导入自定义套餐' : '覆盖自定义套餐',
                    { type: pack.empty ? 'info' : 'warning', confirmButtonText: '导入', cancelButtonText: '取消' }
                );
            } catch {
                return;
            }
            importingFileId.value = pack.id;
            try {
                const res = await api.post(`/api/presets/custom/${pack.slot}/import`, {
                    name,
                    brush: data.brush,
                });
                ElMessage.success(`已导入自定义套餐「${res.preset.name}」`);
                selectedId.value = `custom-${pack.slot}`;
                await load();
            } catch (e) {
                ElMessage.error(e.message || '导入失败');
            } finally {
                importingFileId.value = '';
            }
        }

        async function exportCustom(pack) {
            if (pack.empty) {
                ElMessage.info('这个自定义位还没有保存参数，先保存再导出');
                return;
            }
            exportingId.value = pack.id;
            try {
                const data = await api.get(`/api/presets/custom/${pack.slot}/export`);
                const filename = `PTBrush-${safeFilePart(data.name)}.json`;
                downloadJson(data, filename);
                ElMessage.success(`已导出「${data.name}」`);
            } catch (e) {
                ElMessage.error(e.message || '导出失败');
            } finally {
                exportingId.value = '';
            }
        }

        function go(to) {
            if (to) router.push(to);
        }

        onMounted(load);
        return {
            summary, presets, selectedId, appliedId, loading, importing, savingId, renamingId, importingFileId, exportingId,
            importFileInput, preview, previewVisible, previewLoading,
            pending, heroTitle, builtinCount, customCount, load, selectPack, openPreview, doImport, saveCustom, renameCustom, clearCustom,
            chooseImport, onImportFile, exportCustom, go,
        };
    },
    template: `
        <div class="sites-page qs-page" v-loading="loading">
            <input ref="importFileInput" type="file" accept=".json,application/json" class="qs-file-input"
                @change="onImportFile">
            <div class="sites-header">
                <div>
                    <div class="sites-title">快速开始</div>
                    <div class="sites-sub">
                        三套内置套餐，另留三个自定义位；都只改「刷流配置」里的简单参数。
                    </div>
                </div>
                <el-button @click="load">刷新</el-button>
            </div>

            <div class="qs-hero">
                <div class="qs-hero-main">
                    <div class="qs-kicker">QUICK START</div>
                    <div class="qs-h1">{{ heroTitle }}</div>
                    <div class="qs-p">
                        不绑站点，也不碰你的下载器和保存目录。选一套内置套餐快速起步，或者把当前刷流参数
                        存进三个自定义位；促销、体积、做种、删种条件一次填好，后面还能逐项微调。
                    </div>
                </div>
                <div class="qs-stats">
                    <div class="qs-stat"><b>{{ summary.downloaders.total }}</b><span>下载器</span></div>
                    <div class="qs-stat"><b>{{ summary.sites.total }}</b><span>你添加的站点</span></div>
                    <div class="qs-stat"><b class="qs-stat-text">{{ summary.brush.preset_name || '未套用' }}</b><span>当前套餐</span></div>
                </div>
            </div>

            <div class="qs-section-head">
                <div class="qs-h2">选择一套套餐 <span class="qs-muted">内置 {{ builtinCount }} 套 + 自定义 {{ customCount }} 位</span></div>
                <div class="qs-muted">蓝框是当前已生效的套餐；浅色框是你正在查看的套餐</div>
            </div>

            <div class="qs-packs">
                <div class="qs-pack" v-for="p in presets" :key="p.id"
                    :class="{ active: appliedId === p.id, selected: selectedId === p.id && appliedId !== p.id, empty: p.empty }"
                    @click="selectPack(p)">
                    <div class="qs-pack-head">
                        <div class="qs-pack-h">{{ p.name }}</div>
                        <div class="qs-pack-actions" v-if="p.custom">
                            <button type="button" class="qs-icon-btn" title="导入自定义套餐（从别人分享的 JSON 文件）"
                                aria-label="导入自定义套餐" :disabled="importingFileId === p.id"
                                @click.stop="chooseImport(p)">
                                <svg viewBox="0 0 24 24" aria-hidden="true">
                                    <path d="M14 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h8" fill="none" stroke="currentColor"
                                        stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"></path>
                                    <path d="M3 12h11M11 9l3 3-3 3" fill="none" stroke="currentColor"
                                        stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"></path>
                                </svg>
                            </button>
                            <button type="button" class="qs-icon-btn"
                                :title="p.empty ? '先保存参数再导出' : '导出自定义套餐（生成可分享的 JSON 文件）'"
                                aria-label="导出自定义套餐" :disabled="p.empty || exportingId === p.id"
                                @click.stop="exportCustom(p)">
                                <svg viewBox="0 0 24 24" aria-hidden="true">
                                    <path d="M4 19c0-6 5-10 13-10" fill="none" stroke="currentColor"
                                        stroke-width="1.8" stroke-linecap="round"></path>
                                    <path d="M12 4l5 5-5 5" fill="none" stroke="currentColor"
                                        stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"></path>
                                </svg>
                            </button>
                            <el-button v-if="!p.empty" link type="danger" size="small"
                                @click.stop="clearCustom(p)">清空</el-button>
                        </div>
                    </div>
                    <div class="qs-pack-p">{{ p.desc }}</div>
                    <div class="qs-chips">
                        <span class="qs-chip" :class="p.custom ? 'custom' : 'blue'">{{ p.custom ? '自定义' : '内置' }}</span>
                        <span class="qs-chip" v-if="!p.custom">不绑站点</span>
                        <span class="qs-chip" v-if="p.empty">空位</span>
                        <span class="qs-chip" v-if="!p.empty">参数 {{ p.params }} 项</span>
                        <span class="qs-chip" v-for="(h, i) in (p.highlights || [])" :key="i">{{ h }}</span>
                    </div>
                    <div class="qs-acts" v-if="!p.empty">
                        <el-button type="primary" :loading="importing === p.id" @click.stop="doImport(p)">
                            应用
                        </el-button>
                        <el-button :loading="previewLoading" @click.stop="openPreview(p)">预览</el-button>
                    </div>
                    <div class="qs-acts qs-acts-sub" v-if="p.custom && !p.empty">
                        <el-button link type="primary" :loading="renamingId === p.id" @click.stop="renameCustom(p)">
                            改名
                        </el-button>
                        <el-button link type="primary" :loading="savingId === p.id" @click.stop="saveCustom(p)">
                            用当前参数覆盖
                        </el-button>
                    </div>
                    <div class="qs-acts" v-if="p.empty">
                        <el-button type="primary" plain :loading="savingId === p.id" @click.stop="saveCustom(p)">
                            保存当前参数
                        </el-button>
                    </div>
                </div>
            </div>

            <el-row :gutter="16" class="qs-lower">
                <el-col :xs="24" :md="14">
                    <el-card shadow="hover">
                        <template #header>
                            <div class="qs-card-h">
                                <span>应用之后会发生什么</span>
                                <el-tag size="small" type="success">不写你的数据</el-tag>
                            </div>
                        </template>
                        <div class="qs-steps">
                            <div class="qs-step" v-for="(s, i) in [
                                { t: '站点不用先凑齐', d: '加 1 个还是 30 个都行；认识的站自动带出解析器和免费口径，不认识的站手填域名也能用。', tag: '按你的来' },
                                { t: '套餐直接改刷流配置', d: '只覆盖促销、体积、做种人数、删种条件、检查间隔这些数值，保存后立即生效。', tag: '' },
                                { t: '数值随时能逐项微调', d: '套用后去「刷流配置」改任意一项，保存就生效；套餐只是帮你填一套起步值。', tag: '' },
                                { t: '低速上传删除独立开关', d: '内置「大硬盘盒子」默认打开低速上传持续就删；另外两套内置默认关闭，自定义位按你保存时的状态还原。', tag: '低速上传' },
                            ]" :key="i">
                                <div class="qs-num">{{ i + 1 }}</div>
                                <div class="qs-step-body">
                                    <div class="qs-step-h">{{ s.t }} <el-tag v-if="s.tag" size="small" type="warning" effect="plain">{{ s.tag }}</el-tag></div>
                                    <div class="qs-step-p">{{ s.d }}</div>
                                </div>
                            </div>
                        </div>
                    </el-card>
                </el-col>
                <el-col :xs="24" :md="10">
                    <el-card shadow="hover" class="qs-todo-card">
                        <template #header>
                            <div class="qs-card-h">
                                <span>还差 {{ pending.length }} 步就能跑</span>
                                <el-tag size="small" type="warning" effect="plain">{{ pending.length }} 项待办</el-tag>
                            </div>
                        </template>
                        <div class="qs-todo">
                            <div class="qs-todo-row" v-for="s in summary.steps" :key="s.key" @click="go(s.to)">
                                <span class="qs-dot" :class="{ ok: s.done }"></span>
                                <b>{{ s.label }}</b>
                                <span class="qs-todo-detail">{{ s.detail }}</span>
                            </div>
                        </div>
                        <div class="qs-note">
                            不知道 Cookie 怎么取？站点卡片上有「获取 Cookie」按钮，会打开站点登录页并在你登录后自动回填。
                        </div>
                    </el-card>
                </el-col>
            </el-row>

            <el-dialog v-model="previewVisible" title="参数预览" width="640px">
                <div v-if="preview">
                    <div class="qs-preview-line">
                        将更新 <b>{{ preview.changed }}</b> 项，共 <b>{{ preview.total }}</b> 项刷流参数。
                        站点、下载器、保存目录、工作时间和 qBittorrent 分类名都会保留。
                    </div>
                    <div class="qs-preview-empty" v-if="!preview.items.length">
                        当前刷流配置已经和「{{ preview.preset.name }}」一致，应用不会改动任何参数。
                    </div>
                    <div class="qs-preview-list" v-else>
                        <div class="qs-preview-row" v-for="(it, i) in preview.items" :key="i">
                            <span class="qs-preview-name">{{ it.label }}</span>
                            <span class="qs-preview-old">{{ it.current }}</span>
                            <span class="qs-preview-arrow">→</span>
                            <span class="qs-preview-new">{{ it.target }}</span>
                        </div>
                    </div>
                </div>
                <template #footer>
                    <el-button @click="previewVisible = false">取消</el-button>
                    <el-button type="primary" :disabled="!preview || !preview.changed"
                        @click="doImport({ id: preview.preset.id, name: preview.preset.name }, true)">
                        应用这些参数
                    </el-button>
                </template>
            </el-dialog>
        </div>
    `,
});
