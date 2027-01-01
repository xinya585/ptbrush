import { defineComponent } from 'vue';

/**
 * 详单内容面板：嵌在「参考数据」页的「适配详单」页签里。
 *
 * 把「已实测适配」的站点摊开给用户看：站点、域名、列表页、实测到的免费 / 2X免费 数量、
 * 判定方式（列表 + 详情页双校验）。下面再说明覆盖有限，欢迎通过 GitHub Issue 反馈站点适配问题。
 *
 * 页面是静态数据：站点适配情况由人工实测后写在这里，不依赖后端接口。
 */

// 表格与卡片都直接按这个数组顺序渲染，所以这里按住拼音首字母 A→Z 排（同名首字母再按全拼比），
// 新站插进来时按位置放好，别再把新站追加到末尾。
const SITES = [
    { name: '彩虹岛', domain: 'ptchdbits.co', type: 'NexusPHP', list: 'torrents.php', free: 7, free2x: 0, note: 'H&R 走详情页判定' },
    { name: '春天', domain: 'springsunday.net', type: 'NexusPHP', list: 'torrents.php', free: 27, free2x: 0, note: '1/3/14 日返还种不计入免费，按口径跳过' },
    { name: '瓷器', domain: 'hdwing.org', type: 'NexusPHP', list: 'torrents.php', free: 2, free2x: 0, note: '列表页促销位只有空占位，改读 promotion.php 优惠历史并按下/截止时间判定；H&R 详情页是注释占位，0 表示无考核，全站也不强制' },
    { name: '高清杜比', domain: 'uhddolby.com', type: 'NexusPHP', list: 'torrents.php', free: 73, free2x: 2, note: '标准标记，含 2X免费' },
    { name: '观众', domain: 'audiences.me', type: 'NexusPHP', list: 'torrents.php', free: 78, free2x: 0, note: '无 spstate 筛选器，靠正文标记识别' },
    { name: '海豚', domain: 'dicmusic.com', type: 'Gazelle', list: 'torrents.php?freetorrent=1', free: 3, free2x: 0, note: '音乐站，列表页带 freetorrent=1 直接只取免费种，按 tl_free 标记判剩余时间' },
    { name: '憨憨', domain: 'hhanclub.net', type: 'NexusPHP', list: 'torrents.php', free: 69, free2x: 0, note: 'Tailwind 版式，促销标签在标题后' },
    { name: '皇后', domain: 'open.cd', type: 'NexusPHP', list: 'torrents.php', free: 9, free2x: 4, note: '音乐站，2X免费 与 免费 分开认' },
    { name: '家园', domain: 'hdhome.org', type: 'NexusPHP', list: 'torrents.php', free: 10, free2x: 0, note: '标准标记，列表与详情一致' },
    { name: '馒头', domain: 'zp.m-team.io', type: 'M-Team', list: 'api/search', free: 17, free2x: 0, note: '按 API discount 字段判定' },
    { name: '猫站', domain: 'pterclub.net', type: 'NexusPHP', list: 'torrents.php', free: 59, free2x: 1, note: '标准标记，含 2X免费' },
    { name: '朋友', domain: 'pt.keepfrds.com', type: 'NexusPHP', list: 'torrents.php', free: 2, free2x: 0, note: '标题栏 [免费] 与页面别处 2X 图标分别判定' },
    { name: '麒麟', domain: 'hdkyl.in', type: 'NexusPHP', list: 'torrents.php', free: 5, free2x: 0, note: '标准标记，列表与详情一致' },
    { name: '肉丝', domain: 'rousi.pro', type: 'PeerGo', list: 'api/v1/torrents', free: 2, free2x: 0, note: 'PeerGo 接口，按 promotion 字段判定；下载种子需 Cookie' },
    { name: '天空', domain: 'hdsky.me', type: 'NexusPHP', list: 'torrents.php', free: 12, free2x: 0, note: '详情页含「同片其他版本」表格，只认本种标题区' },
    { name: 'TTG', domain: 'totheglory.im', type: 'NexusPHP', list: 'browse.php', free: 9, free2x: 0, note: 'browse 行含多个外链，已按行首精确切分' },
    { name: '我堡', domain: 'ourbits.club', type: 'NexusPHP', list: 'torrents.php', free: 7, free2x: 0, note: '顶部「热门海报」模块已排除' },
    { name: '樱花', domain: 'pt.yinghuapt.top', type: 'NexusPHP', list: 'torrents.php', free: 1, free2x: 0, note: '下载走 download.php?downhash 令牌链接，已单独适配；当前站内种子较少' },
];

