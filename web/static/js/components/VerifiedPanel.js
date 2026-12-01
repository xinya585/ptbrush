import { defineComponent } from 'vue';

/**
 * 详单内容面板：嵌在「系统设置」页的「详单」页签里。
 *
 * 把「已实测适配」的站点摊开给用户看：站点、域名、列表页、实测到的免费 / 2X免费 数量、
 * 判定方式（列表 + 详情页双校验）。下面再说明覆盖有限，欢迎通过 GitHub Issue 反馈站点适配问题。
 *
 * 页面是静态数据：站点适配情况由人工实测后写在这里，不依赖后端接口。
 */

const SITES = [
    { name: 'TTG', domain: 'totheglory.im', type: 'NexusPHP', list: 'browse.php', free: 9, free2x: 0, note: 'browse 行含多个外链，已按行首精确切分' },
    { name: '天空', domain: 'hdsky.me', type: 'NexusPHP', list: 'torrents.php', free: 12, free2x: 0, note: '详情页含「同片其他版本」表格，只认本种标题区' },
    { name: '家园', domain: 'hdhome.org', type: 'NexusPHP', list: 'torrents.php', free: 10, free2x: 0, note: '标准标记，列表与详情一致' },
    { name: '彩虹岛', domain: 'ptchdbits.co', type: 'NexusPHP', list: 'torrents.php', free: 7, free2x: 0, note: 'H&R 走详情页判定' },
    { name: '憨憨', domain: 'hhanclub.net', type: 'NexusPHP', list: 'torrents.php', free: 69, free2x: 0, note: 'Tailwind 版式，促销标签在标题后' },
    { name: '我堡', domain: 'ourbits.club', type: 'NexusPHP', list: 'torrents.php', free: 7, free2x: 0, note: '顶部「热门海报」模块已排除' },
    { name: '春天', domain: 'springsunday.net', type: 'NexusPHP', list: 'torrents.php', free: 27, free2x: 0, note: '1/3/14 日返还种不计入免费，按口径跳过' },
    { name: '朋友', domain: 'pt.keepfrds.com', type: 'NexusPHP', list: 'torrents.php', free: 2, free2x: 0, note: '标题栏 [免费] 与页面别处 2X 图标分别判定' },
    { name: '猫站', domain: 'pterclub.net', type: 'NexusPHP', list: 'torrents.php', free: 59, free2x: 1, note: '标准标记，含 2X免费' },
    { name: '皇后', domain: 'open.cd', type: 'NexusPHP', list: 'torrents.php', free: 9, free2x: 4, note: '音乐站，2X免费 与 免费 分开认' },
    { name: '观众', domain: 'audiences.me', type: 'NexusPHP', list: 'torrents.php', free: 78, free2x: 0, note: '无 spstate 筛选器，靠正文标记识别' },
    { name: '馒头', domain: 'zp.m-team.io', type: 'M-Team', list: 'api/search', free: 17, free2x: 0, note: '按 API discount 字段判定' },
    { name: '高清杜比', domain: 'uhddolby.com', type: 'NexusPHP', list: 'torrents.php', free: 73, free2x: 2, note: '标准标记，含 2X免费' },
    { name: '肉丝', domain: 'rousi.pro', type: 'PeerGo', list: 'api/v1/torrents', free: 2, free2x: 0, note: 'PeerGo 接口，按 promotion 字段判定；下载种子需 Cookie' },
    { name: '麒麟', domain: 'hdkyl.in', type: 'NexusPHP', list: 'torrents.php', free: 5, free2x: 0, note: '标准标记，列表与详情一致' },
    { name: '樱花', domain: 'pt.yinghuapt.top', type: 'NexusPHP', list: 'torrents.php', free: 1, free2x: 0, note: '下载走 download.php?downhash 令牌链接，已单独适配；当前站内种子较少' },
];

