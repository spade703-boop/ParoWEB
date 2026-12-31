"""pjsk-intel 持久化与发布队列（工作计划 §12）。

五张表（sources / runs / reports / entities / deliveries）建在 ParoWEB 现有
SQLite 里。投递用租约机制：进程在发送中崩溃后，过期租约可被新进程接管
（§12.5）。图片只落盘，数据库存路径、哈希、大小和过期时间（§11.3），不
保存 Base64。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

import aiosqlite
import httpx

from app.config import Settings
from .pjsk_intel_render import OTHER_TOPICS, other_sections, render_sheets

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS pjsk_intel_sources (
    source TEXT PRIMARY KEY,
    published_sha TEXT,
    last_detected_sha TEXT,
    last_success_at INTEGER,
    last_error TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pjsk_intel_runs (
    run_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    from_sha TEXT,
    to_sha TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS pjsk_intel_reports (
    report_id TEXT PRIMARY KEY,
    run_id TEXT,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    counts TEXT NOT NULL DEFAULT '{}',
    public_json TEXT NOT NULL,
    image_path TEXT,
    image_sha256 TEXT,
    image_bytes INTEGER NOT NULL DEFAULT 0,
    image_expires_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS pjsk_intel_reports_created
    ON pjsk_intel_reports(created_at DESC);
CREATE TABLE IF NOT EXISTS pjsk_intel_entities (
    report_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    change_type TEXT NOT NULL,
    title TEXT NOT NULL,
    starts_at INTEGER NOT NULL DEFAULT 0,
    ends_at INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL,
    PRIMARY KEY (report_id, entity_type, entity_id)
);
CREATE TABLE IF NOT EXISTS pjsk_intel_query_revisions (
    report_id TEXT PRIMARY KEY REFERENCES pjsk_intel_reports(report_id),
    revision_id TEXT NOT NULL,
    data_version TEXT NOT NULL,
    summary TEXT NOT NULL,
    counts TEXT NOT NULL
);
CREATE VIEW IF NOT EXISTS pjsk_intel_query_reports AS
    SELECT COALESCE(h.revision_id, r.report_id) AS report_id,
           COALESCE(h.data_version, json_extract(r.public_json, '$.data_version')) AS data_version,
           r.source, r.created_at, r.rowid AS seq
    FROM pjsk_intel_reports r LEFT JOIN pjsk_intel_query_revisions h ON h.report_id=r.report_id;
CREATE TABLE IF NOT EXISTS pjsk_intel_art_receipts (
    batch_id TEXT PRIMARY KEY,
    report_id TEXT NOT NULL REFERENCES pjsk_intel_reports(report_id)
);
CREATE TABLE IF NOT EXISTS pjsk_intel_deliveries (
    report_id TEXT NOT NULL,
    target TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending', 'sending', 'delivered', 'retry', 'permanent_failed')),
    lease_until INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at INTEGER NOT NULL DEFAULT 0,
    message_id TEXT,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (report_id, target)
);
"""

#: 投递重试退避（分钟）：1、5、15、60，之后每 60 分钟一次。
RETRY_BACKOFF_SECONDS = (60, 300, 900, 3600)
RETRY_CEILING_SECONDS = 3600
MAX_ATTEMPTS = 12
TOPICS = {
    "card": ("card",),
    "new_card": ("card",),
    "gacha": ("gacha",),
    "music": ("music",),
    "pack": ("billing_pack",),
    "event": ("event", "campaign", "login_bonus", "mission", "virtual_live"),
    "other": tuple(kind for kinds in OTHER_TOPICS.values() for kind in kinds),
    **OTHER_TOPICS,
    "furniture": ("mysekai",),
    "correction": ("correction",),
}
PAGE_SIZE = {"card": 1, "new_card": 1, "pack": 2, "event": 2, "gacha": 3, "music": 4, "other": 6, "correction": 12,
             **dict.fromkeys(OTHER_TOPICS, 6), "profile": 1, "furniture": 6}
#: ``sending`` 租约超过该秒数视为进程崩溃残留，可被接管（§17.2）。
LEASE_SECONDS = 300


