# 抽派生 · PARO DRAW

> 粉丝向娱乐小站：从「彰人池」「冬弥池」各抽一个派生组成配对，还有小概率抽到彩蛋。

非盈利同人向项目，网页端独立于机器人进程运行，数据各自隔离。

---

## 功能一览

| 功能 | 说明 |
| --- | --- |
| 抽派生 | 每次 1–3 连抽；可固定一方（指定彰人 / 冬弥的某个派生） |
| 彩蛋 | 3% 狐兔类特殊结果（狐狸、兔子、狐兔、狐兔饭、松饼、曲奇），3% 做饭 |
| 派生池 | 浏览全部条目（彰人 33 / 冬弥 32）+ 6 张特殊卡片，支持搜索、筛选、分页 |
| 趣味数据 | 全站彰人 / 冬弥 / 组合 TOP 10 |
| 我的记录 | 个人历史、做饭次数统计，可一键导出 PNG |
| 更新公告 | 改一个 JSON 文件即可发布，未读时导航显示 NEW |

## 技术栈

| 层 | 选型 |
| --- | --- |
| 后端 | FastAPI + aiosqlite（SQLite WAL），Python 3.11+ |
| 前端 | 原生 HTML / CSS / JS，无构建步骤 |
| 图片导出 | html2canvas 1.4.1 + 自托管 Noto Sans SC（浏览器内生成，2× 分辨率） |
| 部署 | Docker（`read_only` + 非 root UID 10001）+ Nginx |
| 测试 | `pytest`（后端）+ `node --test`（公告解析） |

## 快速开始

```powershell
python -m pip install -e ".[test]"
python -m uvicorn app.main:app --reload
```

打开 `http://127.0.0.1:8000`。

```powershell
python -m pytest
node --test
```

⚠️ 本地调试三件事：端口固定 8000（来源白名单只认它）；连抽前设 `PARO_DRAW_COOLDOWN_SECONDS=0`；
**不要双击 `index.html`**（`file://` 下 CSP 与 fetch 全部失效，页面会静默失败）。

## 目录结构

```
paro_web/
├─ app/
│  ├─ main.py           # 应用装配、安全响应头、CSP、静态资源版本化
│  ├─ config.py         # 环境变量 → Settings
│  ├─ domain/           # 抽取逻辑与领域模型（纯函数，无 IO）
│  ├─ services/         # 目录快照与热重载、抽取服务、公告
│  ├─ repositories/     # SQLite 读写（WAL）
│  ├─ web/              # API 路由、会话 Cookie、限流、错误处理
│  └─ static/           # 前端页面 + 导出用的字体与库
├─ content/             # 本地内容副本：两个 JSON + 头像素材（素材不入库）
├─ data/                # SQLite 与公告（Git 忽略）
├─ deploy/              # Nginx 配置与 ECS 部署步骤
└─ tests/               # pytest + node --test
```

## 接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/api/v1/session` | 建立匿名访客 Cookie |
| GET | `/api/v1/catalog` | 派生池、彩蛋概率、素材 URL |
| POST | `/api/v1/draw` | 抽派生 |
| GET | `/api/v1/me` | 个人记录（分页） |
| GET | `/api/v1/me/report` | 个人总览统计 |
| GET | `/api/v1/me/stats` | 个人做饭次数等汇总 |
| DELETE | `/api/v1/me/history` | 清空个人记录 |
| GET | `/api/v1/community-stats` | 全站趣味数据 |
| GET | `/api/v1/announcements` | 公告列表 |
| GET | `/healthz` | 健康检查（内容 + 数据库） |

## MySekai 群友入口

入口地址是 `/roomlist`（刻意用中性名字，首页不再挂链接、旧地址 `/mysekai` 直接 404，避免被搜到）：先输入群共享密码，再上传 MySekai
响应体，生成四场景资源地图与 916×1076 材料汇总卡。页面只收响应体，不需要 HAR
或请求头。

### 接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/api/v1/mysekai/auth` | 共享密码换 12h 会话 Cookie |
| GET | `/api/v1/mysekai/session` | 当前是否已解锁 |
| DELETE | `/api/v1/mysekai/session` | 退出 |
| POST | `/api/v1/mysekai/submit` | 上传响应体 → 两张图 |
| POST | `/internal/v1/mysekai/bind` | Bot 专用：校验 Haruki 公开资料并建立绑定 |
| GET | `/internal/v1/mysekai/query?qq=` | Bot 专用：查询绑定 |
| POST | `/api/v1/mysekai/ingest` | 移动端抓包模块上报原始响应体（Bearer + `X-Mysekai-Game-Id`，无需会话） |
| POST | `/internal/v1/mysekai/unbind` | Bot 专用：解除绑定 |

