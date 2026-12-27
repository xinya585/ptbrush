import { defineComponent, ref, onMounted, onUnmounted } from 'vue';
import { api } from '../api.js';

// 登录后回跳地址只认站内绝对路径：/login?from=https://evil.com 这类外链一律丢掉，
// 避免登录页被当成跳板（开放重定向）。
function safeFrom() {
    const raw = new URLSearchParams(location.search).get('from') || '';
    if (!raw.startsWith('/') || raw.startsWith('//') || raw.startsWith('/\\')) return '/dashboard';
    if (raw.startsWith('/login')) return '/dashboard';
    return raw;
}

// 后端没带说明时的兜底文案（与 web/auth.py 的 RESET_HINT 保持一致）
const FALLBACK_HINT =
    '忘记密码：在运行 PTBrush 的机器上执行 python main.py --reset-password'
    + '（Docker：docker exec ptbrush python main.py --reset-password），'
    + '会清空登录密码并解除锁定；进入界面后到「设置 → 安全」重新设置密码。';

export default defineComponent({
    name: 'Login',
    setup() {
        const password = ref('');
        const submitting = ref(false);
        const errMsg = ref('');
        // 锁定时长（秒）：>0 时按钮禁用、显示倒计时
        const lockedLeft = ref(0);
        const showHint = ref(false);
        const resetHint = ref(FALLBACK_HINT);
        let timer = null;

        function stopTimer() {
            if (timer) {
                clearInterval(timer);
                timer = null;
            }
        }

        function startCountdown(seconds) {
            const sec = parseInt(seconds || 0, 10) || 0;
            stopTimer();
            lockedLeft.value = Math.max(0, sec);
            if (!lockedLeft.value) return;
            timer = setInterval(() => {
                lockedLeft.value = Math.max(0, lockedLeft.value - 1);
                if (!lockedLeft.value) {
                    stopTimer();
                    errMsg.value = '';
                }
            }, 1000);
        }

        function fmtLeft(sec) {
            const total = Math.max(0, parseInt(sec || 0, 10) || 0);
            const m = Math.floor(total / 60);
            const s = total % 60;
            if (!m) return `${s} 秒`;
            return `${m} 分 ${String(s).padStart(2, '0')} 秒`;
        }

        onMounted(async () => {
            try {
                const s = await api.get('/api/auth/state');
                if (!s.login_required || s.authenticated) {
                    window.location.replace(safeFrom());
                    return;
                }
                // 进页面就先看是不是被锁：不用等用户再输一次密码才被告知
                if (s.locked_seconds) {
                    startCountdown(s.locked_seconds);
                    errMsg.value = `密码连续输错 ${s.max_failures || 5} 次，已锁定`;
                }
            } catch (e) {
                // 状态接口失败时让用户照常输入
            }
        });

        onUnmounted(stopTimer);

        async function submit() {
            if (lockedLeft.value > 0) return;
            if (!password.value) {
                errMsg.value = '请输入密码';
                return;
            }
            submitting.value = true;
            errMsg.value = '';
            try {
                await api.post('/api/auth/login', { password: password.value });
                const s = await api.get('/api/auth/state');
                if (s.login_required && !s.authenticated) {
                    throw new Error('浏览器没有保存登录状态，请允许本站 Cookie 后重试');
                }
                window.location.replace(safeFrom());
            } catch (e) {
                const p = e.payload || {};
                if (p.reset_hint) resetHint.value = p.reset_hint;
                if (p.locked && p.retry_after) {
                    startCountdown(p.retry_after);
                    errMsg.value = p.error || e.message || '密码错误次数过多，已锁定';
                } else {
                    errMsg.value = e.message || '登录失败';
                    if (p.failures_left === 1) showHint.value = true;
                }
                password.value = '';
            } finally {
                submitting.value = false;
            }
        }

        function toggleHint() {
            showHint.value = !showHint.value;
        }

        return {
            password, submitting, errMsg, lockedLeft, showHint, resetHint,
            submit, fmtLeft, toggleHint,
        };
    },
    template: `
        <div style="max-width:360px;margin:96px auto;">
            <el-card shadow="hover">
                <template #header>
                    <strong>登录 PTBrush</strong>
                </template>
                <el-form @submit.prevent="submit" label-position="top">
                    <el-form-item label="密码">
                        <el-input
                            v-model="password"
                            type="password"
                            show-password
                            :disabled="lockedLeft > 0"
                            @keyup.enter="submit" />
                    </el-form-item>
                    <el-alert
                        v-if="lockedLeft > 0"
                        type="warning"
                        :closable="false"
                        :title="errMsg || '已锁定'"
                        show-icon
                        style="margin-bottom:12px;">
                        <template #default>
                            还需要等待 <b>{{ fmtLeft(lockedLeft) }}</b> 才能再试。
                        </template>
                    </el-alert>
                    <el-alert
                        v-else-if="errMsg"
                        type="error"
                        :closable="false"
                        :title="errMsg"
                        show-icon
                        style="margin-bottom:12px;" />
                    <el-button
                        type="primary"
                        :loading="submitting"
                        :disabled="lockedLeft > 0"
                        @click="submit"
                        style="width:100%;">
                        {{ lockedLeft > 0 ? '已锁定' : '登录' }}
                    </el-button>
                </el-form>
                <div style="margin-top:10px;text-align:right;">
                    <el-link type="info" :underline="false" @click="toggleHint">忘记密码？</el-link>
                </div>
                <el-alert
                    v-if="showHint"
                    type="info"
                    :closable="false"
                    :title="resetHint"
                    show-icon
                    style="margin-top:8px;" />
            </el-card>
        </div>
    `,
});
