import { defineComponent, reactive, ref, computed, onMounted } from 'vue';
import { ElMessage, ElMessageBox } from 'element-plus';
import { api } from '../api.js';

/**
 * 通知面板（挂在「系统 → 通知」独立页）。
 *
 * 结构参考 MoviePilot 的通知页，但只留三件事：
 * 1. 渠道：类型 → 参数由后端 NOTIFY_CHANNEL_META 驱动，前端不写死任何平台的字段；
 * 2. 事件：每个渠道可以只订自己关心的几类，留空走默认集合；
 * 3. 发送记录：能看到「刚才那条到底发出去没有、失败原因是什么」。
 */
export default defineComponent({
    name: 'NotifyPanel',
    setup() {
        const loading = ref(false);
        const saving = ref(false);
        const loaded = ref(false);
        const testing = ref('');
        const events = ref([]);
        const channelTypes = ref([]);
        const historyRows = ref([]);
        const statusInfo = ref({ pending: 0, sent_last_hour: 0, worker: false });
        const sampleEvent = ref('delete');
        const showSecret = reactive({});

        const form = reactive({
            enabled: false,
            merge_window_minutes: 5,
            max_per_hour: 30,
            quiet_hours: '',
            channels: [],
        });

        const typeMap = computed(() => {
            const map = {};
            (channelTypes.value || []).forEach(t => { map[t.value] = t; });
            return map;
        });

        function fieldsOf(channel) {
            const meta = typeMap.value[channel.type];
            return (meta && meta.fields) || [];
        }

        function labelOf(type) {
            const meta = typeMap.value[type];
            return meta ? meta.label : type;
        }

        function blankChannel(type) {
            const meta = typeMap.value[type];
            return {
                id: `ch${Date.now()}${Math.floor(Math.random() * 1000)}`,
                type,
                name: meta ? meta.label : type,
                enabled: true,
                events: [],
                params: {},
            };
        }

        function addChannel(type) {
            if (!type) return;
            form.channels.push(blankChannel(type));
        }

        // 换渠道类型时把上一个类型的参数丢掉：否则旧账号密码会跟着新渠道一起被保存，
        // 界面上看不见、却会跟着配置和备份到处复制（后端也会再裁一次，这里先做干净）
        function changeType(channel) {
            channel.name = labelOf(channel.type);
            const allowed = {};
            fieldsOf(channel).forEach(f => { allowed[f.key] = true; });
            const kept = {};
            Object.keys(channel.params || {}).forEach(k => {
                if (allowed[k]) kept[k] = channel.params[k];
            });
            channel.params = kept;
        }

        function removeChannel(index) {
            const ch = form.channels[index];
            ElMessageBox.confirm(
                `删除渠道「${ch.name || labelOf(ch.type)}」？保存后才会真正生效。`,
                '删除渠道',
                { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
            ).then(() => {
                form.channels.splice(index, 1);
            }).catch(() => {});
        }

        async function load() {
            loading.value = true;
            try {
                const data = await api.get('/api/notify');
                const n = data.notify || {};
                form.enabled = !!n.enabled;
                form.merge_window_minutes = Number(n.merge_window_minutes ?? 5);
                form.max_per_hour = Number(n.max_per_hour ?? 30);
                form.quiet_hours = n.quiet_hours || '';
                form.channels = (n.channels || []).map(c => ({
                    id: c.id || `ch${Math.random().toString(36).slice(2, 8)}`,
                    type: c.type || '',
                    name: c.name || '',
                    enabled: c.enabled !== false,
                    events: [...(c.events || [])],
                    params: { ...(c.params || {}) },
                }));
                events.value = data.events || [];
                channelTypes.value = data.channel_types || [];
                historyRows.value = data.history || [];
                statusInfo.value = data.status || statusInfo.value;
                loaded.value = true;
            } catch (e) {
                ElMessage.error(e.message || '加载通知配置失败');
            } finally {
                loading.value = false;
            }
        }

        async function save() {
            saving.value = true;
            try {
                const payload = {
                    enabled: !!form.enabled,
                    merge_window_minutes: Number(form.merge_window_minutes) || 0,
                    max_per_hour: Number(form.max_per_hour) || 0,
                    quiet_hours: (form.quiet_hours || '').trim(),
                    channels: form.channels.map(c => ({
                        id: c.id,
                        type: c.type,
                        name: c.name || labelOf(c.type),
                        enabled: !!c.enabled,
                        events: [...(c.events || [])],
                        params: { ...(c.params || {}) },
                    })),
                };
                const res = await api.put('/api/notify', payload);
                ElMessage.success(res?.message || '通知配置已保存');
                await load();
            } catch (e) {
                ElMessage.error(e.message || '保存失败');
            } finally {
                saving.value = false;
            }
        }

        async function testChannel(channel) {
            const key = channel.id;
            testing.value = key;
            try {
                const res = await api.post('/api/notify/test', {
                    channel: {
                        type: channel.type,
                        name: channel.name || labelOf(channel.type),
                        params: { ...(channel.params || {}) },
                    },
                });
                if (res?.ok) ElMessage.success(res.message || '发送成功');
                else ElMessage.error(res?.message || '发送失败');
                await refreshHistory();
            } catch (e) {
                ElMessage.error(e.message || '测试失败');
            } finally {
                testing.value = '';
            }
        }

        async function sendSample() {
            if (!form.enabled) {
                ElMessage.warning('先打开通知总开关并保存，样例才会走已保存的渠道');
                return;
            }
            try {
                const res = await api.post('/api/notify/sample', { event: sampleEvent.value });
                if (res?.ok) ElMessage.success('样例已发送');
                else ElMessage.error(res?.message || '样例发送失败');
                await refreshHistory();
            } catch (e) {
                ElMessage.error(e.message || '样例发送失败');
            }
        }

        async function refreshHistory() {
            try {
                const data = await api.get('/api/notify/history?limit=50');
                historyRows.value = data.history || [];
                statusInfo.value = data.status || statusInfo.value;
            } catch (e) {
                // 历史刷新失败不打扰用户
            }
        }

        // 立刻按站点跑一次「当日」汇总（不等 09:05）：一个站点一条
        async function runDaily() {
            try {
                const res = await api.post('/api/notify/daily/run', {});
                if (res?.ok) ElMessage.success(res.message || '已开始发送');
                else ElMessage.warning(res?.message || '没有可发的汇总');
                setTimeout(refreshHistory, 1500);
            } catch (e) {
                ElMessage.error(e.message || '生成汇总失败');
            }
        }

        async function clearHistory() {
            try {
                await ElMessageBox.confirm('清空发送历史？只删记录，不影响通知功能。', '清空记录', { type: 'warning' });
            } catch (e) {
                return;
            }
            try {
                await api.post('/api/notify/history/clear', {});
                historyRows.value = [];
                ElMessage.success('已清空');
            } catch (e) {
                ElMessage.error(e.message || '清空失败');
            }
        }

        const enabledCount = computed(() => (form.channels || []).filter(c => c.enabled).length);

        // 发送记录里第一处失败原因，直接摊在表格里，不用点开看
        function failDetail(row) {
            const list = (row && row.channels) || [];
            for (let i = 0; i < list.length; i += 1) {
                if (!list[i].ok) return list[i].detail || '发送失败';
            }
            return '';
        }

        onMounted(load);

        return {
            loading, saving, loaded, testing, events, channelTypes, historyRows, statusInfo,
            sampleEvent, showSecret, form, typeMap, enabledCount,
            fieldsOf, labelOf, addChannel, changeType, removeChannel, load, save, testChannel,
            sendSample, refreshHistory, clearHistory, failDetail, runDaily,
        };
    },
    template: `
        <div v-loading="loading">
            <el-card shadow="hover" style="margin-bottom:16px;">
                <template #header>
                    <div class="card-header-row">
                        <strong>通知总开关</strong>
                        <span class="upd-badge">
                            {{ form.enabled ? (enabledCount + ' 个渠道生效') : '已关闭' }}
                        </span>
                    </div>
                </template>
                <div class="node-block">
                    <div class="node-desc">
                        刷流加种、自动删种、H&amp;R 保留、站点异常这些事发生后，按下面的渠道推送一条消息。
                        高频事件会先攒在队列里，按「合并窗口」合成一条再发，避免一分钟十几条。
                    </div>
                    <div class="proxy-grid">
                        <div class="proxy-item">
                            <span class="node-label">启用通知</span>
                            <el-switch v-model="form.enabled" />
                        </div>
                        <div class="proxy-item">
                            <span class="node-label">合并窗口（分钟）</span>
                            <el-input-number v-model="form.merge_window_minutes" :min="0" :max="120" :step="1" controls-position="right" style="width:100%;" />
                        </div>
                        <div class="proxy-item">
                            <span class="node-label">每小时最多发几条</span>
                            <el-input-number v-model="form.max_per_hour" :min="0" :max="500" :step="5" controls-position="right" style="width:100%;" />
                        </div>
                        <div class="proxy-item">
                            <span class="node-label">静默时段（可选）</span>
                            <el-input v-model="form.quiet_hours" placeholder="例如 23:30-07:30，留空表示全天可发" clearable />
                        </div>
                    </div>
                    <div class="node-tip">
                        合并窗口 0 = 不合并（每条都单独发）；每小时上限 0 = 不限制；站点故障、后台任务异常与每日汇总不受上限限制；静默时段里的事件会被跳过并记进发送记录。
                    </div>
                </div>
            </el-card>

            <el-card shadow="hover" style="margin-bottom:16px;">
                <template #header>
                    <div class="card-header-row">
                        <strong>推送渠道</strong>
                        <el-dropdown trigger="click" @command="addChannel">
                            <el-button type="primary" plain size="small">添加渠道</el-button>
                            <template #dropdown>
                                <el-dropdown-menu>
                                    <el-dropdown-item
                                        v-for="t in channelTypes"
                                        :key="t.value"
                                        :command="t.value">
                                        {{ t.label }}
                                    </el-dropdown-item>
                                </el-dropdown-menu>
                            </template>
                        </el-dropdown>
                    </div>
                </template>

                <el-empty v-if="!form.channels.length" description="还没有配置渠道，点右上角「添加渠道」" :image-size="70" />

                <div v-for="(ch, idx) in form.channels" :key="ch.id" class="notify-channel">
                    <div class="notify-channel-head">
                        <el-select v-model="ch.type" style="width:180px;" @change="changeType(ch)">
                            <el-option v-for="t in channelTypes" :key="t.value" :label="t.label" :value="t.value" />
                        </el-select>
                        <el-input v-model="ch.name" placeholder="给这个渠道起个名字" style="width:180px;" />
                        <el-switch v-model="ch.enabled" />
                        <span class="notify-channel-hint">{{ ch.enabled ? '启用' : '停用' }}</span>
                        <div style="flex:1;"></div>
                        <el-button size="small" :loading="testing === ch.id" @click="testChannel(ch)">测试</el-button>
                        <el-button size="small" type="danger" plain @click="removeChannel(idx)">删除</el-button>
                    </div>

                    <div class="notify-channel-desc" v-if="typeMap[ch.type]">{{ typeMap[ch.type].desc }}</div>

                    <div class="notify-params">
                        <div
                            v-for="f in fieldsOf(ch)"
                            :key="f.key"
                            class="notify-param"
                            :class="{ 'notify-param-wide': f.wide }">
                            <span class="node-label">
                                {{ f.label }}
                                <span v-if="f.required" style="color:#f56c6c;">*</span>
                            </span>
                            <el-input
                                v-model="ch.params[f.key]"
                                :type="f.secret && !showSecret[ch.id + f.key] ? 'password' : 'text'"
                                :show-password="!!f.secret"
                                :placeholder="f.placeholder || ''"
                                clearable />
                        </div>
                    </div>

                    <div class="notify-events">
                        <span class="node-label">接收事件</span>
                        <el-select
                            v-model="ch.events"
                            multiple
                            collapse-tags
                            collapse-tags-tooltip
                            placeholder="留空 = 默认五类（加种 / 被挡 / 删种 / H&amp;R / 站点异常）"
                            style="width:100%;">
                            <el-option v-for="ev in events" :key="ev.value" :label="ev.label" :value="ev.value">
                                <span>{{ ev.label }}</span>
                                <span class="notify-ev-desc">{{ ev.desc }}</span>
                            </el-option>
                        </el-select>
                    </div>
                </div>

                <div class="node-save notify-actions">
                    <el-button type="primary" :loading="saving" @click="save">保存通知配置</el-button>
                    <el-button :loading="loading" plain @click="load">重新加载</el-button>
                    <div class="notify-actions-gap"></div>
                    <el-select v-model="sampleEvent" style="width:150px;">
                        <el-option v-for="ev in events" :key="ev.value" :label="ev.label" :value="ev.value" />
                    </el-select>
                    <el-button plain @click="sendSample">试发样例</el-button>
                </div>
            </el-card>

            <el-card shadow="hover">
                <template #header>
                    <div class="card-header-row">
                        <strong>发送记录</strong>
                        <div>
                            <span class="upd-badge" style="margin-right:8px;">
                                近 1 小时已发 {{ statusInfo.sent_last_hour || 0 }} 条 · 队列 {{ statusInfo.pending || 0 }}
                            </span>
                            <el-button size="small" plain @click="runDaily">立即汇总</el-button>
                            <el-button size="small" plain @click="refreshHistory">刷新</el-button>
                            <el-button size="small" plain @click="clearHistory">清空</el-button>
                        </div>
                    </div>
                </template>
                <el-table v-if="historyRows.length" :data="historyRows" size="small" max-height="420">
                    <el-table-column type="expand">
                        <template #default="{ row }">
                            <div style="padding:4px 12px 10px;">
                                <div v-if="Object.keys(row.fields || {}).length" style="line-height:1.9;">
                                    <b>字段：</b>
                                    <span
                                        v-for="(v, k) in row.fields"
                                        :key="k"
                                        style="margin-right:14px;">
                                        {{ k }}：{{ v }}
                                    </span>
                                </div>
                                <div v-if="(row.blocks || []).length" style="line-height:1.9;">
                                    <b>正文：</b>
                                    <div v-for="(b, i) in row.blocks" :key="i">· {{ b }}</div>
                                </div>
                                <div v-if="!Object.keys(row.fields || {}).length && !(row.blocks || []).length"
                                     style="color:#909399;">
                                    这条没有额外字段（早期记录不保存正文）
                                </div>
                            </div>
                        </template>
                    </el-table-column>
                    <el-table-column prop="time" label="时间" width="160" />
                    <el-table-column prop="event_label" label="事件" width="110" />
                    <el-table-column prop="title" label="内容" min-width="200" show-overflow-tooltip />
                    <el-table-column label="结果" min-width="200">
                        <template #default="{ row }">
                            <span v-if="row.skipped" style="color:#e6a23c;">{{ row.skipped }}</span>
                            <span v-else>
                                <el-tag
                                    v-for="c in row.channels"
                                    :key="c.name + c.type"
                                    size="small"
                                    :type="c.ok ? 'success' : 'danger'"
                                    style="margin-right:6px;">
                                    {{ c.name }}{{ c.ok ? ' ✓' : ' ✗' }}
                                </el-tag>
                                <span v-if="failDetail(row)" class="notify-fail-detail">
                                    {{ failDetail(row) }}
                                </span>
                                <span v-if="row.attempts > 1" style="color:#909399;font-size:12px;">
                                    （补发后共 {{ row.attempts }} 轮）
                                </span>
                            </span>
                        </template>
                    </el-table-column>
                </el-table>
                <el-empty v-else description="还没有发送记录" :image-size="70" />
            </el-card>
        </div>
    `,
});
