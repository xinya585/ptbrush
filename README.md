# PTBrush

一个自用的 PT 站点刷流工具：Flask 后端 + Vue 3 / Element Plus 前端，提供 Linux 原生二进制（不依赖 Docker）和 Docker 镜像两种运行方式。支持多站点、多下载器、免费种筛选、自动删种和可视化仪表盘。

- Linux 安装包：`ptbrush-linux-amd64.tar.gz`（GitHub Releases，原生二进制）
- 镜像：`xinya585/ptbrush:latest`（统一用 latest，不指定版本号）
- 平台：`linux/amd64` / `linux/arm64`（安装包当前提供 amd64）
- 端口：默认 `44445`

## 安装方式

### Linux 原生安装（推荐，无需 Docker）

要求 x86_64、systemd、glibc ≥ 2.31（Debian 11 / Ubuntu 20.04 及以上）。

```bash
curl -fsSL https://raw.githubusercontent.com/xinya585/ptbrush/main/deploy/linux/install.sh | sudo bash
```

自定义端口和数据目录：

```bash
curl -fsSL https://raw.githubusercontent.com/xinya585/ptbrush/main/deploy/linux/install.sh | sudo bash -s -- --port 8080 --data /srv/ptbrush
```

装完打开 `http://<机器IP>:44445`。程序在 `/opt/ptbrush`，数据在 `/var/lib/ptbrush`，systemd 服务名 `ptbrush`。

管理菜单：

```bash
sudo ptbrush
```

菜单包含启动 / 停止 / 重启、升级到最新版、修改端口、查看日志、备份数据、从备份恢复、卸载；第 10 项可直接安装 qBittorrent 4.3.9。也支持命令行 `sudo ptbrush status`、`sudo ptbrush upgrade`、`sudo ptbrush backup`、`sudo ptbrush install-qb`。

### 一键安装 qBittorrent 4.3.9

```bash
sudo ptbrush install-qb
```

会在本机安装 qBittorrent 4.3.9 静态二进制，创建 `qbittorrent` 系统用户和 systemd 服务 `qbittorrent-nox`，数据目录 `/var/lib/qbittorrent`。WebUI 默认使用 8080，端口被占用时自动顺延到 8081–8100。安装完成后会直接打印 WebUI 地址、账号 `admin` 和随机密码；密码同时保存在 `/etc/ptbrush-qbittorrent.env`（仅 root 可读）。在 PTBrush 的「下载器配置」里填 `http://127.0.0.1:<端口>` 即可。

离线安装：从 Releases 下载 `ptbrush-linux-amd64.tar.gz`，解压后执行：

```bash
tar -xzf ptbrush-linux-amd64.tar.gz
sudo bash ptbrush/install.sh --asset ./ptbrush-linux-amd64.tar.gz
```

### Docker

见下方「Docker 快速开始」。

## 功能

**站点管理**
- 三种解析器：NexusPHP（填地址 + 浏览器 Cookie，覆盖绝大多数国内 PT 站）、M-Team（x-api-key 鉴权）、PeerGo（API Key + Cookie）
- 站点可另填 RSS 地址：填了就用 RSS 取种（带 passkey 直链下种），Cookie 改为逐条打开 `details.php` 核对促销、H&R、免费截止、体积、做种数；列表页不稳或有反爬的站也能正常刷。不填 RSS 则仍走列表页
- 每张站点卡片有「测种」按钮：按当前配置模拟抓取一次，逐条列出种子名、促销、体积、做种/下载、发布时间、免费剩余、H&R、评分和「按刷流设置能否加种」，只读不落库、不加种；RSS 被站点限流会明确提示，不会显示成「抓到 0 条」
- 工具栏「同步 qB 种子」：扫描 qB 分类里手工加进来的种子，从 `.torrent` 的 comment / tracker 反推站点与种子 ID，再用站内搜索 + 体积校验兜底，补齐促销、免费截止、H&R 与体积后写进种子库。补齐之后这些种子才会计入下载位、参与删种和统计
- 支持全局代理（HTTP / HTTPS / SOCKS5 / SOCKS5H）：系统设置里保存后立即生效，站点卡片上的「代理」开关单独控制该站是否走代理
- 站点卡片展示上传量 / 下载量 / 分享率 / 做种数，可刷新、编辑、新增、删除；排序只保留「中文名称」和「上传量」
- 批量清理：站点页工具栏有「删除无效站点」（只删最近一次刷新失败为异常的站，待抓取/已停用的保留）和「删除全部站点」（清空站点配置，连带相关的 API Key 与刷流引用），两个按钮都有确认框并列明要删的站
- 站点库（pre-dessert-sites）：195 个站点的域名→中文名映射与 128px 图标，每周一 04:19 自动同步，也可手动「立即更新」