### 绑定（Bot 侧）

Bot 在群里确认用户 ID 后调用：

```bash
curl -X POST http://127.0.0.1:8000/internal/v1/mysekai/bind \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <PARO_MYSEKAI_INTERNAL_TOKEN>" \
  -d '{"qq":"123456789","game_user_id":"7440000000000000000","server":"cn"}'
```

绑定是严格一对一：一个 QQ 只能绑定一个游戏 ID，一个游戏 ID 也只能绑定一个 QQ；
换绑必须先由本人在群内执行解绑。Haruki 查询只能确认账号存在并读取公开资料，不能证明
指令发送者实际拥有该账号。`/internal/` 不经过浏览器 Origin 校验，但必须带 Bearer 密钥，
生产 Nginx 会直接拦截公网对该路径的访问。

后端请求 Haruki 工具箱公开 API：

```
GET {PARO_MYSEKAI_HARUKI_BASE}/api/public/cn/suite/{game_id}
    ?key=userGamedata,userProfile,userDecks,userCards
```

拿到 `userGamedata.name`、当前 deck、队长卡，并下载/缓存 96×96 队长卡头像。
用户在 Haruki 侧未开启公开权限时返回 404，绑定会被拒绝。

### 上传校验

页面要求填 QQ + 游戏 ID，两项只用 180 天浏览器 Cookie 记住上次输入；服务端不提供
公开的 QQ → ID 查询接口。上传时服务端核对「填写的 ID == 该 QQ 的绑定 ID」，
不一致直接拒绝出图。响应体本身不含游戏 ID，所以这是**绑定一致性校验**，
不是“文件归属证明”；每次上传仍记录响应体 SHA-256 供核对。校验通过后会重新查询
Haruki：404 仍拒绝，网络错误或 5xx 才使用数据库中的最近一次公开资料缓存。

出图由独立的 MySekai 服务完成（默认 `PARO_MYSEKAI_SERVICE_URL=http://127.0.0.1:8765`），
不在浏览器里跑。成功后页面展示两张图并可下载；同时：

- 卡面叠加 Haruki 昵称、游戏 ID、队长卡头像；
- 地图底部加 `昵称 · ID · Haruki` 脚注。

### 群推送 webhook（可选）

设置 `PARO_MYSEKAI_PUSH_URL` 后，后端在出图成功时向该地址 POST：

```json
{
  "upload_id": "6d082f2c-4e04-4b5f-9ef5-c6fb895d9387",
  "qq": "123456789",
  "game_user_id": "7440000000000000000",
  "nickname": "玩家昵称",
  "map_png_base64": "...",
  "card_png_base64": "..."
}
```

带 `PARO_MYSEKAI_PUSH_TOKEN` 时加 `Authorization: Bearer <token>`。
Bot 固定投递到 `MYSEKAI_GROUP_ID`，不接受网页指定群号，并用 `upload_id` 持久化去重。
推送失败不影响网页出图，页面只显示“推送失败”，不提供重新推送按钮。

## 配置