INDEX_INSERT = (
    "INSERT OR IGNORE INTO pjsk_intel_entities"
    "(report_id, entity_type, entity_id, change_type, title, starts_at, ends_at, payload)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)


def _price_only(line: str) -> str:
    """把旧版费用行转成带水晶用途的简版。只处理抽取价格，不修改原报告。"""
    if not re.match(r"^(单抽|十连|\d+ 连)：", line):
        return line
    label, prices = line.split("：", 1)
    options = []
    for price in prices.split(" / "):
        condition = re.search(r"（(?:Colorful Pass|每天 1 次|限 \d+ 次|含 4 星保底)(?:，[^（）]*)?）$", price)
        prefix = ""
        if condition:
            prefix = "通行证专享 " if "Colorful Pass" in condition[0] else ""
            price = price[:condition.start()]
        if old := re.fullmatch(r"(\d+)\s*(有偿|无偿|免费)?水晶", price):
            usage = {None: "免费、付费均可", "有偿": "仅限付费"}.get(old[2], "仅限免费")
            price = f"{old[1]} 水晶（{usage}）"
        options.append(prefix + price)
    return label + "：" + " / ".join(dict.fromkeys(options))


def _pack_prices(items: list[dict], art_dir: Path) -> None:
    """只改查询副本，同时处理旧报告和文字回退。仅采用同一期、仍有效的商城标价。"""
    try:
        prices = json.loads((art_dir / "shop-prices.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prices = {}
    now = time.time()
    for item in items:
        icons = item.get("detail_icons") or []
        lines = []
        for i, line in enumerate(item.get("details") or []):
            if line.startswith(("配置价：", "商城价", "¥", "￥", "价格：", "售价：¥", "售价：￥")):
                continue
            lines.append((line, icons[i] if i < len(icons) else None))
        offer = prices.get(item["entity_id"]) if isinstance(prices, dict) else None
        if (
            isinstance(offer, dict)
            and offer.get("product_id")
            and offer.get("starts_at") == (item.get("starts_at") or 0)
            and offer.get("ends_at") == (item.get("ends_at") or 0)
            and isinstance(offer.get("expires_at"), (float, int))
            and offer["expires_at"] > now
            and re.fullmatch(r"商城价 ¥\d+(?:\.\d{2})?", str(offer.get("price")))
        ):
            lines.insert(0, (offer["price"], None))
        item["details"] = [text for text, _ in lines]
        item["detail_icons"] = [icon for _, icon in lines]


def index_rows(report_id: str, report: dict):
    for obj in list(report.get("objects") or []) + list(report.get("corrections") or []):
        yield (
            report_id, str(obj.get("entity_type") or ""), str(obj.get("entity_id") or ""),
            str(obj.get("change_type") or ""), str(obj.get("title") or ""),
            int(obj.get("starts_at") or 0), int(obj.get("ends_at") or 0),
            json.dumps(obj, ensure_ascii=False, sort_keys=True),
        )


REGIONS = {"sc": "国服", "jp": "日服"}


def report_region(source: str) -> str:
    if source == "preview:sc":
        return "sc"
    match = re.fullmatch(r"(?:master:(sc|jp)(?:-selftest|-replay)?|supplement:(sc|jp))", source or "")
    if not match:
        raise ValueError("不支持的更新来源")
    return match[1] or match[2]


class PjskIntelStore:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.database_path = settings.database_path
        self.image_dir = settings.pjsk_intel_image_dir
        self.art_dir = Path(os.environ.get("PARO_PJSK_INTEL_ART_DIR", "/intel-art"))
        self.jp_art_dir = Path(os.environ.get("PARO_PJSK_INTEL_JP_ART_DIR", "/intel-art-jp"))
        self.font_dir = Path(os.environ.get("PARO_PJSK_INTEL_FONT_DIR", "/intel-fonts"))
        # 生产容器内存 512 MB。图鉴全部特训图和排版缓冲区只保留一组。
        self._render_slots = asyncio.Semaphore(1)

    def _art_dir(self, region):
        return self.jp_art_dir if region == "jp" else self.art_dir

    async def initialize(self) -> None:
        Path(self.image_dir).mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.database_path) as connection:
            await connection.executescript(SCHEMA)
            await connection.commit()

    def _connect(self) -> aiosqlite.Connection:
        return aiosqlite.connect(self.database_path)

    # -- 入库（§13.1）----------------------------------------------------------
    async def _append_art(self, connection, batch_id, report):
        """增量只写最新有效查询索引。历史原文、投递状态和 Master 游标不动。"""
        region = report["region"]
        seen = await (await connection.execute(
            "SELECT 1 FROM pjsk_intel_art_receipts WHERE batch_id=?", (batch_id,)
        )).fetchone()
        if seen:
            return {"ok": True, "duplicate": True, "report_id": batch_id}
        target = await (await connection.execute(
            "SELECT r.report_id,COALESCE(h.revision_id,r.report_id),"
            "COALESCE(h.data_version,json_extract(r.public_json,'$.data_version'),''),"
            "COALESCE(h.summary,r.summary) FROM pjsk_intel_reports r "
            "LEFT JOIN pjsk_intel_query_revisions h ON h.report_id=r.report_id "
            "WHERE r.source=? ORDER BY r.created_at DESC,r.rowid DESC LIMIT 1", (f"master:{region}",)
        )).fetchone()
        if not target:
            raise ValueError("尚无可补图的正式报告")
        parent, revision, version, summary = target
        if report.get("corrections") or not report.get("objects") or any(
            obj.get("change_type") != "updated" or not obj.get("assets") for obj in report["objects"]
        ):
            raise ValueError("无效的补图批次")
        # 相同实体已随本期发出时保留原 added/featured 状态，缩略图通过共享缓存实时读取。
        before = connection.total_changes
        await connection.executemany(INDEX_INSERT, index_rows(revision, report))
        if connection.total_changes > before:
            rows = await (await connection.execute(
                "SELECT payload FROM pjsk_intel_entities WHERE report_id=? ORDER BY rowid", (revision,)
            )).fetchall()
            items = [json.loads(row[0]) for row in rows]
            counts = {}
            for item in items:
                kind = item["entity_type"]
                counts[kind] = counts.get(kind, 0) + 1
            try:
                from intel.render.overview import indexed_report
            except ImportError:
                # 独立启动 Web 未挂载管线时，仍允许静默补图，保留可用的查询入口。
                logger.warning("未挂载 intel，补图摘要降级为分类快捷指令")
                prefix = "日服" if region == "jp" else ""
                commands = "　".join(prefix + cmd for cmd in "看卡池 看卡 看歌 看礼包 看活动 看其他 看修正".split())
                summary = f"{REGIONS[region]}更新 {version}\n{commands}"
            else:
                summary = indexed_report(version, 0, items, region=region).summary
            await connection.execute(
                "INSERT INTO pjsk_intel_query_revisions(report_id,revision_id,data_version,summary,counts) "
                "VALUES (?,?,?,?,?) ON CONFLICT(report_id) DO UPDATE SET summary=excluded.summary,counts=excluded.counts",
                (parent, revision, version, summary, json.dumps(counts, ensure_ascii=False)))
        await connection.execute("INSERT INTO pjsk_intel_art_receipts VALUES (?,?)", (batch_id, parent))
        await connection.commit()
        return {"ok": True, "duplicate": False, "report_id": batch_id}

    async def ingest(self, payload: dict) -> dict:
        """幂等入库；已存在的 report_id 直接返回 duplicate。"""
        report = payload["report"]
        source = report.get("source")
        if not isinstance(source, str) or report_region(source) != report.get("region"):
            raise ValueError("报告来源与区服不匹配")
        region = report["region"]
        report_id = payload["report_id"]
        async with self._connect() as connection:
            # worker 可能在入库后丢失 HTTP 回包。重试时生成时间变化，不应再排一条推送。
            await connection.execute("BEGIN IMMEDIATE")
            if source.startswith("supplement:"):
                return await self._append_art(connection, report_id, report)
            cursor = await connection.execute(
                "SELECT report_id FROM pjsk_intel_reports WHERE report_id = ? OR "
                "(source = ? AND source IN ('master:sc','master:jp') AND json_extract(public_json, '$.from_sha') IS ? "
                "AND json_extract(public_json, '$.to_sha') = ?)",
                (report_id, report.get("source"), report.get("from_sha"), report.get("to_sha")),
            )
            existing = await cursor.fetchone()
            if existing:
                return {"ok": True, "duplicate": True, "report_id": existing[0]}
            image_path = None
            image_sha256 = None
            image_bytes = 0
            image_expires_at = 0
            image = base64.b64decode(payload.get("image_png_base64") or "", validate=True)
            if image and not image.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("image is not a png")
            if len(image) > 9 * 1024 * 1024:
                raise ValueError("image too large")
            if image:
                image_sha256 = hashlib.sha256(image).hexdigest()
                image_bytes = len(image)
                image_path = str(Path(self.image_dir) / ("%s.png" % report_id))
                Path(image_path).write_bytes(image)
                image_expires_at = int(
                    time.time() + self.settings.pjsk_intel_image_ttl_days * 86400
                )
            now = int(time.time())
            await connection.execute(
                "INSERT INTO pjsk_intel_reports"
                "(report_id, run_id, source, title, summary, counts, public_json,"
                " image_path, image_sha256, image_bytes, image_expires_at, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    report_id,
                    payload.get("run_id"),
                    str(report.get("source") or ""),
                    str(report.get("title") or REGIONS[region] + "更新"),
                    str(report.get("summary") or ""),
                    json.dumps(
                        _counts(report), ensure_ascii=False, separators=(",", ":")
                    ),
                    json.dumps(report, ensure_ascii=False, sort_keys=True),
                    image_path,
                    image_sha256,
                    image_bytes,
                    image_expires_at,
                    now,
                ),
            )
            await connection.executemany(INDEX_INSERT, index_rows(report_id, report))
            # 资源更新与正式配置经常相隔几分钟。自动预告可查，但不再单独打扰群。
            if report.get("source") != "preview:sc" or payload.get("run_id") == "manual-preview":
                await connection.execute(
                    "INSERT INTO pjsk_intel_deliveries"
                    "(report_id, target, status, updated_at) VALUES (?, ?, 'pending', ?)",
                    (report_id, self.settings.pjsk_intel_target_group, now),
                )
            await connection.execute(
                "INSERT INTO pjsk_intel_sources(source, published_sha, last_success_at)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(source) DO UPDATE SET"
                " published_sha = excluded.published_sha,"
                " last_success_at = excluded.last_success_at,"
                " last_error = NULL, consecutive_failures = 0",
                (
                    str(report.get("source") or ""),
                    str(report.get("to_sha") or ""),
                    now,
                ),
            )
            await connection.commit()
        return {"ok": True, "duplicate": False, "report_id": report_id}

    # -- 运行状态（§13.1 run-status）--------------------------------------------
    async def record_run(
        self, source: str, run_id: str, from_sha: str | None, to_sha: str, status: str, error: str | None
    ) -> None:
        if source == "master:jp":
            run_id = "jp:" + run_id
        async with self._connect() as connection:
            await connection.execute(
                "INSERT INTO pjsk_intel_runs"
                "(run_id, source, from_sha, to_sha, status, updated_at, error)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(run_id) DO UPDATE SET"
                " status = excluded.status, updated_at = excluded.updated_at,"
                " error = excluded.error",
                (run_id, source, from_sha, to_sha, status, int(time.time()), error),
            )
            if status == "published":
                await connection.execute(
                    "INSERT INTO pjsk_intel_sources"
                    "(source, published_sha, last_success_at)"
                    " VALUES (?, ?, ?)"
                    " ON CONFLICT(source) DO UPDATE SET"
                    " published_sha = excluded.published_sha,"
                    " last_success_at = excluded.last_success_at",
                    (source, to_sha, int(time.time())),
                )
            elif status.endswith("_failed") or status == "publish_retry":
                await connection.execute(
                    "INSERT INTO pjsk_intel_sources(source, last_error,"
                    " consecutive_failures) VALUES (?, ?, 1)"
                    " ON CONFLICT(source) DO UPDATE SET"
                    " last_error = excluded.last_error,"
                    " consecutive_failures = consecutive_failures + 1",
                    (source, error),
                )
            await connection.commit()

    # -- 查询（§13.3）-----------------------------------------------------------
    async def latest_report(self, region="sc") -> dict | None:
        async with self._connect() as connection:
            cursor = await connection.execute(
                "SELECT r.*, d.status AS delivery_status, d.message_id, h.summary, h.counts"
                " FROM pjsk_intel_reports r"
                " LEFT JOIN pjsk_intel_query_revisions h ON h.report_id = r.report_id"
                " LEFT JOIN pjsk_intel_deliveries d ON d.report_id = r.report_id"
                " WHERE r.source = ?"
                " ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1", (f"master:{region}",)
            )
            row = await cursor.fetchone()
            return _report_row(row)

    async def details(self, category: str, version: str, page: int | None = None, *, region="sc") -> dict | None:
        """先固定当期报告，再筛分类。无页码取全部，显式页码取详情。"""
        if category == "furniture":  # legacy clients
            category = "world"
        kinds = TOPICS[category]
        match = "e.entity_type IN (" + ",".join("?" for _ in kinds) + ")"
        if category == "new_card":
            match += " AND e.change_type = 'added' AND e.entity_id NOT LIKE 'preview:%'"
        if version == "预告" and region != "sc":
            return None
        source = "preview:sc" if version == "预告" else f"master:{region}"
        selected = "" if source == "preview:sc" else version
        size = PAGE_SIZE[category]
        async with self._connect() as connection:
            row = await (await connection.execute(
                "SELECT r.report_id,r.created_at,r.data_version "
                "FROM pjsk_intel_query_reports r WHERE r.source=? "
                "AND (?='' OR r.data_version=?) "
                "ORDER BY r.created_at DESC, r.seq DESC LIMIT 1",
                (source, selected, selected),
            )).fetchone()
            if not row:
                return None
            clause = f" FROM pjsk_intel_entities e WHERE e.report_id=? AND {match}"
            params = (row[0], *kinds)
            total = (await (await connection.execute("SELECT COUNT(*)" + clause, params)).fetchone())[0]
            # 精选卡的时间是首次发行时间，按它排序会混池。总览和编号详情使用同一顺序。
            order = "CASE WHEN e.starts_at > 0 THEN e.starts_at END NULLS LAST, e.rowid"
            if category == "card":
                order = (
                    "CASE WHEN e.change_type != 'featured' AND e.starts_at > 0 "
                    "THEN e.starts_at END NULLS LAST, e.rowid"
                )
            query = "SELECT e.payload" + clause + " ORDER BY " + order
            if page is not None:
                query += " LIMIT ? OFFSET ?"
                params = (*params, size, (page - 1) * size)
            rows = await (await connection.execute(query, params)).fetchall()
            pools = {}
            if category == "card" and page is None:
                # Only use the same report. A card's release date is not its pool's opening time.
                records = await (await connection.execute(
                    "SELECT payload FROM pjsk_intel_entities WHERE report_id=? AND entity_type='gacha'",
                    (row[0],),
                )).fetchall()
                for record in records:
                    pool = json.loads(record[0])
                    pools.setdefault(pool["title"], []).append(pool)
            previous = None
            if not total and source == f"master:{region}" and not selected:
                previous = await (await connection.execute(
                    "SELECT r.data_version FROM pjsk_intel_query_reports r "
                    "WHERE r.source=? AND r.data_version IS NOT NULL "
                    f"AND EXISTS (SELECT 1 FROM pjsk_intel_entities e WHERE e.report_id=r.report_id AND {match}) "
                    "ORDER BY r.created_at DESC,r.seq DESC LIMIT 1", (source, *kinds),
                )).fetchone()
        items = [json.loads(entry[0]) for entry in rows]
        for item in items:
            if item["entity_type"] == "costume":
                item["details"] = [s for s in item.get("details") or [] if not s.startswith(("部位：", "稀有度："))]
        if category == "gacha":
            for item in items:
                lines = [_price_only(s) for s in item.get("details") or []]
                # Old reports contain display picks only, not the full lineup.
                item["details"] = [s for s in lines if not (s.startswith("精选：") and
                    len(re.split(r"、(?=(?:\d星|生日限定)\s)", s[3:])) >= (5 if s.startswith("精选：生日限定") else 6))]
        if category == "pack" and items and region == "sc":
            await asyncio.to_thread(_pack_prices, items, self.art_dir)
        payload = {
            "version": row[2] or "", "created_at": row[1], "source": source, "region": region,
            "query_version": version, "page": page, "page_size": size, "pages": (total + size - 1) // size, "total": total,
            "items": items, "previous_version": previous[0] if previous else None,
        }
        if category == "other" and page is None:
            payload["sections"] = other_sections(payload)
        if items:
            async with self._render_slots:
                if pools:
                    payload["card_pools"] = pools
                await asyncio.to_thread(self._render_details, category, payload)
                payload.pop("card_pools", None)
        return payload

    def _render_details(self, category, payload):
        items = payload["items"]
        # 超大批次（如数百条日期修正）用合并转发的文字清单，不截断数据。
        if len(items) > 150 and not payload.get("sections"):
            return
        try:
            if not payload.get("sections"):
                pools = [pool for group in payload.get("card_pools", {}).values() for pool in group
                         if pool.get("scope")]
                self._attach_art(items, payload.get("region", "sc"), pools=pools)
            sheets = render_sheets(category, payload, self.font_dir)
            if sheets and sum(map(len, sheets)) <= 10 * 1024 * 1024:
                encoded = [base64.b64encode(sheet).decode("ascii") for sheet in sheets]
                if payload["page"] and len(encoded) == 1:
                    payload["page_image"] = encoded[0]
                else:
                    payload["sheets"] = encoded
        except Exception:
            logger.exception("更新排版失败，改用文字")
        finally:
            # 不把原始配图和渲染结果一起发给 Bot，也不在失败时塞进几十张散图。
            for item in items:
                if payload["page"] is None or payload.get("sheets") or payload.get("page_image"):
                    item.pop("images", None)
                item.pop("art_kinds", None)
                item.pop("pick_images", None)
                item.pop("scope_images", None)
                item.pop("decorations", None)

    def _attach_art(self, items: list[dict], region="sc", *, pools=()) -> None:
        cache = {}
        def read(kind, name):
            key = hashlib.sha256(f"{kind}:{name}".encode()).hexdigest()
            if key not in cache:
                path = self._art_dir(region) / f"{key}.jpg"
                cache[key] = None
                try:
                    if 0 < path.stat().st_size <= 1024 * 1024:
                        cache[key] = base64.b64encode(path.read_bytes()).decode("ascii")
                except OSError:
                    pass
            return cache[key]

        for obj in (*pools, *items):
            markers = (obj.get("scope") or {}).get("cards") or []
            if markers:
                images = [read("card", c["name"]) for c in markers]
                if all(images):
                    obj["scope_images"] = images
        for obj in items:
            art, kinds = [], []
            for asset in obj.get("assets") or []:
                kind, name = asset.get("kind"), asset.get("name")
                if kind == "profile_collection" and name:
                    picture = read(kind, name)
                    if picture:
                        if obj["entity_type"] == "profile":
                            art.append(picture)
                            kinds.append(kind)
                        else:
                            obj.setdefault("decorations", []).append(picture)
                    continue
                if kind == "card" and obj["entity_type"] == "gacha":
                    obj.setdefault("pick_images", []).append(read(kind, name) if name else None)
                    continue
                if not name or kind not in ("card", "card_trained", "music_jacket", "gacha_banner",
                                             "billing_product", "event_banner", "login_bonus_banner",
                                             "icon_stamp", "avatar_costume", "avatar_coordinate",
                                             "avatar_accessory", "avatar_motion", "player_frame", "penlight"):
                    continue
                if kind.startswith("card") and obj["entity_type"] != "card":
                    continue
                data = read(kind, name)
                if data:
                    art.append(data)
                    kinds.append(kind)
                if len(art) == 2:
                    break
            obj["images"] = art
            obj["art_kinds"] = kinds

    async def history(self, limit: int = 10, *, region="sc") -> list[dict]:
        async with self._connect() as connection:
            cursor = await connection.execute(
                "SELECT r.report_id, r.title, COALESCE(h.summary,r.summary), COALESCE(h.counts,r.counts), r.created_at,"
                " d.status AS delivery_status, d.message_id"
                " FROM pjsk_intel_reports r"
                " LEFT JOIN pjsk_intel_query_revisions h ON h.report_id = r.report_id"
                " LEFT JOIN pjsk_intel_deliveries d ON d.report_id = r.report_id"
                " WHERE r.source IN (?,?)"
                " ORDER BY r.created_at DESC, r.rowid DESC LIMIT ?",
                (f"master:{region}", f"preview:{region}", max(1, min(50, limit))),
            )
            rows = await cursor.fetchall()
            return [dict(_history_row(row), region=region) for row in rows]

    async def source_state(self, source: str | None = None) -> dict:
        async with self._connect() as connection:
            connection.row_factory = aiosqlite.Row
            if source:
                cursor = await connection.execute(
                    "SELECT * FROM pjsk_intel_sources WHERE source = ?", (source,)
                )
            else:
                cursor = await connection.execute(
                    "SELECT * FROM pjsk_intel_sources ORDER BY source"
                )
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]
            row = await cursor.fetchone()
            return dict(row) if row else {}

    async def health(self, region="sc") -> dict:
        async with self._connect() as connection:
            cursor = await connection.execute(
                "SELECT d.status, COUNT(*) FROM pjsk_intel_deliveries d JOIN pjsk_intel_reports r "
                "ON r.report_id=d.report_id WHERE r.source LIKE ? GROUP BY d.status", (f"%:{region}%",)
            )
            queue = {row[0]: row[1] for row in await cursor.fetchall()}
            cursor = await connection.execute(
                "SELECT COUNT(*) FROM pjsk_intel_reports WHERE source LIKE ?", (f"%:{region}%",)
            )
            (reports,) = await cursor.fetchone()
        return {"ok": True, "queue": queue, "reports": reports}

    async def overview(self, version: str = "", *, original_id: str = "", region="sc") -> dict | None:
        """查询按版本选择，投递绑定原报告 ID。始终读取同一份有效索引中的摘要和条目。"""
        async with self._connect() as db:
            await db.execute("BEGIN")
            row = await (await db.execute(
                "SELECT q.report_id, q.data_version, json_extract(r.public_json, '$.detected_at'), "
                "COALESCE(h.summary,r.summary) FROM pjsk_intel_query_reports q "
                "JOIN pjsk_intel_reports r ON r.rowid=q.seq "
                "LEFT JOIN pjsk_intel_query_revisions h ON h.report_id=r.report_id "
                "WHERE q.source=? AND (?='' OR q.data_version=?) "
                "AND (?='' OR r.report_id=?) ORDER BY q.created_at DESC,q.seq DESC LIMIT 1",
                (f"master:{region}", version, version, original_id, original_id),
            )).fetchone()
            if not row:
                return None
            rows = await (await db.execute(
                "SELECT payload FROM pjsk_intel_entities WHERE report_id=? ORDER BY rowid", (row[0],)
            )).fetchall()
        result = {"region": region, "version": row[1] or "", "summary": row[3], "image_png_base64": None}
        if rows:
            try:
                async with self._render_slots:
                    args = (row[1] or "", row[2] or 0, rows)
                    picture = await asyncio.to_thread(self._overview_png, *args, region=region)
                result["image_png_base64"] = base64.b64encode(picture).decode("ascii")
            except Exception:
                logger.exception("总览渲染失败，保留文字通知")
        return result

    def _overview_png(self, version, detected_at, rows, region="sc"):
        from intel.render.overview import indexed_report, overview_png

        items = [json.loads(row[0]) for row in rows]
        if region == "sc":
            _pack_prices([item for item in items if item["entity_type"] == "billing_pack"], self.art_dir)
        for item in items:
            if item["entity_type"] == "gacha":
                item["details"] = [_price_only(s) for s in item.get("details", [])]
        report = indexed_report(version, detected_at, items, region=region)
        return overview_png(report, self._art_dir(region), self.font_dir)

    async def push_payload(self, report_id, summary):
        async with self._connect() as db:
            row = await (await db.execute(
                "SELECT source FROM pjsk_intel_reports WHERE report_id=?", (report_id,)
            )).fetchone()
        if not row:
            raise ValueError("报告不存在")
        region = report_region(row[0])
        payload = {"region": region, "report_id": report_id, "summary": summary, "image_png_base64": None}
        overview = await self.overview(original_id=report_id, region=region)
        if overview is not None:
            payload["summary"] = overview["summary"]
            payload["image_png_base64"] = overview["image_png_base64"]
        else:
            # 仅手动回放、手动预告、自检沿用上传图片，正式图必须和当前索引一致。
            path = await self.report_image(report_id, for_push=True, region=region)
            if path is not None:
                data = await asyncio.to_thread(path.read_bytes)
                if len(data) <= 9_000_000:
                    payload["image_png_base64"] = base64.b64encode(data).decode("ascii")
        return payload

    async def report_image(self, report_id: str, *, for_push: bool = False, region="sc") -> Path | None:
        async with self._connect() as connection:
            cursor = await connection.execute(
                "SELECT image_path, image_expires_at, source FROM pjsk_intel_reports"
                " WHERE report_id = ?",
                (report_id,),
            )
            row = await cursor.fetchone()
        if not row or not row[0] or report_region(row[2]) != region or (for_push and row[2] == f"master:{region}"):
            return None
        path = Path(row[0])
        if row[1] and int(row[1]) < time.time():
            return None
        return path if path.is_file() else None

    # -- 发布队列（§12.5、§14.1）------------------------------------------------
    async def claim_delivery(self) -> tuple[str, str, str] | None:
        """租约领取一条到期待投递报告：(report_id, target, summary)。"""
        now = int(time.time())
        async with self._connect() as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                "SELECT d.report_id, d.target, COALESCE(h.summary,r.summary) AS summary FROM pjsk_intel_deliveries d"
                " JOIN pjsk_intel_reports r ON r.report_id = d.report_id"
                " LEFT JOIN pjsk_intel_query_revisions h ON h.report_id = r.report_id"
                " WHERE (d.status IN ('pending', 'retry') AND d.next_retry_at <= ?)"
                " OR (d.status = 'sending' AND d.lease_until < ?)"
                " ORDER BY d.updated_at, d.rowid LIMIT 1",
                (now, now),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            await connection.execute(
                "UPDATE pjsk_intel_deliveries SET status = 'sending',"
                " lease_until = ?, updated_at = ? WHERE report_id = ? AND target = ?",
                (now + LEASE_SECONDS, now, row["report_id"], row["target"]),
            )
            await connection.commit()
        return row["report_id"], row["target"], row["summary"]

    async def skip_delivery(self, report_id: str, target: str) -> None:
        # An unsubscribed notification becomes query-only, with no fake OneBot receipt.
        async with self._connect() as db:
            await db.execute(
                "DELETE FROM pjsk_intel_deliveries WHERE report_id=? AND target=? AND status='sending'",
                (report_id, target),
            )
            await db.commit()

    async def finish_delivery(self, report_id: str, target: str, message_id: str) -> None:
        async with self._connect() as connection:
            await connection.execute(
                "UPDATE pjsk_intel_deliveries SET status = 'delivered',"
                " message_id = ?, updated_at = ?, lease_until = 0 WHERE"
                " report_id = ? AND target = ?",
                (message_id, int(time.time()), report_id, target),
            )
            await connection.commit()

    async def retry_delivery(self, report_id: str, target: str, error: str | None) -> None:
        async with self._connect() as connection:
            connection.row_factory = aiosqlite.Row
            cursor = await connection.execute(
                "SELECT attempts FROM pjsk_intel_deliveries"
                " WHERE report_id = ? AND target = ?",
                (report_id, target),
            )
            row = await cursor.fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            now = int(time.time())
            if attempts >= MAX_ATTEMPTS:
                status = "permanent_failed"
                delay = 0
            else:
                status = "retry"
                delay = (
                    RETRY_BACKOFF_SECONDS[min(attempts - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                    if attempts <= len(RETRY_BACKOFF_SECONDS)
                    else RETRY_CEILING_SECONDS
                )
            await connection.execute(
                "UPDATE pjsk_intel_deliveries SET status = ?, attempts = ?,"
                " next_retry_at = ?, updated_at = ? WHERE report_id = ? AND target = ?",
                (status, attempts, now + delay, now, report_id, target),
            )
            await connection.execute(
                "UPDATE pjsk_intel_sources SET last_error = ?,"
                " consecutive_failures = consecutive_failures + 1"
                " WHERE source = (SELECT source FROM pjsk_intel_reports"
                " WHERE report_id = ?)",
                (error, report_id),
            )
            await connection.commit()

    # -- 图片过期清理（§11.2、§11.3）---------------------------------------------
    async def expire_images(self) -> int:
        now = int(time.time())
        async with self._connect() as connection:
            cursor = await connection.execute(
                "SELECT report_id, image_path FROM pjsk_intel_reports"
                " WHERE image_path IS NOT NULL AND image_expires_at > 0"
                " AND image_expires_at < ?",
                (now,),
            )
            rows = await cursor.fetchall()
        removed = 0
        for report_id, image_path in rows:
            path = Path(image_path)
            if path.is_file():
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    continue
            async with self._connect() as connection:
                await connection.execute(
                    "UPDATE pjsk_intel_reports SET image_path = NULL,"
                    " image_expires_at = 0 WHERE report_id = ?",
                    (report_id,),
                )
                await connection.commit()
        return removed


def _counts(report: dict) -> dict:
    objects = report.get("objects") or []
    counts: dict[str, int] = {}
    for obj in objects:
        counts[obj["entity_type"]] = counts.get(obj["entity_type"], 0) + 1
    if report.get("corrections"):
        counts["correction"] = len(report["corrections"])
    return counts


async def pump_deliveries(store: PjskIntelStore, settings: Settings) -> None:
    """发布队列泵（§12.5、§14.1）：租约领取 → 推 AkitoBot → 记录回执。

    正式通知带当前索引的浅色总览，制图失败时仅发文字。进程崩溃后接管过期租约。
    """
    last_expire = 0.0
    while True:
        claim = None
        try:
            claim = await store.claim_delivery()
            if claim is None:
                if time.time() - last_expire > 3600:
                    await store.expire_images()
                    last_expire = time.time()
                await asyncio.sleep(15)
                continue
            report_id, target, summary = claim
            payload = await store.push_payload(report_id, summary)
            async with httpx.AsyncClient(timeout=60) as client:
                response = await client.post(
                    settings.pjsk_intel_push_url,
                    json=payload,
                    headers={"Authorization": "Bearer %s" % settings.pjsk_intel_push_token},
                )
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("机器人回执格式错误")
            receipt = body.get("message_id")
            if response.status_code == 200 and body.get("ok") and body.get("skipped") == "unsubscribed":
                await store.skip_delivery(report_id, target)
            elif response.status_code == 200 and body.get("ok") and receipt is not None and str(receipt).strip():
                await store.finish_delivery(report_id, target, str(receipt))
                logger.info("pjsk-intel 投递完成 report=%s message_id=%s", report_id[:12], receipt)
            elif response.status_code == 409:
                await asyncio.sleep(5)  # Bot 侧同报告仍在发送中，稍后再试。
            else:
                detail = body.get("detail") or "缺少有效消息回执"
                await store.retry_delivery(report_id, target, f"bot {response.status_code}: {detail}")
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, ValueError, OSError) as error:
            logger.warning("pjsk-intel 投递异常 %s %s", claim[0][:12] if claim else "-", type(error).__name__)
            if claim:
                try:
                    await store.retry_delivery(claim[0], claim[1], "bot " + type(error).__name__)
                except Exception:
                    logger.exception("pjsk-intel 记录重试失败，交由租约超时恢复")
            else:
                await asyncio.sleep(15)
        except Exception as error:  # noqa: BLE001 - 泵必须永不退出
            logger.exception("pjsk-intel 投递泵异常：%s", error)
            await asyncio.sleep(30)


def _report_row(row) -> dict | None:
    if row is None:
        return None
    # r.* 的列序：report_id, run_id, source, title, summary, counts,
    # public_json, image_path, image_sha256, image_bytes, image_expires_at,
    # created_at, 之后是联表出来的 delivery_status, message_id。
    return {
        "report_id": row[0],
        "title": row[3],
        "summary": (row[14] if len(row) > 14 else None) or row[4],
        "counts": json.loads((row[15] if len(row) > 15 else None) or row[5] or "{}"),
        "public": json.loads(row[6] or "{}"),
        "image_sha256": row[8],
        "image_bytes": row[9],
        "image_expires_at": row[10],
        "created_at": row[11],
        "delivery_status": row[12] if len(row) > 12 else None,
        "message_id": row[13] if len(row) > 13 else None,
        "has_image": bool(row[7]) and int(row[10] or 0) >= time.time(),
    }


def _history_row(row) -> dict:
    return {
        "report_id": row[0],
        "title": row[1],
        "summary": row[2],
        "counts": json.loads(row[3] or "{}"),
        "created_at": row[4],
        "delivery_status": row[5],
        "message_id": row[6],
    }