**刷流**
- 快速开始内置三套刷流配置预设：通用刷流、保种优先、大硬盘盒子；先预览差异再导入，只覆盖促销、体积、做种、删种条件等刷流参数（每套 27 项，含黑车 / 慢车、添加超时、每小时加种上限、最长休眠、新种自动汇报），不改站点、下载器、保存目录
- 「存为我的套餐」存的是**个人快照**，共 49 项：上面的刷流参数 + 每轮删种上限、删种时间窗、工作时间、包含 / 排除关键词、保护标签 / 分类、qB 分类名、失败退避、抓种 / 加种轮值、低速判定窗口；套用回来能原样恢复。站点名单（`target_sites` / `target_none`）不进去——旧套餐复活已删站点会让刷流静默空转，站点选择请到站点页改
- 选种条件：促销类型（free / free_2x / 2x / half_down / all）、体积区间、做种人数、发布时间、排除 H&R、免费剩余时间门槛
- 运行控制：刷流间隔、检查周期、下载位上限、最小剩余磁盘空间、工作时间段
- 站点体积配额：每站一个 GiB 上限。站点配置里给某一站填「站点体积上限」就按它算，没填的站用刷流配置里的「默认站点体积配额」（两处都填 0 = 不限制）。按 qB 站点标签统计该站已完成与下载中的合计体积：抓种前本站已占 ≥ 上限就这一轮不抓这个站，加种前算「已占用 + 这颗体积」超过上限就跳过并写进诊断报告（「站点体积配额已满」），把永久保种变成有额度的保种
- 失败站点按退避时间跳过，不会每轮重试
- 下载器可配多个（别名区分），站点按别名绑定；支持账号密码或 qBittorrent v5.2+ 的 API Key
- 1.2.3 起「策略中心」下线：规则引擎、策略 API、规则页与旧策略数据表均已移除，刷流参数统一由配置预设与「刷流配置」页管理
- 1.2.4 起升级入口按部署形态区分：Docker 不显示「程序升级」，Windows 便携版仍用 zip 自动替换，Linux 原生安装可在网页内检查更新并一键升级

**删种**（每条规则可单独开关）
- 做种时长达到上限
- H&R 种子做种时长
- 分享率达到目标
- 低速下载持续 N 分钟（只看下载速度，不占下载位的那部分种子不会被误删）
- 低速上传持续 N 分钟（盒子专用）：只监测**已经下载完成**的种子，上传速度一直低于阈值（单位 MiB/s）满 N 分钟就删掉腾保种位；独立开关、默认关闭，关着时两个数字只是草稿；H&R 种子不参与
- 无上传超时
- 免费结束前 N 分钟
- 促销失效（不再是免费/2X）
- 长期处于等待状态
- 手动删除
- 黑车：下载速度高、上传速度极低，两个条件同时连续满足 N 分钟才删（占满下行却不产上传的形态）
- 慢车：下载与上传双低，两个条件同时连续满足 N 分钟才删（比单看下载速度更准）
- 添加超时：加入下载器超过 N 小时还没下完就删，不看状态和速度

1.3.6 起还支持三条横向约束：
- 保护标签 / 分类：qB 里带这些标签或属于这些分类的种子不参与任何自动删种（含免费到期与促销失效）
- 删种时间窗：只在设定时段执行条件类删种（如 `8-22`），免费到期与促销失效不受窗口约束
- 分享率口径可切换：`download`（上传/下载）或 `size`（上传/种子体积）

删种都会写入记录表，仪表盘按规则分类展示最近 60 条；同一 hash 在 180 秒内重复写入会去重。

