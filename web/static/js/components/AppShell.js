import { defineComponent, ref, onMounted, onUnmounted, nextTick, watch } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../api.js';
import { refreshAuthState } from '../router.js';

export default defineComponent({
    name: 'AppShell',
    setup() {
        const authState = ref({ login_required: false, authenticated: true });

        async function loadAuthState() {
            try {
                authState.value = await api.get('/api/auth/state');
            } catch (e) {
                // ignore
            }
        }

        async function logout() {
            try {
                await api.post('/api/auth/logout');
                refreshAuthState();
                ElMessage.success('已退出登录');
                setTimeout(() => window.location.replace('/login'), 300);
            } catch (e) {
                ElMessage.error(e.message || '退出失败');
            }
        }

        const version = ref('');

        // 底部公告：作者手上的站点有限，做不到站站完美，遇到问题引导到电报反馈。
        // 一句话放不下就横向慢速滚动（悬停暂停，方便读完再点图标），放得下就静止显示。
        const NOTICE_TEXT = '作者手上的 PT 账号有限，无法保证每个站点都完美匹配。发现问题请点右侧电报图标反馈；若能提供站点测试账号，修复会更快。群策群力，软件才会更好用。';
        const noticeText = ref(NOTICE_TEXT);
        const noticeScroll = ref(false);
        const noticeBox = ref(null);

        function syncNotice() {
            const el = noticeBox.value;
            if (!el || !el.querySelector) return;
            const text = el.querySelector('.app-footer-notice-text');
            if (!text) return;
            // 每份文案自带右侧留白（滚动时两份拼接用），判断是否放得下要把它减掉
            const gapPx = parseFloat(window.getComputedStyle(text).paddingRight) || 0;
            const textWidth = text.scrollWidth - gapPx;
            // +2 的余量：亚像素宽度差会让最后一两个字被裁掉，宁可直接开滚
            noticeScroll.value = textWidth > el.clientWidth + 2;
        }

        async function loadVersion() {
            try {
                const data = await api.get('/api/version');
                version.value = data.version;
            } catch (e) {
                // ignore
            }
        }

        // 更新提示：打开软件弹一次「这一版改了什么」，
        // 勾「不再显示」后按版本号记住（后端写 data/ui_state.json），升版本再弹。
        const whatsNew = ref(null);
        const whatsNewOpen = ref(false);
        const whatsNewNever = ref(false);
        const KIND_LABEL = { new: '新增', fix: '修复', opt: '优化', note: '提示' };

        function whatsNewKind(kind) {
            return KIND_LABEL[kind] || '更新';
        }

        async function loadWhatsNew() {
            try {
                const data = await api.get('/api/whatsnew');
                whatsNew.value = data && data.items && data.items.length ? data : null;
                if (data && data.show) {
                    whatsNewNever.value = false;
                    whatsNewOpen.value = true;
                }
            } catch (e) {
                // ignore：拿不到就不弹，不打扰使用
            }
        }

        function openWhatsNew() {
            if (!whatsNew.value) {
                ElMessage.info('这个版本没有单独写更新说明');
                return;
            }
            whatsNewNever.value = false;
            whatsNewOpen.value = true;
        }

        // 官网更新日志：在弹窗里留个入口，想看历史版本不用自己找站点。
        const CHANGELOG_URL = 'https://zta.cc.cd/changelog';

        function openChangelog() {
            window.open(CHANGELOG_URL, '_blank', 'noopener');
        }

        async function onWhatsNewClosed() {
            const never = whatsNewNever.value;
            whatsNewNever.value = false;
            if (!never) return;
            try {
                await api.post('/api/whatsnew/dismiss', { version: whatsNew.value && whatsNew.value.version });
                ElMessage.success('已记下，之后打开软件不再弹这条更新');
            } catch (e) {
                ElMessage.error(e.message || '保存失败');
            }
        }

        // 内容区滚动条只占 .el-main 的宽度，header 没有，
        // 不补偿的话顶部会比页面内容右移半个滚动条宽度（约 7~8px）。
        const headerPadRight = ref(0);

        function syncScrollbar() {
            if (isMobile.value) {
                headerPadRight.value = 0;
                return;
            }
            const main = document.querySelector('.el-main');
            if (!main) return;
            const sb = main.offsetWidth - main.clientWidth;
            headerPadRight.value = sb > 0 ? sb : 0;
        }

        // 窄屏（手机 / 小屏平板）顶部横向菜单放不下，改成汉堡 + 右侧抽屉。
        const isMobile = ref(false);
        const menuOpen = ref(false);
        let mq = null;

        function applyViewport(e) {
            isMobile.value = !!e.matches;
            if (!isMobile.value) menuOpen.value = false;
            nextTick(syncScrollbar);
        }

        watch(menuOpen, () => { /* 抽屉开合后重新测滚动条 */ nextTick(syncScrollbar); });

        onMounted(() => {
            loadAuthState();
            loadVersion();
            loadWhatsNew();
            mq = window.matchMedia('(max-width: 820px)');
            applyViewport(mq);
            if (mq.addEventListener) mq.addEventListener('change', applyViewport);
            // 首次渲染时内容还没撑出滚动条，必须等数据加载后重新测；
            // 之后内容增加/减少会改变 .el-main 的 content 宽度，用 ResizeObserver 跟进。
            nextTick(() => {
                syncScrollbar();
                const main = document.querySelector('.el-main');
                if (main && window.ResizeObserver) {
                    new ResizeObserver(syncScrollbar).observe(main);
                }
                setTimeout(syncScrollbar, 800);
            });
            window.addEventListener('resize', syncScrollbar);
            nextTick(() => {
                syncNotice();
                if (noticeBox.value && window.ResizeObserver) {
                    new ResizeObserver(syncNotice).observe(noticeBox.value);
                }
                setTimeout(syncNotice, 400);
            });
        });

        onUnmounted(() => {
            window.removeEventListener('resize', syncScrollbar);
            if (mq && mq.removeEventListener) mq.removeEventListener('change', applyViewport);
        });

        return {
            authState, logout, version, headerPadRight, isMobile, menuOpen,
            whatsNew, whatsNewOpen, whatsNewNever, whatsNewKind,
            openWhatsNew, openChangelog, onWhatsNewClosed,
            noticeText, noticeScroll, noticeBox,
        };
    },
    template: `
        <el-container style="height:100vh;height:100dvh;">
            <el-header class="app-header" :height="isMobile ? '52px' : '56px'" :style="{ paddingRight: headerPadRight + 'px' }">
                <div class="app-header-inner">
                <div class="app-brand">
                    <img class="app-logo" src="/static/img/logo-ptbrush.png?v=1.0.0.20261115z2" alt="PTBrush" />
                    <button v-if="version" class="app-version app-version-btn" type="button"
                        title="查看这一版的更新内容" @click="openWhatsNew">v{{ version }}</button>
                </div>
                <el-menu
                    v-if="!isMobile"
                    mode="horizontal"
                    :ellipsis="false"
                    :default-active="$route.path"
                    background-color="#1f2937"
                    text-color="#cbd5e1"
                    active-text-color="#67c23a"
                    router>
                    <el-menu-item index="/dashboard">仪表盘</el-menu-item>
                    <el-menu-item index="/sites">站点配置</el-menu-item>
                    <el-menu-item index="/downloader">下载器配置</el-menu-item>
                    <el-menu-item index="/brush">刷流配置</el-menu-item>
                    <el-menu-item index="/start">快速开始</el-menu-item>
                    <el-menu-item index="/share">参数广场</el-menu-item>
                    <el-menu-item index="/search">搜片</el-menu-item>
                    <el-menu-item index="/logs">日志</el-menu-item>
                    <el-menu-item index="/security">系统设置</el-menu-item>
                </el-menu>
                <div v-if="isMobile" class="app-header-mobile">
                    <button class="app-nav-toggle" type="button" aria-label="打开导航" @click="menuOpen = true">
                        <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
                            <line x1="3" y1="6" x2="21" y2="6" />
                            <line x1="3" y1="12" x2="21" y2="12" />
                            <line x1="3" y1="18" x2="21" y2="18" />
                        </svg>
                    </button>
                </div>
                <el-button
                    v-if="authState.login_required && authState.authenticated"
                    type="info" plain size="small" @click="logout">
                    退出
                </el-button>
                </div>
            </el-header>
            <el-main>
                <router-view />
            </el-main>
            <el-footer class="app-footer" :height="isMobile ? '30px' : '34px'">
                <div class="app-footer-meta">
                    <div class="app-footer-notice"
                        ref="noticeBox"
                        :class="{ 'is-scrolling': noticeScroll }"
                        :title="noticeText">
                        <div class="app-footer-notice-track">
                            <span class="app-footer-notice-text">{{ noticeText }}</span>
                            <span class="app-footer-notice-text" aria-hidden="true" v-if="noticeScroll">{{ noticeText }}</span>
                        </div>
                    </div>
                    <div class="app-footer-right">
                        <span class="app-footer-brand" v-if="version">PTBrush v{{ version }}</span>
                        <a class="app-footer-link" href="https://t.me/+sfl6a3I76h45ZWQ1" target="_blank" rel="noopener" aria-label="Telegram 反馈群" title="Telegram 反馈群">
                            <svg viewBox="0 0 24 24" aria-hidden="true">
                                <path d="M21 4.5 3.2 11.4l5.6 2 2.1 6.1 3.2-3.7 5.4 4.1L21 4.5Z" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linejoin="round"/>
                                <path d="M8.8 13.4 18 7.2l-7.1 8.6" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>
                            </svg>
                        </a>
                    </div>
                </div>
            </el-footer>

            <el-drawer
                v-if="isMobile"
                v-model="menuOpen"
                direction="rtl"
                size="248px"
                title="导航"
                class="app-nav-drawer">
                <el-menu
                    mode="vertical"
                    :default-active="$route.path"
                    background-color="#1f2937"
                    text-color="#cbd5e1"
                    active-text-color="#67c23a"
                    router
                    @select="menuOpen = false">
                    <el-menu-item index="/dashboard">仪表盘</el-menu-item>
                    <el-menu-item index="/sites">站点配置</el-menu-item>
                    <el-menu-item index="/downloader">下载器配置</el-menu-item>
                    <el-menu-item index="/brush">刷流配置</el-menu-item>
                    <el-menu-item index="/start">快速开始</el-menu-item>
                    <el-menu-item index="/share">参数广场</el-menu-item>
                    <el-menu-item index="/search">搜片</el-menu-item>
                    <el-menu-item index="/logs">日志</el-menu-item>
                    <el-menu-item index="/security">系统设置</el-menu-item>
                </el-menu>
            </el-drawer>

            <el-dialog
                v-model="whatsNewOpen"
                class="whatsnew-dialog"
                width="620px"
                top="8vh"
                append-to-body
                @closed="onWhatsNewClosed">
                <template #header>
                    <div class="whatsnew-head">
                        <div class="whatsnew-title">这一版改了什么</div>
                        <div class="whatsnew-sub" v-if="whatsNew">
                            v{{ whatsNew.version }}
                            <span v-if="whatsNew.date">· {{ whatsNew.date }}</span>
                            <span v-if="whatsNew.title">· {{ whatsNew.title }}</span>
                        </div>
                    </div>
                </template>
                <div class="whatsnew-body" v-if="whatsNew">
                    <p class="whatsnew-lead" v-if="whatsNew.lead">{{ whatsNew.lead }}</p>
                    <ul class="whatsnew-list">
                        <li v-for="(it, i) in whatsNew.items" :key="i" :class="['whatsnew-item', 'kind-' + it.kind]">
                            <span class="whatsnew-tag">{{ whatsNewKind(it.kind) }}</span>
                            <div class="whatsnew-text">
                                {{ it.text }}
                                <span v-if="it.hot" class="whatsnew-hot">热更</span>
                            </div>
                        </li>
                    </ul>
                    <p class="whatsnew-foot" v-if="whatsNew.foot">{{ whatsNew.foot }}</p>
                </div>
                <template #footer>
                    <div class="whatsnew-footer">
                        <el-checkbox v-model="whatsNewNever">不再显示更新提示</el-checkbox>
                        <div class="whatsnew-actions">
                            <el-button plain @click="openChangelog">更新日志</el-button>
                            <el-button type="primary" @click="whatsNewOpen = false">我知道了</el-button>
                        </div>
                    </div>
                </template>
            </el-dialog>
        </el-container>
    `,
});