环境变量样例见 `.env.example`。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `PARO_ENV` | `development` | `production` 时关闭 `/docs` |
| `PARO_DATABASE_PATH` | `data/paro_web.sqlite3` | 与 Bot 统计数据物理隔离 |
| `PARO_CONTENT_DIR` | `content` | 条目 JSON 目录（生产 `/bot-data/paro`） |
| `PARO_IMAGES_DIR` | `<CONTENT_DIR>/images` | 头像目录（生产 `/bot-data/images`） |
| `PARO_ANNOUNCEMENTS_PATH` | `data/announcements.json` | 公告文件 |
| `PARO_COOKIE_SECURE` | 随环境 | HTTPS 站点必须为 `true` |
| `PARO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | 域名白名单 |
| `PARO_ALLOWED_ORIGINS` | `http://localhost:8000,…` | 写操作来源白名单 |
| `PARO_DRAW_COOLDOWN_SECONDS` | `5` | 起始冷却，`0` 关闭 |
| `PARO_STATS_CACHE_SECONDS` | `60` | 社区统计缓存秒数，`0` 关闭 |
| `PARO_BOT_DATA_DIR` | `/akito_bot/data` | Compose 挂载的 Bot 数据目录 |
| `PARO_MYSEKAI_PASSWORD` | 空 | 群友入口共享密码；留空则功能关闭 |
| `PARO_MYSEKAI_SESSION_SECRET` | 随机 | 会话 Cookie 的 HMAC 密钥；生产必须固定 |
| `PARO_MYSEKAI_SERVICE_URL` | `http://127.0.0.1:8765` | MySekai 出图服务 |
| `PARO_PUBLIC_BASE_URL` | 空 | 全量卡片链接的公网前缀，如 `https://akitoya.top`；留空则不支持全量链接 |
| `PARO_MYSEKAI_HARUKI_BASE` | `https://toolbox-api-direct.haruki.seiunx.com` | Haruki 工具箱公开 API |
| `PARO_MYSEKAI_ASSET_BASE` | `https://sekai-assets.haruki.seiunx.com` | 队长卡资源 CDN |
| `PARO_MYSEKAI_MASTER_BASE` | `https://sekai-api-cdn.haruki.seiunx.com` | 卡牌主数据 CDN |
| `PARO_MYSEKAI_INTERNAL_TOKEN` | 空 | Bot 调内部绑定接口的 Bearer 密钥 |
| `PARO_MYSEKAI_PUSH_URL` | 空 | 群推送 webhook；留空则只出图 |
| `PARO_MYSEKAI_PUSH_TOKEN` | 空 | 推送 webhook 的 Bearer token |
| `PARO_MYSEKAI_PIPELINE_DIR` | `../mysekai-re-pipeline` | Compose 构建解析服务的仓库路径 |

冷却按**当日（中国标准时间）累计结果条数**分档：`<100→5s`、`100→10s`、`200→20s`、`300→30s`、
`400→45s`、`500→60s`、`700→120s`、`≥900→300s`。计数存 SQLite，重启容器不会绕过。

## 部署

Docker Compose 直接起，Bot 数据目录以只读方式挂载：

```bash
docker compose -f docker-compose.prod.yml up -d --build
```

完整上线步骤（Nginx、HTTPS、公告迁移、权限）见 [`deploy/ECS_DEPLOYMENT.md`](deploy/ECS_DEPLOYMENT.md)。

上线前仍需搞定：备案、域名与 HTTPS，以及素材使用权确认。

## 数据与素材

内容与 Bot **共用同一份**，网站只读不动：

- 生产真源 = Bot 的 data 目录（`PARO_BOT_DATA_DIR`）；仓库内 `content/` 只是本地副本，改它对线上无效。
- `paro_pools.json`（派生条目）、`paro_config.json`（彩蛋概率）放在 `data/paro/`；头像放在
  `data/images/paro_avatars/{彰人,冬弥,fox&rabbit,dog&fox}/`。
- 改 JSON 或换头像后**无需重启**：网站按文件签名热重载，图片 URL 自带 `?v=<修改时间>`，访客不用清缓存。
- ⚠️ Bot 侧两个 JSON 是内存缓存，改名或加减派生需要超级用户发一次「重载配置 数据」；**只换图不用发**。
- ⚠️ 共用图片一律存 `.png` / `.jpg` / `.jpeg`（Bot 不认 `.webp`）；文件需对 UID 10001 可读（`install -m 644`）。
- 缺图时前端走文字占位，不会开天窗。

### 改名与旧名别名

派生改名只改 `paro_pools.json` 和图片文件名，**历史记录不会追溯**：`draw_results` 存的是抽卡当时的名字，
所以记录页、趣味数据榜会继续显示旧名。要让全站统一成新名，得迁一次数据库（先备份，按列改）。

如果旧名还要继续能用（群指令、网页指定派生），在同目录放一份 `paro_aliases.json`：

```json
{ "冬7彰": "长青彰", "冬7冬": "长青冬" }
```

- 键是旧名、值是**当前池里的正式名**；别名不会进池子，也不会被抽到。
- 网站与 Bot 都读这份文件：网页「指定派生」输旧名能命中、搜索框能用旧名搜到（提交的仍是正式名），
  群指令 `抽派生 彰人 冬7彰` 也照常生效。