**参数广场**
- 按站点逛的广场：第一页是 PT 站点列表，默认铺出站点库收录的全部站点（196 个，站点 LOGO + 站名，图标取自站点库，缺图用站名首字兜底），同一个站的备用域名合并成一条；点进某个站才看该站被分享的参数，不绑定站点的集中在「通用参数」，可勾「只看已配置站点」，也能按站名或域名搜
- 参数卡显示名称、说明、参数项数、套用次数，分享者 IP 默认打码成 `1.2.3.x`，站点页内可切「最新 / 最热」并搜索
- 套用前逐项列出与当前配置的差异，可一键套用（立即生效）或只存进自定义位 1-3（已有内容会先确认覆盖）
- 分享时「分享哪套」读你自己的套餐命名：当前配置标出匹配到哪一套，自定义位显示你起的名字，空位置灰；名称按「站点 · 套餐」自动填好
- 只上传刷流参数（38 项白名单），站点、Cookie、API Key、下载器地址、保存目录、qB 分类名都会被剔除；提交时逐项校验范围和区间顺序。「导出我的套餐」同样只导这 38 项，被剔除的个人规则项会列在 `omitted_keys` 里，不会夹带出去
- 发布成功的机器记下删除令牌，「我的分享」可随时撤回；同一 IP 每天最多 3 条
- 公网接口默认 `https://share.133132131.xyz`（Cloudflare Worker + D1，与 `share.zta.cc.cd`、`api.zta.cc.cd` 同一份数据），可用环境变量 `PTBRUSH_SHARE_API` 指向自建实例（优先级最高）；连不上只影响这一页，刷流照常

**搜片**
- TMDB 搜影视 → 一次用多个 PT 站搜资源，海报墙按相关度排序，点海报直接看简介、评分、演职员
- 资源列表带分辨率 / 促销 / 中字 / 特效字幕、按体积或做种排序，可一键下载种子到下载器
- 搜片站点开关与刷流站点名单完全独立，单独存在 `data/search.json`；TMDB Key、接口地址、语言也在同一页配置，改完立即生效

**消息通知**
- 4 种渠道：企业微信自建应用、企业微信群机器人、Telegram、飞书（签名）
- 按事件订阅：加种 / 刷流被挡 / 删种 / H&R 保护 / 站点异常 / 系统启动 / 每日汇总；短时间内的同类事件合并成一条，另有每小时上限与静默时段
- 「站点异常」覆盖抓种失败、站点账号数据抓取失败和 Cookie 失效，推送里带具体原因（页面解析错、登录失败、RSS 被限流…），同一批站点 6 小时内只提醒一次
- 每个渠道可单独试发，另有「样例」按事件预览排版；每次发送都记进发送记录（含失败原因），可一键清空
- 企业微信自建应用需要在管理后台「企业可信IP」里加上程序的出口公网 IP，接收人还要在应用的「可见范围」内，否则消息发不出去或收不到
- 出口 IP 不固定时（多拨、出口会变、没有固定公网 IP），把「API 地址」填成一个你自己能控制的固定出口反代地址即可（需保留 `/cgi-bin/*` 路径、查询串和请求体原样透传到 `https://qyapi.weixin.qq.com`，跳转式代理不行）；不填就用官方地址、走本机出口
- 渠道凭据和站点 Cookie 一样明文存在配置里，配置文件别外传

**其他**
- 仪表盘：总上传/下载、实时速度、剩余空间、活跃种子、刷流站点账号数据（每 10 分钟更新）、删种记录
- CookieCloud 同步：把浏览器 Cookie 按域名写进站点（同一站点分散在多个 cookie 域时自动合并，不会只写一半），公共服务器默认 `https://cookie.scy.cc.cd`
- 登录密码保护、日志页自动刷新（8 秒）、系统设置里可改密码
- 备份与恢复：系统设置里「导出备份」把配置、库、账号数据、缓存打成一个 zip；换设备时在新机器「导入备份」，导入后点「重启生效」即恢复（导入前自动再备份一份，中途失败会回滚）
- 更新说明弹窗：升级后第一次打开会弹「这一版改了什么」，按版本号各弹一次，可勾「不再显示更新提示」；弹窗里的「更新日志」按钮打开官网更新页，点顶部版本号也能随时调出来
- 升级：Docker 版换镜像即可（`docker compose pull && docker compose up -d`，`data` 目录不动，设置里不显示升级入口）；Windows 便携版托盘右键「检查更新」自动下载替换；Linux 原生安装直接在「系统设置 → 程序升级」里检查更新并一键升级（也可 `sudo ptbrush` 选「升级」）