export default defineComponent({
    name: 'VerifiedPanel',
    setup() {
        // 域名打码：每一段只留开头两个字符，后面全用 * 补齐，TLD 原样保留
        // totheglory.im -> to********.im / pt.keepfrds.com -> pt.ke******.com / open.cd -> op**.cd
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

        // 顶部四个统计：站点数、解析器类型数、抽样免费种合计、带 2X 免费的站数
        const totalFree = SITES.reduce((acc, row) => acc + (Number(row.free) || 0), 0);
        const free2xCnt = SITES.filter(row => Number(row.free2x) > 0).length;
        const typeCnt = new Set(SITES.map(row => row.type)).size;
        const maxFree = Math.max(1, ...SITES.map(row => Number(row.free) || 0));
        // 免费种数字后面的迷你条：按行内最大值取比例，一眼看出哪个站抽样量大
        function freePct(row) {
            const v = Math.max(0, Number(row.free) || 0);
            return Math.max(4, Math.round((v / maxFree) * 100));
        }

        return { sites: SITES, maskDomain, totalFree, free2xCnt, typeCnt, freePct };
    },
    template: `
        <div class="verified-panel">
            <div class="vx-summary">
                <div class="vx-summary-main">
                    <div class="vx-summary-title">促销识别按站点分别适配</div>
                    <p class="vx-summary-text">
                        先读各站列表页自己的促销标记（图标、class、文案各不相同），种子真正下载后再回查详情页，确认促销是否仍然有效。
                        只有能稳定识别
                        <el-tag size="small" type="success" effect="plain" disable-transitions>免费</el-tag>
                        <el-tag size="small" type="success" effect="plain" disable-transitions>2X免费</el-tag>
                        的站点才列入下表。刷流默认只选这两类；「刷流配置」里还能勾
                        <el-tag size="small" type="info" effect="plain" disable-transitions>2X上传</el-tag>
                        <el-tag size="small" type="info" effect="plain" disable-transitions>50%下载</el-tag>
                        或「不限制」，勾了这些种就会一起参与选种。1/3/14 日返还种没有对应的白名单开关，任何配置下都不参与刷流。
                    </p>
                </div>
                <div class="vx-stats">
                    <div class="vx-stat"><b>{{ sites.length }}</b><span>已适配站点</span></div>
                    <div class="vx-stat"><b>{{ typeCnt }}</b><span>解析器类型</span></div>
                    <div class="vx-stat"><b>{{ totalFree }}</b><span>抽样免费种</span></div>
                    <div class="vx-stat"><b>{{ free2xCnt }}</b><span>带 2X 免费</span></div>
                </div>
            </div>

            <el-card shadow="never" class="vx-card">
                <template #header>
                    <div class="vx-card-head">
                        <div>
                            <strong>已适配站点</strong>
                            <span class="vx-card-sub">数字是核对当天首页抽样，会随发种变化，不代表固定配额</span>
                        </div>
                        <el-tag size="small" type="success" effect="plain" disable-transitions>全部已适配</el-tag>
                    </div>
                </template>
                <el-table :data="sites" size="small" style="width:100%;" class="verified-table vx-table">
                    <el-table-column label="站点" min-width="210">
                        <template #default="{ row }">
                            <div class="vx-site">
                                <span class="vx-site-name">{{ row.name }}</span>
                                <span class="vx-type">{{ row.type }}</span>
                            </div>
                            <div class="vx-site-domain">{{ maskDomain(row.domain) }}</div>
                        </template>
                    </el-table-column>
                    <el-table-column label="列表页 / 接口" min-width="190">
                        <template #default="{ row }">
                            <code class="vx-path">{{ row.list }}</code>
                        </template>
                    </el-table-column>
                    <el-table-column label="实测免费" width="150">
                        <template #default="{ row }">
                            <div class="vx-free">
                                <span class="vx-free-num">{{ row.free }}</span>
                                <span class="vx-free-bar"><i :style="{ width: freePct(row) + '%' }"></i></span>
                            </div>
                        </template>
                    </el-table-column>
                    <el-table-column label="2X免费" width="90" align="center">
                        <template #default="{ row }">
                            <span v-if="row.free2x" class="vx-2x">{{ row.free2x }}</span>
                            <span v-else class="vx-none">—</span>
                        </template>
                    </el-table-column>
                    <el-table-column label="适配说明" min-width="300">
                        <template #default="{ row }">
                            <span class="vx-note" :title="row.note">{{ row.note }}</span>
                        </template>
                    </el-table-column>
                </el-table>

                <div class="vx-foot">
                    站点改版或促销规则调整后，适配结果可能变化，以最近一次实际核对为准；
                    发现本站识别有偏差，可在 GitHub Issue 反馈站点与种子的截图。
                </div>

                <div class="verified-cards">
                    <div class="verified-card" v-for="row in sites" :key="'m-' + row.domain">
                        <div class="verified-card-head">
                            <div class="verified-card-title">
                                <div class="vx-site">
                                    <span class="vx-site-name">{{ row.name }}</span>
                                    <span class="vx-type">{{ row.type }}</span>
                                </div>
                                <div class="verified-card-note">{{ row.note }}</div>
                            </div>
                            <span class="vx-free-num">{{ row.free }}</span>
                        </div>
                        <div class="verified-card-meta">
                            <span class="verified-domain">{{ maskDomain(row.domain) }}</span>
                            <code class="vx-path">{{ row.list }}</code>
                            <span v-if="row.free2x" class="vx-2x">2X {{ row.free2x }}</span>
                        </div>
                    </div>
                </div>
            </el-card>
        </div>
    `,
});