- 支持链式（`A→B→C` 会展平成 `A→C`）；环、指向池外、与池中正式名重名的条目逐条忽略并记 warning。
- 文件缺失 = 没有别名，功能照旧；写坏了只停用别名，不会冻结派生池的热重载。
- 历史记录里旧名找不到图时，也靠这份表兜底（`avatar_for`），所以不迁库也不会出首字方块。
- 改完同样需要 Bot 发一次「重载配置 数据」，别名表也是进程内存缓存。


<details>
<summary>彩蛋配置怎么写（细节）</summary>

`paro_config.json` 的 `egg_categories`：每个大类给 `id` / `rate` / `priority` / `result_type` / `outcomes`。
当前 `foxrabbit` 3%（priority 100）+ `dogfox` 3%（priority 50，狗宾 / 妖狐 / 狗狐 / 狗狐饭）+
`cooking` 3%（priority 0），总彩蛋率 9%。

- 一条抽取**只取一次随机数**，按 `priority` 降序累加 `rate` 划互斥区间 —— 不要拆成两次判定。
- `rate` 是占单次抽取的绝对比例，三个大类相加就是 9%。
- `result_type=special` 在 `outcomes` 内按 `weight` 加权选一个；`cooking` 直接产出普通配对做饭。
- `asset_dir` 指向该大类在 `paro_avatars/` 下的素材目录；`layout` 支持 `single` / `pair` / `wide`。
- `accents` 声明标签使用橙色 `a` 或蓝色 `t`；狗狐沿用狗橙、狐蓝。
- `counts_as_cooking` 只影响统计与展示，不参与概率（狐兔饭、狗狐饭为 `true`）。
- `unique_per_draw: true` 表示同一次抽取内该结果最多出现一次，实现是摇之前先剔除已命中的唯一分支。
- 约束：大类 `id` 唯一、结果 `id` 跨大类全局唯一、`weight` 为正数、`rate` 之和 ≤ 1、`priority` 为整数。
- 配错了不会崩：热重载失败时保留上一份有效快照，日志打 `Content reload failed`。

多图轮换：主图 `狐&兔.png` / `狗&狐.png` + `_2` 变体（下划线后必须是纯数字）。轮换按 `assets` 每个槽位各轮各的，
抽中那张**存进记录**、历史回看永远是当时那张；统计汇总与导出固定用主图。

</details>

<details>
<summary>公告与图片导出（细节）</summary>

**公告**：编辑 `data/announcements.json`（JSON 数组，最新放第一项，新公告使用新的唯一 `id`）。
必填 `published_at` / `title` / `summary` / 至少一条 `details`。已读状态存在浏览器本地，
修改最新公告的日期、标题、摘要、详情或标签，以及更换 `id`，都会重新提示。草稿先另存
`announcements.draft.json`，校验通过再替换正式文件。

**导出**：「个人总览导出」出一张完整统计图（不用勾选条目，列表加载失败也能导）；
「选择导出」最多 12 条具体记录。都在浏览器内生成 PNG，可预览、保存或调用设备分享。

</details>

## 后续规划

- 新增特殊彩蛋：派生随机变成狐 / 兔形态

## 说明

粉丝向非盈利娱乐功能，与官方无关。公开仓库不含头像素材，部署自有素材前请确认使用权。

## PJSK 更新雷达的区服配置

国服和日服 Worker 共用接收接口与机器人目标群。Compose 中 `pjsk-intel-worker` 保持国服，`pjsk-intel-worker-jp` 使用独立的 `/data/pjsk-intel/jp/`，默认自动推送。日服首次启动只建立基线。临时演练可设置 `PJSK_INTEL_JP_SHADOW=1`，演练期间推进的版本不会自动补发。MySekai 解析服务固定为 `sc`。

查询接口的 `region` 可传 `sc`、`jp`，省略时使用国服。最新报告、历史、总览、分类、图片和运行状态都按区服过滤。日服不使用国服商城价格、资源预告或配图。容器内的日服缩略图目录由 `PARO_PJSK_INTEL_JP_ART_DIR` 指定，默认 `/intel-art-jp`。历史重建使用 `python -m app.reindex_pjsk_intel --region jp ...`，先试运行再按需加 `--apply`。

先升级 AkitoBot，再更新管线、ParoWEB 与共享镜像。日服和国服均使用原有鉴权口令，Bot 根据报告区服和本群订阅决定是否发送。取消订阅的报告保留查询，跳过推送且不生成消息回执。