## Docker 快速开始

```yaml
services:
  ptbrush:
    image: xinya585/ptbrush:latest
    container_name: ptbrush
    restart: always
    network_mode: host
    environment:
      - PUID=1000
      - PGID=1000
      - WEB_PORT=44445
    volumes:
      - /path/to/ptbrush/data:/app/data
      - /vol2/1000/刷流:/vol2/1000/刷流   # 与 qB 里填的保存路径完全一致（换成你自己的）
```

```bash
docker compose up -d
```

浏览器打开 `http://<NAS-IP>:44445`。

### 保存目录要挂进容器（1.4.20 起）

孤儿文件检测、以及删种后补删残留文件，都要直接读 qBittorrent 的保存目录。所以除了 `data`，还要把 qB 的保存路径**按相同路径**挂进容器：容器里的路径必须和 qB 里配的保存路径一字不差。

```yaml
    volumes:
      - /path/to/ptbrush/data:/app/data
      - /vol2/1000/刷流:/vol2/1000/刷流      # 左=宿主机路径，右=容器内路径，两边必须一样
```

- 不要改写成 `/downloads` 之类的短路径：qB 报回来的 `save_path` 是宿主机上的原路径，容器里对不上就当没挂载。
- 需要读写权限（检测只读，清理要删），别挂成 `:ro`。
- 只读挂载或没挂载时，点「孤儿文件检测」会直接提示「目录读不到」，扫不到任何文件，也不会删东西——不会误删。
- 挂完检查一下：

```bash
docker exec ptbrush ls /vol2/1000/刷流 | head
```

能列出文件就对了。SSH 直接跑容器（不用 compose）时同理：

```bash
docker run -d --name ptbrush --network host --restart always \
  -e PUID=1000 -e PGID=1000 -e WEB_PORT=44445 -e TZ=Asia/Shanghai \
  -v /path/to/ptbrush/data:/app/data \
  -v /vol2/1000/刷流:/vol2/1000/刷流 \
  xinya585/ptbrush:latest
```

Windows 便携版与 Linux 原生安装不需要挂载：程序和 qB 在同一台机器上，直接读本机路径。

### 环境变量

| 变量 | 说明 | 默认 |
| --- | --- | --- |
| `PUID` | 运行容器的用户 UID，挂载目录的属主要对上 | 镜像内 `app` 用户 |
| `PGID` | 对应 GID | 同上 |
| `WEB_PORT` | Web 端口，示例统一 `44445` | `44445` |

### 为什么用 host 网络

PTBrush 要直接访问 qBittorrent，宿主机上的 qB 填 `http://127.0.0.1:<端口>` 最省事；而且站点抓取、CookieCloud 都按容器的真实网络走。用 host 网络时容器和宿主共用端口空间，`WEB_PORT` 不能和已有服务冲突。若要改成桥接，把 `network_mode` 换成 `ports: ["44445:44445"]`，qB 地址改填宿主 IP。

## 首次使用

1. 打开页面，用 `data/config.toml` 里 `[web].password` 登录；该项默认为空，建议进「系统设置」先设一个密码。
2. 「下载器配置」里加 qBittorrent：别名、地址、账号密码（或 API Key）、默认保存路径。第一个是主下载器，剩余空间/任务数/限速按它判断。
3. 「站点配置」里加站点：域名 + Cookie（NexusPHP 类）、域名 + x-api-key（M-Team）、域名 + API Key + Cookie（PeerGo）。同一排的「上传限速」控制本站种子加进 qB 后的单种上传限速，单位 MiB/s，默认 100，填 0 表示不限速；取值要对照站点规则里的速度上限，超速、刷流是封号主因，页面里有须知与免责说明。站点上的「下载器」按别名选，需要走代理的站打开「代理」开关。
4. 「快速开始」里选一套刷流配置预设（通用刷流 / 保种优先 / 大硬盘盒子），点「预览」确认差异后「导入」；也可以直接去「刷流配置」逐项调整，保存后立即生效。
5. 「仪表盘」看实时状态与删种记录。

