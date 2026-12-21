import { defineComponent } from 'vue';
import VerifiedPanel from '../components/VerifiedPanel.js';

/**
 * 参考数据页。
 *
 * 目前只有一页：适配详单 —— 各站促销识别适配情况（原「系统设置 → 详单」，1.4.13 后迁到这里）。
 * 曾经的「H&R 规则」「站点限速」两页已下线：各站条款参差、更新频繁，容易误导，不再在界面上展示。
 */
export default defineComponent({
    name: 'Reference',
    components: { VerifiedPanel },
    template: `
        <div class="sites-page">
            <div class="sites-header">
                <div>
                    <div class="sites-title">参考数据</div>
                </div>
            </div>

            <VerifiedPanel />
        </div>
    `,
});
