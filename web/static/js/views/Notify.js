import { defineComponent } from 'vue';
import NotifyPanel from '../components/NotifyPanel.js';

/**
 * 通知页（原「系统设置 → 通知」标签页，1.4.15 后独立成页）。
 *
 * 页面本身只负责标题与留白，渠道 / 事件 / 发送记录全部由 NotifyPanel 渲染，
 * 这样面板仍可原地复用，不必把四百行逻辑拆进视图。
 */
export default defineComponent({
    name: 'Notify',
    components: { NotifyPanel },
    template: `
        <div class="sites-page">
            <div class="sites-header">
                <div>
                    <div class="sites-title">通知</div>
                    <div class="sites-sub">渠道、事件订阅与发送记录</div>
                </div>
            </div>
            <NotifyPanel />
        </div>
    `,
});