## 刷流机制要点

- 刷流任务按「刷流间隔」跑一轮；「检查周期」负责检查已下载种子的状态（做种、删种）。
- 只有促销类型命中、体积/做种数/发布时间满足、且不在 H&R 排除范围的种子才会被加入。
- 剩余磁盘低于阈值、或下载位已满时不会再加种。
- 活动种子数超过下载位上限不会立刻删，交给删种规则去处理。
- 站点连续失败会按「加种失败退避」跳过，避免撞 429；站点 429 时也会进入冷却。
- 1.3.0 起多站点刷流可开启两个独立轮值开关：`抓种站点轮值` 让每个抓种周期只抓一个站、按顺序轮换；`下载位站点轮值` 让并发下载位按站点轮流分配。两者默认关闭，保持老配置行为。
- 1.3.1 起每个站点可单独设「上传限速」（`upload_limit`，单位 MiB/s，默认 100，填 0 跟随下载器全局），加种时写入 qB 该种子的上传上限；超速上传、异常刷流才是封号主因，限速设低只影响分享率与 H&R 考核。
- 1.3.3 起站点可只靠 RSS 抓种：填了 RSS 地址就按 RSS 取种、用 RSS 里的 passkey 直链下种，Cookie 只在「详情页核对」时用来逐条读 `details.php`，促销、H&R、免费截止不再从标题文字猜。
- 1.3.5 起手工加的种子能补齐：同步任务按 comment / tracker 反推站点与种子 ID，站内搜索 + 体积校验兜底，识别不出来的会写明卡在哪一步，不会闷声跳过。
- 1.3.6 起给抓种和加种各加两道闸（都默认关闭，不配置即保持原行为）：`fetch_max_sleep_minutes`（最长休眠，超过 N 分钟没成功抓种就整轮丢弃本次结果、只更新时间戳，避免恢复后新种一次涌入）、`max_add_per_hour`（每小时加种上限）、站点级 `options.fetch_interval`（单站抓种周期，0 跟随全局）、`max_global_dl_speed` / `max_global_up_speed`（下载器速度闸，qB 整体速度到阈值就不加种）；新种默认在加种后 5 分钟、每分钟 reannounce 一次（`auto_reannounce` / `reannounce_minutes`）。

## 数据目录

容器内 `/app/data`，建议挂到宿主固定目录：

```
data/
├── config.toml        # 全部配置（刷流、下载器、站点、Web 密码）
├── ptbrush.db         # SQLite：站点数据、种子状态、刷流失败记录、删种记录
├── ptbrush.log        # 运行日志（10MB 轮转，保留 10 天）
├── brush_report.json  # 每轮刷流的诊断快照
├── ui_state.json      # 界面状态（已读过哪一版的更新说明）
├── search.json        # 搜片站点开关与 TMDB 配置
├── backups/           # 导出的备份包、导入前自动备份
└── predessert/        # 站点库（图标、适配映射、同步报告）
```

备份只需要拷 `data/` 目录；换机器时整目录搬过去即可。

## 常用接口

页面之外也可以用 HTTP 直接查：

- `GET /api/version` — 版本（免登录）
- `GET /api/config` — 全部配置
- `GET /api/sites` — 站点列表与账号数据
- `GET /api/stats` — 下载器实时状态与种子列表
- `GET /api/brush/report` — 最近一轮刷流诊断
- `GET /api/brush/deletions?limit=60` — 删种记录
- `POST /api/brush/run` — 手动跑一轮刷流
- `GET /api/whatsnew` — 本版更新说明（含是否已读）
- `POST /api/whatsnew/dismiss` — 记下「不再显示更新提示」
- `POST /api/sites/qb-sync` — 同步 qB 里手工加的种子（`apply=false` 只预览不写库）
- `GET /api/backup/info` — 备份状态与已有备份包
- `GET /api/backup/export` — 导出备份 zip
- `POST /api/backup/import` — 导入备份（multipart 上传）
- `POST /api/backup/restart` — 导入后重启生效

