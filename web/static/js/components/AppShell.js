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
                // 401 说明会话早就过期了（/api/auth/* 的 401 不再自动跳转），退出按钮也得把人送到登录页
                if (e.status === 401) {
                    window.location.replace('/login');
                    return;
                }
                ElMessage.error(e.message || '退出失败');
            }
        }

        const version = ref('');

        // QQ 群：手机浏览器点一下直接唤起手机 QQ 的群资料页（这就是群二维码里的 mqqapi 协议，
        // 只需要群号 + card_type=group），在 QQ 里点「加入」即可，不用手打群号。
        // 桌面 QQ 不认这个协议（实测只弹「当前QQ暂不支持该内容」，文档也指向手机 QQ），
        // 所以桌面端退回复制群号。若群主在群后台生成了分享链接（https://qm.qq.com/q/xxxx），
        // 填进 QQ_GROUP_LINK，两端都优先走它 —— 网页端也能直接打开群介绍页。
        const QQ_GROUP_NO = '1125088733';
        const QQ_GROUP_LINK = '';
        const QQ_GROUP_SCHEME = 'mqqapi://card/show_pslcard?src_type=internal&version=1&uin='
            + QQ_GROUP_NO + '&card_type=group&source=qrcode';
        function qqIsMobile() {
            return /Android|iPhone|iPad|iPod|HarmonyOS|Mobile/i.test(navigator.userAgent || '');
        }
        async function qqCopyGroupNo() {
            // http:// 内网地址下 navigator.clipboard 不可用（非安全上下文），要留 execCommand 兜底
            if (navigator.clipboard && window.isSecureContext) {
                await navigator.clipboard.writeText(QQ_GROUP_NO);
                return true;
            }
            const ta = document.createElement('textarea');
            ta.value = QQ_GROUP_NO;
            ta.setAttribute('readonly', '');
            ta.style.position = 'fixed';
            ta.style.left = '-9999px';
            document.body.appendChild(ta);
            ta.select();
            const ok = document.execCommand('copy');
            document.body.removeChild(ta);
            return ok;
        }
        async function openQqGroup() {
            if (QQ_GROUP_LINK) {
                window.open(QQ_GROUP_LINK, '_blank', 'noopener');
                return;
            }
            if (qqIsMobile()) {
                window.location.href = QQ_GROUP_SCHEME;
                // 唤起成功页面会被 QQ 切到后台；仍在前台说明这台设备没装 QQ，退回复制群号
                setTimeout(async () => {
                    if (document.visibilityState !== 'visible') return;
                    try {
                        await qqCopyGroupNo();
                        ElMessage.success('没检测到 QQ，群号 ' + QQ_GROUP_NO + ' 已复制，去 QQ 里搜索加群');
                    } catch (e) {
                        ElMessage.warning('QQ 群号：' + QQ_GROUP_NO);
                    }
                }, 1500);
                return;
            }
            try {
                await qqCopyGroupNo();
                ElMessage.success('QQ 群号 ' + QQ_GROUP_NO + ' 已复制，打开 QQ 搜索加群');
            } catch (e) {
                ElMessage.warning('QQ 群号：' + QQ_GROUP_NO);
            }
        }

        // 底部公告：作者手上的站点有限，做不到站站完美，遇到问题引导到电报反馈。
        // 一句话放不下就横向慢速滚动（悬停暂停，方便读完再点图标），放得下就静止显示。
        const NOTICE_TEXT = '作者手上的 PT 账号有限，无法保证每个站点都完美匹配。发现问题请点右侧电报反馈，能提供测试账号会更快。群策群力，软件才更好用。';
        const noticeText = ref(NOTICE_TEXT);
        const noticeScroll = ref(false);
        const noticeBox = ref(null);

        function syncNotice() {
            const el = noticeBox.value;
            if (!el || !el.querySelector) return;
            const text = el.querySelector('.app-footer-notice-text');
            if (!text) return;
            // 静止态也要完整可读：只要一行放不下就滚，宁可慢滚也不截断半句话
            const style = window.getComputedStyle(text);
            const gapPx = parseFloat(style.paddingRight) || 0;
            const textWidth = text.scrollWidth - gapPx;
            noticeScroll.value = textWidth > el.clientWidth - 2;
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
            QQ_GROUP_NO, openQqGroup,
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
                    <el-menu-item index="/screen">任务屏</el-menu-item>
                    <el-sub-menu index="nav-cfg" popper-class="app-nav-pop">
                        <template #title>配置</template>
                        <el-menu-item index="/sites">站点配置</el-menu-item>
                        <el-menu-item index="/downloader">下载器配置</el-menu-item>
                        <el-menu-item index="/brush">刷流配置</el-menu-item>
                    </el-sub-menu>
                    <el-menu-item index="/start">快速开始</el-menu-item>
                    <el-sub-menu index="nav-tool" popper-class="app-nav-pop">
                        <template #title>工具</template>
                        <el-menu-item index="/search">搜片</el-menu-item>
                        <el-menu-item index="/share">参数广场</el-menu-item>
                        <el-menu-item index="/reference">参考数据</el-menu-item>
                    </el-sub-menu>
                    <el-sub-menu index="nav-sys" popper-class="app-nav-pop">
                        <template #title>系统</template>
                        <el-menu-item index="/settings">常规设置</el-menu-item>
                        <el-menu-item index="/notify">通知</el-menu-item>
                        <el-menu-item index="/logs">日志</el-menu-item>
                    </el-sub-menu>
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
                        <a class="app-footer-icon is-site" href="https://zta.cc.cd/" target="_blank" rel="noopener" aria-label="软件官网" title="软件官网">
                            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" aria-hidden="true">
                                <circle cx="12" cy="12" r="9"/>
                                <path d="M3 12h18"/>
                                <path d="M12 3c2.6 2.4 4 5.6 4 9s-1.4 6.6-4 9c-2.6-2.4-4-5.6-4-9s1.4-6.6 4-9Z"/>
                            </svg>
                        </a>
                        <a class="app-footer-icon is-github" href="https://github.com/xinya585/ptbrush" target="_blank" rel="noopener" aria-label="GitHub 仓库" title="GitHub 仓库">
                            <svg viewBox="0 0 24 24" aria-hidden="true">
                                <path fill="currentColor" d="M12 .5C5.73.5.5 5.73.5 12c0 5.08 3.29 9.39 7.86 10.91.58.11.79-.25.79-.56 0-.28-.01-1.02-.02-2-3.2.7-3.88-1.54-3.88-1.54-.52-1.33-1.28-1.68-1.28-1.68-1.05-.72.08-.7.08-.7 1.16.08 1.77 1.19 1.77 1.19 1.03 1.77 2.7 1.26 3.36.96.1-.75.4-1.26.73-1.55-2.55-.29-5.23-1.28-5.23-5.7 0-1.26.45-2.29 1.19-3.1-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.18 1.18a11 11 0 0 1 2.89-.39c.98 0 1.96.13 2.88.39 2.2-1.49 3.17-1.18 3.17-1.18.63 1.59.23 2.76.11 3.05.74.81 1.19 1.84 1.19 3.1 0 4.43-2.69 5.41-5.25 5.69.41.36.78 1.06.78 2.14 0 1.55-.01 2.8-.01 3.18 0 .31.21.68.8.56A11.52 11.52 0 0 0 23.5 12C23.5 5.73 18.27.5 12 .5Z"/>
                            </svg>
                        </a>
                        <a class="app-footer-icon is-docker" href="https://hub.docker.com/r/xinya585/ptbrush" target="_blank" rel="noopener" aria-label="Docker Hub 镜像" title="Docker Hub 镜像">
                            <svg viewBox="0 0 24 24" aria-hidden="true">
                                <path fill="currentColor" d="M13.98 11.08h2.12a.19.19 0 0 0 .19-.19V9.01a.19.19 0 0 0-.19-.19h-2.12a.19.19 0 0 0-.18.19v1.88c0 .1.08.19.18.19m-2.95-5.43h2.12a.19.19 0 0 0 .18-.19V3.57a.19.19 0 0 0-.18-.18h-2.12a.19.19 0 0 0-.19.18v1.89c0 .1.09.19.19.19m0 2.72h2.12a.19.19 0 0 0 .18-.19V6.29a.19.19 0 0 0-.18-.18h-2.12a.19.19 0 0 0-.19.18v1.89c0 .1.09.18.19.18m-2.93 0h2.12a.19.19 0 0 0 .18-.19V6.29a.19.19 0 0 0-.18-.18H8.1a.19.19 0 0 0-.18.18v1.89c0 .1.08.18.18.18m-2.97 0h2.12a.19.19 0 0 0 .19-.19V6.29a.19.19 0 0 0-.19-.18H5.14a.19.19 0 0 0-.19.18v1.89c0 .1.09.18.19.18m5.9 2.72h2.12a.19.19 0 0 0 .18-.19V9.01a.19.19 0 0 0-.18-.19h-2.12a.19.19 0 0 0-.19.19v1.88c0 .1.09.19.19.19m-2.93 0h2.12a.19.19 0 0 0 .18-.19V9.01a.19.19 0 0 0-.18-.19H8.1a.19.19 0 0 0-.18.19v1.88c0 .1.08.19.18.19m-2.97 0h2.12a.19.19 0 0 0 .19-.19V9.01a.19.19 0 0 0-.19-.19H5.14a.19.19 0 0 0-.19.19v1.88c0 .1.09.19.19.19m-2.92 0h2.12a.19.19 0 0 0 .18-.19V9.01a.19.19 0 0 0-.18-.19H2.22a.19.19 0 0 0-.19.19v1.88c0 .1.09.19.19.19M23.76 9.89c-.06-.05-.67-.51-1.95-.51-.34 0-.68.03-1.01.09-.25-1.7-1.65-2.53-1.72-2.57l-.34-.2-.23.33c-.28.44-.49.92-.61 1.43-.23.97-.09 1.88.4 2.66-.59.33-1.55.41-1.74.42H.75a.75.75 0 0 0-.75.75 11.4 11.4 0 0 0 .69 4.06c.55 1.43 1.36 2.48 2.41 3.12 1.18.73 3.1 1.14 5.28 1.14.98 0 1.96-.09 2.93-.27a11.6 11.6 0 0 0 3.73-1.59 10.2 10.2 0 0 0 2.99-3.47c.56-1.15.89-2.4.99-3.67h.09c1 .02 1.63-.4 1.97-.74.23-.22.4-.48.52-.77l.07-.22-.07-.15Z"/>
                            </svg>
                        </a>
                        <a class="app-footer-icon is-cookie" href="https://cookie.scy.cc.cd/" target="_blank" rel="noopener" aria-label="CookieCloud" title="CookieCloud">
                            <svg viewBox="0 0 24 24" aria-hidden="true">
                                <circle cx="12" cy="12" r="8.6" fill="none" stroke="currentColor" stroke-width="1.9"/>
                                <circle cx="9.1" cy="9.3" r="1.25" fill="currentColor"/>
                                <circle cx="14.6" cy="8.6" r="1" fill="currentColor"/>
                                <circle cx="8.6" cy="14.8" r="0.95" fill="currentColor"/>
                                <circle cx="13.4" cy="13.3" r="1.4" fill="currentColor"/>
                                <circle cx="16.6" cy="15.4" r="0.85" fill="currentColor"/>
                            </svg>
                        </a>
                        <a class="app-footer-icon is-qq" href="#" role="button"
                            :aria-label="'QQ 群：' + QQ_GROUP_NO"
                            :title="'QQ 群：' + QQ_GROUP_NO + '（手机点开直接加群，桌面版复制群号）'"
                            @click.prevent="openQqGroup">
                            <!-- 白圆底 + QQ 企鹅（蓝身、白肚、橙喙）：14px 下也能一眼认出是企鹅，不是一团白 -->
                            <svg viewBox="0 0 24 24" aria-hidden="true">
                                <path fill="#12b7f5" d="M12 3.2c-3.05 0-5.3 2.3-5.3 5.35 0 .95.2 1.85.55 2.63-1.2 1.45-2.1 3.3-2.4 5-.2 1.05-.62 1.78-1.22 2.42-.6.63-.3 1.63.5 1.95.8.32 1.7.08 2.45-.42.42.82 1.05 1.5 1.8 2.02.75.52 1.62.8 2.62.8s1.87-.28 2.62-.8c.75-.52 1.38-1.2 1.8-2.02.75.5 1.65.74 2.45.42.8-.32 1.1-1.32.5-1.95-.6-.64-1.02-1.37-1.22-2.42-.3-1.7-1.2-3.55-2.4-5 .35-.78.55-1.68.55-2.63C17.3 5.5 15.05 3.2 12 3.2Z"/>
                                <ellipse cx="9.4" cy="19.9" rx="2.15" ry="1.2" fill="#12b7f5"/>
                                <ellipse cx="14.6" cy="19.9" rx="2.15" ry="1.2" fill="#12b7f5"/>
                                <ellipse cx="12" cy="14.4" rx="3.05" ry="3.8" fill="#ffffff"/>
                                <circle cx="10.1" cy="7.7" r="1.15" fill="#ffffff"/>
                                <circle cx="13.9" cy="7.7" r="1.15" fill="#ffffff"/>
                                <path fill="#ffab2e" d="M12 9.1l1.15 1.65h-2.3Z"/>
                            </svg>
                        </a>
                        <a class="app-footer-link" href="https://t.me/+sfl6a3I76h45ZWQ1" target="_blank" rel="noopener" aria-label="Telegram 反馈群" title="Telegram 反馈群">
                            <svg viewBox="0 0 24 24" aria-hidden="true">
                                <path fill="currentColor" d="M21.95 4.2 2.9 11.55c-.9.35-.9 1.03-.1 1.3l4.34 1.35 1.68 5.2c.2.56.36.76.72.76.34 0 .5-.15.7-.35l1.99-1.94 4.2 3.1c.7.4 1.2.2 1.38-.63l2.6-12.2c.24-1.05-.4-1.53-1.26-1.14m-1.7 2.6-8.2 7.44-.3 3.15-1.05-3.35 8.4-6.5c.36-.3.03-.36-.25-.13"/>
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
                    <el-menu-item index="/screen">任务屏</el-menu-item>
                    <el-menu-item index="/sites">站点配置</el-menu-item>
                    <el-menu-item index="/downloader">下载器配置</el-menu-item>
                    <el-menu-item index="/brush">刷流配置</el-menu-item>
                    <el-menu-item index="/start">快速开始</el-menu-item>
                    <el-menu-item index="/share">参数广场</el-menu-item>
                    <el-menu-item index="/search">搜片</el-menu-item>
                    <el-menu-item index="/reference">参考数据</el-menu-item>
                    <el-menu-item index="/settings">常规设置</el-menu-item>
                    <el-menu-item index="/notify">通知</el-menu-item>
                    <el-menu-item index="/logs">日志</el-menu-item>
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
