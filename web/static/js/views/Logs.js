import { defineComponent, ref, computed, onMounted, onBeforeUnmount, nextTick } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../api.js';

/**
 * 运行日志页。
 *
 * 读容器里 loguru 写的 ptbrush.log（跟 data 目录一起挂载），
 * 抓种、加种、清理、站点刷新这些动作都会落在里面。
 * 支持按级别 / 关键字过滤，也可以开自动刷新盯着看。
 */

const LEVELS = [
    { value: 'ALL', label: '全部级别' },
    { value: 'INFO', label: 'INFO' },
    { value: 'SUCCESS', label: 'SUCCESS' },
    { value: 'WARNING', label: 'WARNING' },
    { value: 'ERROR', label: 'ERROR' },
    { value: 'CRITICAL', label: 'CRITICAL' },
];

const LINE_OPTIONS = [100, 300, 500, 1000, 2000];

function humanSize(n) {
    const v = Number(n) || 0;
    if (v < 1024) return `${v} B`;
    if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KiB`;
    return `${(v / 1024 / 1024).toFixed(2)} MiB`;
}

export default defineComponent({
    name: 'Logs',
    setup() {
        const lines = ref(300);
        const level = ref('ALL');
        const keyword = ref('');
        const auto = ref(true);
        const loading = ref(false);
        const rows = ref([]);
        const meta = ref({});
        // 当前看的日志文件。loguru 每 10MB 轮转一次并留三天，出事之后最想看的
        // 往往是上一个文件；以前只读最新那份，历史文件在界面上完全够不着。
        // 后端 /api/logs 的返回里本来就带着 files 列表（旧接口 /api/logs/files 是重复的），
        // 这里直接用返回值渲染下拉，不多打一次请求。
        const file = ref('');
        const viewBox = ref(null);
        let timer = null;

        const levels = LEVELS;
        const lineOptions = LINE_OPTIONS;
        const files = computed(() => (meta.value && meta.value.files) || []);

        const toolbarStyle = {
            background: '#fff',
            border: '1px solid #e8eefb',
            borderRadius: '14px',
            boxShadow: '0 8px 22px rgba(31, 71, 140, .05)',
            padding: '12px 16px',
            marginBottom: '14px',
        };

        const logBoxStyle = {
            background: 'linear-gradient(180deg, #0b1120, #0a0f1c)',
            border: '1px solid #1b2740',
            borderRadius: '14px',
            boxShadow: 'inset 0 1px 0 rgba(148, 190, 255, .06), 0 10px 26px rgba(11, 17, 32, .18)',
            padding: '12px 0',
            maxHeight: 'calc(100vh - 300px)',
            minHeight: '260px',
            overflow: 'auto',
        };

        function levelColor(lv) {
            const map = {
                ERROR: '#ff6b6b',
                CRITICAL: '#ff4d4f',
                WARNING: '#ffb020',
                SUCCESS: '#35c46f',
                DEBUG: '#8b95a8',
                TRACE: '#8b95a8',
            };
            return map[lv] || '#d7dde8';
        }

        function scrollToBottom() {
            nextTick(() => {
                const el = viewBox.value;
                if (el) el.scrollTop = el.scrollHeight;
            });
        }

        function nearBottom() {
            const el = viewBox.value;
            // 还没渲染过 / 内容比可视区短，都当成「在底部」
            if (!el) return true;
            return el.scrollHeight - el.scrollTop - el.clientHeight < 40;
        }

        // silent = 后台轮询：不显示整页遮罩、失败也不弹提示。
        // 之前自动刷新走的是普通 load，每 8 秒把 loading 置真一次，页面上那层
        // v-loading 遮罩就跟着盖一遍：正选着日志文字时被拦掉选区、往上翻时滚动条
        // 点不动；后端重启期间还会每 8 秒弹一条「读取日志失败」，满屏都是提示。
        // 自动刷新要的是「悄悄换内容」，遮罩和报错只留给手动刷新。
        async function load(scroll = true, silent = false) {
            // 自动刷新原来固定传 false：用户明明停在底部盯着看，新日志来了也不再跟，
            // 得手动下拉。这里改成「本来就在底部才跟随」，往上翻看历史时依然不打扰。
            const follow = scroll || nearBottom();
            if (!silent) loading.value = true;
            try {
                const query = new URLSearchParams({
                    lines: String(lines.value),
                    level: level.value || '',
                    q: keyword.value || '',
                });
                if (file.value) query.set('file', file.value);
                const res = await api.get(`/api/logs?${query.toString()}`);
                rows.value = (res && res.rows) || [];
                meta.value = res || {};
                // 首次进来或选中的文件已被磁盘清理删掉时，跟到后端实际读的那一份
                if (res && res.file && res.file !== file.value) file.value = res.file;
                if (follow) scrollToBottom();
            } catch (e) {
                if (!silent) ElMessage.error(e.message || '读取日志失败');
            } finally {
                if (!silent) loading.value = false;
            }
        }

        onMounted(() => {
            load(true);
            timer = setInterval(() => {
                if (auto.value && !loading.value) load(false, true);
            }, 8000);
        });

        onBeforeUnmount(() => {
            if (timer) clearInterval(timer);
            timer = null;
        });

        return {
            lines, level, keyword, auto, loading, rows, meta, viewBox, file, files,
            levels, lineOptions, toolbarStyle, logBoxStyle,
            load, levelColor, humanSize,
        };
    },
    template: `
        <div class="sites-page" v-loading="loading">
            <div class="sites-header">
                <div>
                    <div class="sites-title">日志</div>
                    <div class="sites-sub">
                        每 8 秒自动刷新
                    </div>
                </div>
                <div class="sites-actions">
                    <el-switch v-model="auto" active-text="自动刷新" />
                    <el-button :loading="loading" @click="load(true)">刷新</el-button>
                </div>
            </div>

            <div :style="toolbarStyle">
                <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
                    <span style="font-size:13px;color:#606266;">日志文件</span>
                    <el-select v-model="file" style="width:260px;" filterable @change="load(true)">
                        <el-option
                            v-for="f in files"
                            :key="f.name"
                            :label="f.name"
                            :value="f.name">
                            <span style="float:left;">{{ f.name }}</span>
                            <span style="float:right;color:#909399;font-size:12px;">
                                {{ humanSize(f.size) }} · {{ f.updated_at }}
                            </span>
                        </el-option>
                    </el-select>
                    <span style="font-size:13px;color:#606266;">显示行数</span>
                    <el-select v-model="lines" style="width:112px;" @change="load(true)">
                        <el-option v-for="n in lineOptions" :key="n" :label="n + ' 条'" :value="n" />
                    </el-select>
                    <el-select v-model="level" style="width:132px;" @change="load(true)">
                        <el-option v-for="l in levels" :key="l.value" :label="l.label" :value="l.value" />
                    </el-select>
                    <el-input
                        v-model="keyword"
                        placeholder="搜索关键字：站点名 / 种子名 / 错误信息"
                        clearable
                        style="width:280px;"
                        @keyup.enter="load(true)"
                        @clear="load(true)" />
                    <el-button @click="load(true)">查询</el-button>
                </div>
                <div style="font-size:12px;color:#909399;margin-top:8px;">
                    文件 {{ meta.file || '—' }} · {{ humanSize(meta.size) }} · 更新于 {{ meta.updated_at || '—' }}
                    · 命中 {{ meta.matched || 0 }} 条，当前显示最近 {{ rows.length }} 条
                </div>
            </div>

            <div ref="viewBox" :style="logBoxStyle">
                <div v-if="!rows.length" style="color:#8b95a8;padding:16px;">
                    {{ meta.message || '没有匹配的日志' }}
                </div>
                <div
                    v-for="(row, i) in rows"
                    :key="i"
                    :style="{
                        color: levelColor(row.level),
                        whiteSpace: 'pre-wrap',
                        wordBreak: 'break-all',
                        fontFamily: 'Consolas, Courier New, monospace',
                        fontSize: '12.5px',
                        lineHeight: '1.55',
                        padding: '0 12px',
                    }">{{ row.text }}</div>
            </div>
        </div>
    `,
});