## 常见问题

**Q：qB 登录失败？**
先确认容器能访问该地址（host 网络下 qB 在同一台机器就用 `http://127.0.0.1:<端口>`）、账号密码正确、qB 的 WebUI 没有被 IP 白名单限制。「下载器配置」里有「测试连接」，失败原因会直接提示；qB v5.2.0 以上也可以改用 API Key 登录，绕过密码。

**Q：站点报「读取站点失败」**
多数是 Cookie 过期或被站点反爬拦了，先在浏览器重新登录该站、更新 Cookie，再看日志页的具体错误。

**Q：改了刷流间隔没生效？**
刷流配置保存后会重排调度，但当前正在跑的那一轮不会中断；等这一轮结束才按新间隔走。

**Q：删种记录能留多久？**
没有过期清理，只按条数展示最近 60 条，历史都在 `ptbrush.db` 的 `brushdelrecord` 表里。

**Q：孤儿文件检测提示「目录读不到」？**
说明 qB 的保存目录没有挂进容器，或者挂进去的路径和 qB 里填的不一样。按「保存目录要挂进容器」那一节把同一路径映射加上（例如 `- /vol2/1000/刷流:/vol2/1000/刷流`），重建容器后再点一次；检测只读，没挂载时不会删任何东西。Windows / Linux 原生安装没有这个问题。

**Q：容器版怎么升级？**
`docker compose pull && docker compose up -d`。容器里的代码在镜像内，程序没法替换自己，所以 Docker 版设置页不显示「程序升级」入口；`data` 目录不动，配置和记录都在。

**Q：Linux 原生安装怎么升级？**
「系统设置 → 程序升级」点「检查更新」，再点「立即升级」：下载 `tar.gz`、校验 SHA256、替换 `/opt/ptbrush/app` 下的程序文件（备份上一版，失败回滚），然后退出由 systemd 拉起，数据目录 `/var/lib/ptbrush` 不动。第一次若提示权限不足，执行一次 `sudo chown -R ptbrush:ptbrush /opt/ptbrush/app`（数据不动）即可；也可以重新跑最新安装脚本。也可以用 `sudo ptbrush` 选「升级」。

**Q：换机器怎么迁移？**
旧机器「系统设置 → 备份与恢复 → 导出备份」，新机器装好后「导入备份」再点「重启生效」。站点配置、下载器、CookieCloud 凭据、账号数据、缓存都会一起搬过去。

**Q：忘记 Web 访问密码怎么办？**
PTBrush 的 Web 密码没有做哈希，明文保存在 `data/config.toml` 的 `[web].password`。直接编辑这个文件即可，不需要重装：
- Docker：宿主机挂载的 `data/config.toml`，也可在容器内查看 `docker exec <容器名> grep -A5 '^\[web\]' /app/data/config.toml`；
- Linux 原生：`/var/lib/ptbrush/config.toml`；
- Windows 便携版：程序目录下的 `data\config.toml`。

把 `password = "旧密码"` 改成新密码，保存后重启 PTBrush：Docker 执行 `docker restart <容器名>`，Linux 执行 `sudo systemctl restart ptbrush`，Windows 退出托盘程序后重新打开。改完刷新页面重新登录。`password` 留空会关闭 Web 登录保护，公网环境不要留空。

## 版本

统一用 `latest`，部署时不用写版本号，`latest` 始终指向最新构建。实际版本看页面左上角或 `GET /api/version`，`VERSION` 文件用于构建与 Windows 升级清单比对。

## 说明

本项目基于 [huihuidehui/ptbrush](https://hub.docker.com/r/huihuidehui/ptbrush) 的运行时与依赖，在其之上重写了站点管理、选种/删种逻辑与前端界面；容器镜像以该镜像为基础层，只替换 `/app` 下的源码。
## 从源码运行与构建

源码直接跑：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python main.py --port 44445 --data ./data
```

构建 Linux 原生包（需要 Docker，产物在 `dist/`）：

```bash
bash deploy/linux/build.sh
```

脚本会打出 `dist/ptbrush-linux-amd64.tar.gz` 和对应的 `.sha256`。安装器与菜单源码在 `deploy/linux/`。