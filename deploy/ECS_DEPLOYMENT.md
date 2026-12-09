# ECS 部署顺序

当前项目应部署到 ECS 的 `/opt/paro-web`，网站容器只绑定 `127.0.0.1:8000`，公网只由 Nginx 提供 `80/443`。

## 已有网站迁移公告

旧版使用仓库内的 `content/announcements.json`，新版使用不进入 Git 的 `data/announcements.json`。在 `git pull` 或上传新版代码之前，先在服务器执行一次，保留原有公告：

```bash
cd /opt/paro-web
sudo mkdir -p data
sudo cp -n content/announcements.json data/announcements.json
sudo chmod 644 data/announcements.json
```

然后更新代码，并执行 `sudo docker compose -f docker-compose.prod.yml up -d --build`。Compose 会从已有的 `/data` 挂载读取公告。之后直接通过 FinalShell 编辑 `/opt/paro-web/data/announcements.json`，保存后即可热更新，不需要再提交公告、拉取代码或重启容器。

新安装没有公告文件时会显示空公告列表；可参考 `content/announcements.example.json` 创建自己的公告文件。将最新公告放在数组第一项，每条新公告使用新的唯一 `id`。完整发布和校验方法见 [README](../README.md#公告发布与已读提醒)。

如果已经更新网站，却仍把新公告编辑在旧的 `content/announcements.json`，先校验旧文件内容：

```bash
cd /opt/paro-web
sudo docker compose -f docker-compose.prod.yml exec -T paro-web python -c "from pathlib import Path; from app.services.announcements import AnnouncementService; items = AnnouncementService(Path('/app/content/announcements.json')).load(); print('OK:', len(items)); print('Latest:', items[0].id if items else 'empty')"
```

只有输出 `OK` 且最新 ID 正确时，备份当前公告并将新内容复制到实际读取的位置：

```bash
sudo cp -a data/announcements.json "data/announcements.backup-$(date +%Y%m%d-%H%M%S).json"
sudo cp content/announcements.json data/announcements.json
sudo chmod 644 data/announcements.json
curl -fsS https://akitoya.top/api/v1/announcements
```

之后只编辑 `/opt/paro-web/data/announcements.json`。复制公告不需要重启容器。备份文件也由 Git 忽略。

页面的 CSS 和 JavaScript 链接会根据文件内容自动携带版本号；更新并重建容器后，刷新页面即可取得对应版本。首页和前端资源要求浏览器重新校验缓存，避免新 HTML 混用旧脚本或旧配色。若浏览器仍打开升级前的旧页面，首次可用 `Ctrl+F5` 强制刷新，无需清除 Cookie 或浏览器数据。

## 日常编辑公告与数据权限

容器以 UID/GID `10001:10001` 运行。不要为了编辑公告把数据库也改为登录用户所有，否则会出现 `attempt to write a readonly database`，导致页面初始化、抽取和导出失败。

如果使用 `akitoya` 账号通过 FinalShell 编辑公告，可按下面的权限分工：目录由 `akitoya` 拥有并允许容器组写入，数据库归容器，公告归 `akitoya`。目录的 setgid 位让新建文件继承容器组。

```bash
cd /opt/paro-web
sudo chown akitoya:10001 data
sudo chmod 2770 data
sudo chown 10001:10001 data/paro_web.sqlite3*
sudo chmod 660 data/paro_web.sqlite3*
sudo chown akitoya:10001 data/announcements.json
sudo chmod 640 data/announcements.json
```

这些命令也可用于修复误执行 `chown -R akitoya /opt/paro-web` 后的数据库权限，不修改记录内容。之后直接编辑 `data/announcements.json`；用临时文件替换公告时，保留组 `10001` 的读取权限。

## 派生素材的权限（FinalShell 用 akitoya 上传）

`/akito_bot/data` 归 `akitoya`，容器跑在 `10001:10001`，读文件**只能走 other 位**。SFTP 默认落 644 没问题，
但 umask 一变就会静默坏掉——而且坏得很难看：JSON 不可读时热重载失败会**保留旧快照**，
连 `/healthz` 都还是绿的，页面只是数据冻住。

上传完跑一次（`X` 只给目录补执行位，不会把目录变成 644）：

```bash
sudo chmod -R a+rX /akito_bot/data/paro /akito_bot/data/images/paro_avatars
```

想让以后上传的文件自动带 other 读权，再给目录加默认 ACL：

```bash
sudo find /akito_bot/data/paro /akito_bot/data/images/paro_avatars -type d -exec setfacl -d -m o::rx {} +
```

⚠️ `setfacl` 是冒号语法，写成 chmod 的 `o+rX` 会报「Option -m: 无效的参数」。
⚠️ 默认 ACL **挡不住 umask**（内核先 `mode & ~umask` 再与默认 ACL 求交），所以上面那条 `chmod` 还是要跑。

以容器身份确认真能读（这是 ground truth，别只看 `ls`）：

```bash
sudo docker exec --user 10001 paro-web sh -c 'cat /bot-data/paro/paro_pools.json >/dev/null && echo JSON-OK'
sudo docker exec --user 10001 paro-web sh -c 'find /bot-data/images/paro_avatars -type f ! -readable | wc -l'
```

## 派生改名（含旧名别名）

改名要动四处，顺序无所谓，但**都做完再验收**：

1. `paro_pools.json` 里把旧名换成新名（原位替换，别动格式）；
2. 头像按新名重命名（扩展名保持 `.png` / `.jpg` / `.jpeg`）；
3. 旧名写进 `paro_aliases.json`（可选，但只要你希望旧写法继续能用就必须有）；
4. 历史记录要不要追溯 —— 不迁就让旧名留在记录页（图由别名兜底），要迁就备份后 `UPDATE`。

```bash
cp -a /akito_bot/data/paro/paro_pools.json /akito_bot/data/paro/paro_pools.json.bak-$(date +%Y%m%d-%H%M%S)
sed -i 's/"旧名"/"新名"/' /akito_bot/data/paro/paro_pools.json
chmod 644 /akito_bot/data/paro/paro_pools.json
cd /akito_bot/data/images/paro_avatars && mv 彰人/旧名.png 彰人/新名.png
```

⚠️ `sed -i` 是「写临时文件再改名」，权限可能被 umask 改掉，所以后面那条 `chmod 644` 不能省。

别名文件（键是旧名，值是**池里的正式名**）：

```bash
printf '{"冬7彰": "长青彰", "冬7冬": "长青冬"}\n' > /akito_bot/data/paro/paro_aliases.json && chmod 644 /akito_bot/data/paro/paro_aliases.json
```

验收：

```bash
sudo docker exec paro-web python -c 'import json;d=json.load(open("/bot-data/paro/paro_aliases.json"));print(d)'
curl -fsS -H 'Host: akitoya.top' http://127.0.0.1:8000/api/v1/catalog | grep -c '新名'
```

最后别忘 Bot 侧发一次「重载配置 数据」——`paro_pools.json` / `paro_aliases.json` 在 Bot 里都是进程内存缓存，
不发就在群里还是旧名、旧名也不认。

⚠️ 改名**不会追溯** `draw_results`：那张表存的是抽卡当时的名字。要让记录页、趣味数据榜统一成新名，
得先 `sqlite3.backup` 备份，再按列 `UPDATE`（`akito_name` / `toya_name` 分开改）；改完趣味数据有 60 秒缓存。


## 上线初期异常记录清理

维护命令默认只读，口径为：`2026-09-24T00:00:00Z` 至 `2026-09-27T00:00:00Z` 内，同一匿名访客固定同一方、同一名称，同时满足任一 UTC 整点小时达到 300 条结果、总量达到 800 条、首条到末条跨度达到 60 分钟。它只处理固定模式，不会处理双方随机记录。

先拉取代码并构建新镜像，但暂时不要替换运行中的网站容器。然后用新镜像启动一次性容器预览；预览只读，不会修改数据库，网站可以继续运行：

```bash
cd /opt/paro-web
sudo git pull --ff-only origin master
sudo docker compose -f docker-compose.prod.yml build paro-web
sudo docker compose -f docker-compose.prod.yml run --rm --no-deps paro-web \
  python -m app.maintenance.cleanup_launch_abuse
```

预览会按组合展示完整匿名访客 ID、固定方、固定派生名称、北京时间范围、抽取批次数、结果条数和单小时峰值，并按北京时间日期汇总。确认明细无误后，停止网站写入，再用一次性容器执行。命令会先创建完整 SQLite 备份和 JSON 审计清单，之后才在单个事务中删除命中的 `draw_batches`；`draw_results` 由外键级联删除，`visitors` 和 Cookie 映射会保留。

```bash
sudo docker compose -f docker-compose.prod.yml stop paro-web
sudo docker compose -f docker-compose.prod.yml run --rm --no-deps paro-web \
  python -m app.maintenance.cleanup_launch_abuse \
  --apply --confirm DELETE_FLAGGED_BATCHES
sudo docker compose -f docker-compose.prod.yml up -d paro-web
```

备份和清单默认写在数据库旁，文件名带 UTC 时间戳。应用重启后全站统计缓存已清空；用户刷新个人记录页时会按原 Cookie 从服务器读取清理后的记录。若预览口径需要调整，可显式传入 `--start`、`--end`、`--peak-results-per-hour`、`--min-total-results` 或 `--min-span-minutes`，调整后必须重新预览再执行。

## 1. 上传项目

使用 FinalShell 文件管理器将整个项目目录上传到服务器临时目录，例如 `/home/akitoya/paro-web-upload`。不要上传 `.env`、`data/`、`.pytest_cache` 或任何密钥文件，以免覆盖服务器的数据库和公告。

## 2. 放置项目

```bash
sudo mkdir -p /opt/paro-web
sudo cp -a /home/akitoya/paro-web-upload/. /opt/paro-web/
sudo mkdir -p /opt/paro-web/data
sudo chown -R root:root /opt/paro-web
sudo chown 10001:10001 /opt/paro-web/data
```

## 3. 创建生产环境文件

```bash
cd /opt/paro-web
sudo cp deploy/.env.production.example .env
sudo chmod 600 .env
```

确认 `.env` 中的域名是 `akitoya.top,www.akitoya.top`，不要把令牌、密码或 AccessKey 写入文件。

### MySekai 三服务联动

解析仓库保持私有即可，不需要为了部署改成公开。用有权限的部署密钥或 GitHub 凭据把
`mysekai-re-pipeline` 放在 `/opt/mysekai-re-pipeline`，并固定到已确认的功能分支：

```bash
cd /opt
sudo git clone --branch feat/submit-json-profile \
  https://github.com/spade703-boop/mysekai-re-pipeline.git
cd /opt/mysekai-re-pipeline
sudo git rev-parse HEAD
```

预期版本包含提交 `90eb6f0`，并提供接收原始响应体的 `POST /submit`。默认目录正好对应
Compose 的 `../mysekai-re-pipeline`；若放在其他位置，在 ParoWEB `.env` 设置
`PARO_MYSEKAI_PIPELINE_DIR`。

生成两个不同的随机密钥：一个用于 Bot → ParoWEB，另一个用于 ParoWEB → Bot。不要复用：

```bash
openssl rand -hex 32
openssl rand -hex 32
```

ParoWEB 的 `/opt/paro-web/.env`：

```dotenv
PARO_MYSEKAI_PASSWORD=<群公告共享密码>
PARO_MYSEKAI_SESSION_SECRET=<独立随机密钥>
PARO_MYSEKAI_INTERNAL_TOKEN=<Bot到ParoWEB密钥>
PARO_MYSEKAI_PUSH_URL=http://host.docker.internal:8080/internal/v1/mysekai/push
PARO_MYSEKAI_PUSH_TOKEN=<ParoWEB到Bot密钥>
```

AkitoBot 的 `.env`：

```dotenv
MYSEKAI_GROUP_ID=637651773
MYSEKAI_PARO_BASE_URL=http://127.0.0.1:8000
MYSEKAI_PARO_TOKEN=<Bot到ParoWEB密钥>
MYSEKAI_PUSH_TOKEN=<ParoWEB到Bot密钥>
```

若 AkitoBot 直接运行在宿主机，NoneBot 的 `8080` 需要能从 Docker bridge 到达；将 `HOST`
设为 `0.0.0.0`，同时在云安全组和主机防火墙中拒绝公网访问 `8080`。ParoWEB 通过
`host.docker.internal:8080` 访问，Bot 则通过宿主机回环地址访问 ParoWEB。若 Bot 也在容器中，
把两个 URL 换成相应的内部服务名即可，仍不要暴露 `/internal/` 到公网。

## 4. 构建并启动应用

```bash
cd /opt/paro-web
sudo docker compose -f docker-compose.prod.yml config --quiet
sudo docker compose -f docker-compose.prod.yml build
sudo docker compose -f docker-compose.prod.yml up -d
```

验证：

```bash
sudo docker compose -f docker-compose.prod.yml ps
curl -fsS http://127.0.0.1:8000/healthz
sudo ss -lntp | grep ':8000'
```

预期 `8000` 只显示 `127.0.0.1`，不能显示 `0.0.0.0` 或 `[::]`。
同时确认 `mysekai-parser` 状态为 Up；它只通过 Compose 内网的 `8765` 暴露，不映射宿主机端口。

## 5. 安装 Nginx

```bash
sudo dnf install -y nginx
sudo mkdir -p /var/www/certbot
sudo cp deploy/nginx/akitoya.top.http.conf /etc/nginx/conf.d/akitoya.top.conf
sudo nginx -t
sudo systemctl enable --now nginx
```

备案完成、DNS 已指向 ECS 后，先访问 `http://akitoya.top` 验证反向代理，再申请证书。证书申请前不要启用 HTTPS 模板。

## 6. HTTPS

优先使用阿里云免费 DV 证书或 Let’s Encrypt。证书签发成功后，将 `akitoya.top.https.conf` 放入 `/etc/nginx/conf.d/akitoya.top.conf`，执行：

```bash
sudo nginx -t
sudo systemctl reload nginx
```

确认 `https://akitoya.top` 正常后，再验证 HTTP 是否 301 到 HTTPS。

MySekai 上线后额外验证：公网 `/internal/` 返回 404，上传入口的请求体限制为 8 MiB、
读写超时为 300 秒；Bot 内部绑定调用应直连 `127.0.0.1:8000`，不要经过公网域名。

## 7. 不应执行

- 不要将 Compose 的 `8000` 改为公网绑定。
- 不要把网站加入 `mybot`、NapCat 或 Hermes 的容器网络和挂载目录。
- 不要执行 `docker system prune -a` 或 `docker volume prune`。
- 不要在项目目录保存 `.env` 到 Git 或上传聊天窗口。
