import { createRouter, createWebHistory } from 'vue-router';
import Dashboard from './views/Dashboard.js';
import Screen from './views/Screen.js';
import Sites from './views/Sites.js';
import Downloader from './views/Downloader.js';
import Config from './views/Config.js';
import QuickStart from './views/QuickStart.js';
import Share from './views/Share.js';
import Search from './views/Search.js';
import Logs from './views/Logs.js';
import Reference from './views/Reference.js';
import Settings from './views/Settings.js';
import Notify from './views/Notify.js';
import Login from './views/Login.js';

export const router = createRouter({
    history: createWebHistory(),
    routes: [
        { path: '/', redirect: '/dashboard' },
        { path: '/dashboard', component: Dashboard, meta: { title: '仪表盘' } },
        { path: '/screen', component: Screen, meta: { title: '任务屏' } },
        { path: '/sites', component: Sites, meta: { title: '站点配置' } },
        { path: '/downloader', component: Downloader, meta: { title: '下载器配置' } },
        { path: '/brush', component: Config, meta: { title: '刷流配置' } },
        { path: '/start', component: QuickStart, meta: { title: '快速开始' } },
        { path: '/share', component: Share, meta: { title: '参数广场' } },
        { path: '/share/site/:domain', component: Share, meta: { title: '参数广场' } },
        { path: '/search', component: Search, meta: { title: '搜片' } },
        { path: '/reference', component: Reference, meta: { title: '参考数据' } },
        { path: '/logs', component: Logs, meta: { title: '日志' } },
        // 「系统」菜单下的三个独立页：常规设置 / 通知 / 日志
        { path: '/settings', component: Settings, meta: { title: '常规设置' } },
        { path: '/notify', component: Notify, meta: { title: '通知' } },
        // 老的「系统设置」页已拆成两页，旧书签统一落到常规设置
        { path: '/security', redirect: '/settings' },
        // 详单已从系统设置迁到「参考数据」，旧书签统一跳过去
        { path: '/verified', redirect: '/reference' },
        // 老链接和书签还指向 /config，统一落到刷流配置
        { path: '/config', redirect: '/brush' },
        { path: '/login', component: Login, meta: { title: '登录', public: true } },
        // 旧书签和未知路径统一回仪表盘
        { path: '/:pathMatch(.*)*', redirect: '/dashboard' },
    ],
});

router.afterEach((to) => {
    if (to.meta?.title) document.title = `${to.meta.title} - PTBrush`;
});

let authStatePromise = null;
function fetchAuthState() {
    if (!authStatePromise) {
        authStatePromise = fetch('/api/auth/state', { credentials: 'same-origin' })
            .then(r => r.ok ? r.json() : { login_required: false, authenticated: true })
            .catch(() => ({ login_required: false, authenticated: true }));
    }
    return authStatePromise;
}

export function refreshAuthState() {
    authStatePromise = null;
}

router.beforeEach(async (to) => {
    if (to.meta?.public) return true;
    const state = await fetchAuthState();
    if (state.login_required && !state.authenticated) {
        return { path: '/login', query: { from: to.fullPath } };
    }
    return true;
});