export default defineComponent({
    name: 'VerifiedPanel',
    setup() {
        // 域名打码：每一段只留开头两个字符，后面全用 * 补齐，TLD 原样保留
        // totheglory.im -> to********.im / pt.keepfrds.com -> pt.******.com / open.cd -> op**.cd
        function maskDomain(domain) {
            const raw = String(domain || '').trim();
            if (!raw) return '';
            const parts = raw.split('.');
            if (parts.length < 2) return raw;
            return parts
                .map((seg, i) => {
                    if (i === parts.length - 1) return seg; // TLD 不动
                    if (seg.length <= 2) return seg;       // 两字符以内的段原样（如 pt 子域）
                    return seg.slice(0, 2) + '*'.repeat(Math.max(1, seg.length - 2));
                })
                .join('.');
        }

        return { sites: SITES, maskDomain };
    },
    template: `
        <div class="verified-panel">
            <el-card shadow="hover" style="margin-bottom:16px;">
                <template #header>
                    <strong>适配概括</strong>
                </template>
                <div style="line-height:1.95;color:#4b5563;">
                    <p style="margin:0 0 8px;">
                        PTBrush 的促销识别按站点分别适配：先读列表页自己的促销标记（图标、class、文案各站不同），
                        种子真正下载后再回查详情页，确认促销是否仍然有效。能稳定识别
                        <el-tag size="small" type="success" effect="plain">免费</el-tag>
                        <el-tag size="small" type="success" effect="plain">2X免费</el-tag>
                        的站点才列入下表；2X上传、50%/30%下载和 1/3/14 日返还种不参与刷流。
                    </p>
                    <p style="margin:0 0 8px;">
                        下表是已实际跑通并纳入维护的站点，共 {{ sites.length }} 个。核对以列表页和详情页能对上为准，
                        不同站点、不同时间段的表现会有差异；表内数字是核对当天首页抽样，会随发种变化，不代表固定配额。
                    </p>
                    <p style="margin:0;">
                        站点改版或促销规则调整后，适配结果可能变化，以最近一次实际核对为准。
                    </p>
                </div>
            </el-card>

            <el-card shadow="hover" style="margin-bottom:16px;">
                <template #header>
                    <div class="card-header-row">
                        <strong>已适配站点</strong>
                        <span style="color:#909399;font-size:13px;">共 {{ sites.length }} 个</span>
                    </div>
                </template>
                <el-table :data="sites" size="small" stripe style="width:100%;" class="verified-table">
                    <el-table-column label="站点" min-width="230">
                        <template #default="{ row }">
                            <div class="verified-site-name">{{ row.name }}</div>
                            <div class="verified-site-note">{{ row.note }}</div>
                        </template>
                    </el-table-column>
                    <el-table-column label="域名" min-width="165">
                        <template #default="{ row }">
                            <span class="verified-domain">{{ maskDomain(row.domain) }}</span>
                        </template>
                    </el-table-column>
                    <el-table-column label="类型 / 列表页" min-width="150">
                        <template #default="{ row }">
                            <div>{{ row.type }}</div>
                            <div class="verified-site-note">{{ row.list }}</div>
                        </template>
                    </el-table-column>
                    <el-table-column label="实测免费" width="90" align="center">
                        <template #default="{ row }">{{ row.free }}</template>
                    </el-table-column>
                    <el-table-column label="实测 2X免费" width="105" align="center">
                        <template #default="{ row }">{{ row.free2x }}</template>
                    </el-table-column>
                    <el-table-column label="适配状态" width="95" align="center">
                        <template #default>
                            <el-tag size="small" type="success" effect="plain">已适配</el-tag>
                        </template>
                    </el-table-column>
                </el-table>
                <div class="verified-cards">
                    <div class="verified-card" v-for="row in sites" :key="'m-' + row.domain">
                        <div class="verified-card-head">
                            <div class="verified-card-title">
                                <div class="verified-site-name">{{ row.name }}</div>
                                <div class="verified-card-note">{{ row.note }}</div>
                            </div>
                            <el-tag size="small" type="success" effect="plain">已适配</el-tag>
                        </div>
                        <div class="verified-card-meta">
                            <span class="verified-domain">{{ maskDomain(row.domain) }}</span>
                            <span>{{ row.type }}</span>
                            <span class="verified-site-note">{{ row.list }}</span>
                        </div>
                        <div class="verified-card-stats">
                            <span>实测免费 {{ row.free }}</span>
                            <span>实测 2X免费 {{ row.free2x }}</span>
                        </div>
                    </div>
                </div>
            </el-card>

            <el-card shadow="hover">
                <template #header>
                    <strong>反馈与联系</strong>
                </template>
                <div style="line-height:1.95;color:#4b5563;">
                    <p style="margin:0 0 8px;color:#1f2937;font-weight:600;">站点适配 / 抓取对不上</p>
                    <p style="margin:0 0 10px;">
                        一个人手上的站有限，做不到每个站都天生匹配。如果你的站没出现在上表，
                        或者跑起来发现某一站「该抓的没抓到、不该抓的抓进来了」，请到 GitHub 仓库的
                        <a href="https://github.com/xinya585/ptbrush/issues" target="_blank" rel="noopener">Issues</a>
                        里提交，附上站点地址、现象和复现步骤，方便按真实页面核对。
                    </p>
                    <p style="margin:0 0 10px;">
                        涉及登录态的测试账号或完整 Cookie 不要直接贴在公开 Issue 里；需要时在 Issue 里先说明情况。
                    </p>

                    <el-divider style="margin:22px 0 16px;" />

                    <p style="margin:0 0 8px;color:#1f2937;font-weight:600;">项目地址</p>
                    <p style="margin:0 0 10px;">
                        官网、Docker 镜像、源码仓库和 CookieCloud 都在下面，安装包下载与版本更新日志以官网为准。
                    </p>
                    <div class="verified-contact">
                        <div class="verified-contact-item">
                            <span class="verified-contact-label">官网</span>
                            <a href="https://zta.cc.cd/" target="_blank" rel="noopener">https://zta.cc.cd/</a>
                        </div>
                        <div class="verified-contact-item">
                            <span class="verified-contact-label">Docker</span>
                            <a href="https://hub.docker.com/r/xinya585/ptbrush" target="_blank" rel="noopener">hub.docker.com/r/xinya585/ptbrush</a>
                        </div>
                        <div class="verified-contact-item">
                            <span class="verified-contact-label">GitHub</span>
                            <a href="https://github.com/xinya585/ptbrush" target="_blank" rel="noopener">github.com/xinya585/ptbrush</a>
                        </div>
                        <div class="verified-contact-item">
                            <span class="verified-contact-label">CookieCloud</span>
                            <a href="https://cookie.scy.cc.cd/" target="_blank" rel="noopener">https://cookie.scy.cc.cd/</a>
                        </div>
                    </div>
                </div>
            </el-card>
        </div>
    `,
});
