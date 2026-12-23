from __future__ import annotations

from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
import hashlib
import json
import logging
import math
from pathlib import Path
import shutil
import sqlite3
import time
import uuid

import aiosqlite

from app.domain.models import DrawLimitError, DrawResult, FixedSide

logger = logging.getLogger(__name__)


SCHEMA = """
CREATE TABLE IF NOT EXISTS visitors (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS draw_batches (
    id TEXT PRIMARY KEY,
    visitor_id TEXT NOT NULL REFERENCES visitors(id) ON DELETE CASCADE,
    requested_count INTEGER NOT NULL CHECK (requested_count BETWEEN 1 AND 3),
    fixed_side TEXT NOT NULL CHECK (fixed_side IN ('none', 'akito', 'toya')),
    fixed_name TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS draw_results (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES draw_batches(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 3),
    akito_name TEXT,
    toya_name TEXT,
    is_cooking INTEGER NOT NULL,
    special_type TEXT,
    special_asset TEXT,
    counts_as_cooking INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(batch_id, position)
);

CREATE TABLE IF NOT EXISTS draw_limits (
    visitor_id TEXT PRIMARY KEY REFERENCES visitors(id) ON DELETE CASCADE,
    last_draw_at TEXT,
    quota_day TEXT NOT NULL,
    daily_results INTEGER NOT NULL DEFAULT 0 CHECK (daily_results >= 0)
);

CREATE INDEX IF NOT EXISTS idx_batches_visitor_created
    ON draw_batches(visitor_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_results_batch_position
    ON draw_results(batch_id, position);
-- 「近 7 天」榜要按时间过滤，没有这条索引就是一次全表扫描。
CREATE INDEX IF NOT EXISTS idx_results_created_at
    ON draw_results(created_at);

-- MySekai 群友入口：QQ ↔ 游戏 ID 绑定，以及每次上传的审计记录。
-- 绑定资料只存公开信息（昵称/队长卡/头像），不存抓包内容。
-- 一个 QQ 可以绑多个角色；同一个游戏 ID 仍只能属于一个 QQ。
CREATE TABLE IF NOT EXISTS mysekai_bindings (
    qq TEXT NOT NULL,
    server TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    nickname TEXT,
    deck_id INTEGER,
    leader_card_id INTEGER,
    leader_avatar TEXT,
    profile_image_type TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qq, server, game_user_id)
);
CREATE INDEX IF NOT EXISTS idx_mysekai_bindings_game
    ON mysekai_bindings(server, game_user_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_mysekai_bindings_game
    ON mysekai_bindings(server, game_user_id);

-- 每个 QQ 当前查询的角色；浇水监听、高亮等配置仍按 QQ 共享。
CREATE TABLE IF NOT EXISTS mysekai_current_role (
    qq TEXT PRIMARY KEY,
    server TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mysekai_uploads (
    id TEXT PRIMARY KEY,
    qq TEXT NOT NULL,
    server TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    sites INTEGER NOT NULL,
    points INTEGER NOT NULL,
    drops INTEGER NOT NULL,
    push_status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mysekai_uploads_qq_created
    ON mysekai_uploads(qq, created_at DESC);

-- 来访次数：抓包里每个角色的累计 visitCount，按角色保存最近一次，供来访排行图。
CREATE TABLE IF NOT EXISTS mysekai_visit_totals (
    server TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    groups TEXT NOT NULL,
    captured_at_ms INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (server, game_user_id)
);

-- 来访基线：`day` 是游戏日（05:00 到次日 04:59 的归属日期），不是自然日。
CREATE TABLE IF NOT EXISTS mysekai_visit_baselines (
    qq TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    day TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (qq, game_user_id, day)
);

CREATE TABLE IF NOT EXISTS mysekai_water_watches (
    qq TEXT PRIMARY KEY,
    enabled_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mysekai_water_watch_materials (
    qq TEXT NOT NULL,
    material_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qq, material_id)
);

CREATE TABLE IF NOT EXISTS mysekai_watch_web (
    qq TEXT PRIMARY KEY,
    enabled_at TEXT NOT NULL
);

-- 看板在线心跳：页面开着时每 15 秒刷新一次，过期即视为已关闭。
CREATE TABLE IF NOT EXISTS mysekai_watch_presence (
    qq TEXT PRIMARY KEY,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mysekai_water_rounds (
    game_user_id TEXT NOT NULL,
    round_key TEXT NOT NULL,
    pushed_at TEXT NOT NULL,
    matched INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (game_user_id, round_key)
);

CREATE TABLE IF NOT EXISTS mysekai_watch_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    qq TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    round_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    targets_json TEXT,
    image_path TEXT,
    rounds INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mysekai_watch_events_qq
    ON mysekai_watch_events(qq, id);

CREATE TABLE IF NOT EXISTS mysekai_birthday_window (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    character_id INTEGER NOT NULL,
    character_name TEXT,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    observed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mysekai_highlight_materials (
    qq TEXT NOT NULL,
    resource_type TEXT NOT NULL DEFAULT 'mysekai_material',
    resource_id INTEGER NOT NULL,
    added_at TEXT NOT NULL,
    PRIMARY KEY (qq, resource_type, resource_id)
);

CREATE TABLE IF NOT EXISTS mysekai_convert_watches (
    qq TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    enabled_at TEXT NOT NULL,
    PRIMARY KEY (qq, game_user_id)
);

CREATE TABLE IF NOT EXISTS mysekai_convert_slots (
    game_user_id TEXT NOT NULL,
    slot_id INTEGER NOT NULL,
    server TEXT NOT NULL DEFAULT 'cn',
    batch_id TEXT,
    batch_start_at_ms INTEGER,
    observed_at_ms INTEGER,
    batch_source TEXT NOT NULL DEFAULT 'legacy_unknown',
    slot_payload TEXT,
    item_id INTEGER NOT NULL,
    finish_at_ms INTEGER NOT NULL,
    outcome_count INTEGER NOT NULL DEFAULT 0,
    notified INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (server, game_user_id, slot_id)
);

CREATE TABLE IF NOT EXISTS mysekai_convert_batches (
    batch_id TEXT PRIMARY KEY,
    server TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    slot_id INTEGER NOT NULL,
    batch_start_at_ms INTEGER,
    observed_at_ms INTEGER,
    finish_at_ms INTEGER,
    batch_source TEXT NOT NULL,
    slot_payload TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mysekai_observations (
    observation_id TEXT PRIMARY KEY,
    server TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    source_observed_at_ms INTEGER,
    source_time_kind TEXT,
    source_time_raw TEXT,
    refreshed_at_ms INTEGER,
    fields_present TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    received_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mysekai_observations_received
    ON mysekai_observations(received_at);

CREATE TABLE IF NOT EXISTS mysekai_observation_results (
    observation_id TEXT NOT NULL REFERENCES mysekai_observations(observation_id)
        ON DELETE CASCADE,
    state_scope TEXT NOT NULL,
    status TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    PRIMARY KEY (observation_id, state_scope)
);

CREATE TABLE IF NOT EXISTS mysekai_state_versions (
    server TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    state_scope TEXT NOT NULL,
    source_version_ms INTEGER,
    observation_id TEXT NOT NULL REFERENCES mysekai_observations(observation_id),
    content_sha256 TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (server, game_user_id, state_scope)
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mysekai_latest_capture (
    qq TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    upload_id TEXT NOT NULL,
    captured_at_ms INTEGER,
    uploaded_at_ms INTEGER,
    map_png BLOB NOT NULL,
    card_png BLOB NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qq, game_user_id)
);

CREATE TABLE IF NOT EXISTS mysekai_push_windows (
    game_user_id TEXT NOT NULL,
    window_key TEXT NOT NULL,
    upload_id TEXT NOT NULL,
    pushed_at TEXT NOT NULL,
    PRIMARY KEY (game_user_id, window_key)
);

CREATE TABLE IF NOT EXISTS mysekai_catalog_state (
    server TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    music_records TEXT,
    blueprints TEXT,
    fixtures TEXT,
    convert_slots TEXT,
    convert_histories TEXT,
    mysekai_rank INTEGER,
    game_rank INTEGER,
    refreshed_at_ms INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (server, game_user_id)
);

CREATE TABLE IF NOT EXISTS mysekai_birthday_state (
    server TEXT NOT NULL,
    game_user_id TEXT NOT NULL,
    party_id INTEGER NOT NULL,
    character_id INTEGER NOT NULL,
    obtained INTEGER NOT NULL,
    dropped INTEGER NOT NULL,
    total_point INTEGER NOT NULL,
    captured_at_ms INTEGER,
    captured_at_source TEXT,
    observation_id TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (server, game_user_id, party_id)
);
"""


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


SCHEMA_VERSION = 11
OBSERVATION_RETENTION_DAYS = 180
CONVERT_BATCH_RETENTION_DAYS = 30


def _convert_batch_id(
    server: str, game_user_id: str, slot_id: int, start_at_ms: int
) -> str:
    return f"{server}:{game_user_id}:{slot_id}:{start_at_ms}"


def _convert_batch_order(previous: list, incoming: list) -> tuple[bool, bool]:
    stored = {
        slot["slotId"]: slot
        for slot in previous
        if isinstance(slot, dict) and "slotId" in slot
    }
    candidates = {
        slot["slotId"]: slot
        for slot in incoming
        if isinstance(slot, dict) and "slotId" in slot
    }
    can_order_unknown = bool(stored) and stored.keys() == candidates.keys()
    for slot_id, slot in candidates.items():
        old = stored.get(slot_id)
        if old is None:
            can_order_unknown = False
            continue
        try:
            start = int(slot["convertStartAt"])
            previous_start = int(old["convertStartAt"])
            if start < previous_start:
                return True, False
            if start == previous_start and slot != old:
                finish = start + int(slot["convertCount"]) * int(slot["onceConvertMinutes"]) * 60_000
                previous_finish = previous_start + int(old["convertCount"]) * int(old["onceConvertMinutes"]) * 60_000
                if (
                    slot["mysekaiConvertItemId"] != old["mysekaiConvertItemId"]
                    or finish >= previous_finish
                ):
                    can_order_unknown = False
        except (KeyError, TypeError, ValueError):
            can_order_unknown = False
    return False, can_order_unknown


CHINA_TZ = timezone(timedelta(hours=8))


# 每日累计结果条数下限 -> 冷却秒数，按顺序命中最后满足的一项。
# 5 秒起步，相邻两档最多涨 2 倍；700 条之后进入高位墙。
COOLDOWN_TIERS: tuple[tuple[int, int], ...] = (
    (100, 10),
    (200, 20),
    (300, 30),
    (400, 45),
    (500, 60),
    (700, 120),
    (900, 300),
)


def cooldown_for_daily_results(daily_results: int, base_seconds: int = 5) -> int:
    if base_seconds <= 0:
        return 0
    seconds = base_seconds
    for threshold, tier_seconds in COOLDOWN_TIERS:
        if daily_results < threshold:
            break
        seconds = tier_seconds
    return seconds


def _with_decoded_asset(row) -> dict:
    item = dict(row)
    item["special_asset"] = decode_special_asset(item.get("special_asset"))
    return item


def encode_special_asset(stems: tuple[str | None, ...]) -> str | None:
    """记录里存本的图 stem 列表；全空（老记录 / 没有候选图）就存 NULL。"""
    return json.dumps(list(stems), ensure_ascii=False) if any(stems) else None


def decode_special_asset(raw: object) -> tuple[str | None, ...]:
    if not isinstance(raw, str) or not raw:
        return ()
    try:
        value = json.loads(raw)
    except ValueError:
        return ()
    return tuple(value) if isinstance(value, list) else ()


class SQLiteRepository:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    @asynccontextmanager
    async def connect(self):
        connection = await aiosqlite.connect(self.database_path)
        connection.row_factory = aiosqlite.Row
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.execute("PRAGMA busy_timeout = 5000")
        try:
            yield connection
        finally:
            await connection.close()

    async def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._backup_before_migrations()
        async with self.connect() as connection:
            await connection.execute("PRAGMA journal_mode = WAL")
            await connection.executescript(SCHEMA)
            try:
                await self._migrate_bindings_to_multi_role(connection)
                await self._migrate_convert_watches_to_roles(connection)
                await self._migrate_role_scoped_caches(connection)
            except Exception:
                # 迁移失败不能拖垮整站：读功能仍然可用，下次启动会重试。
                # 2026-10-30 线上事故就是迁移里 SQLITE_FULL 把整个服务卡在重启循环。
                logger.exception(
                    "MySekai schema migration failed; continuing with the current schema"
                )
            await connection.execute("BEGIN IMMEDIATE")
            rows = await (
                await connection.execute("SELECT version FROM schema_migrations ORDER BY version")
            ).fetchall()
            versions = [int(row["version"]) for row in rows]
            if versions and versions != list(range(1, versions[-1] + 1)):
                raise RuntimeError("Database migration history is incomplete")
            if versions and versions[-1] > SCHEMA_VERSION:
                raise RuntimeError("Database schema is newer than this application")
            for version, name, migrate in (
                (1, "legacy_runtime_columns", self._migrate_legacy_columns),
                (2, "observation_versions", self._backfill_state_versions),
                (3, "convert_batch_identity", self._migrate_convert_columns),
                (4, "convert_batch_snapshots", self._backfill_convert_batches),
                (5, "birthday_source_identity", self._migrate_birthday_columns),
                (6, "convert_batch_observation_version", self._migrate_convert_observations),
                (7, "convert_region_identity", self._migrate_convert_region),
                (8, "observation_decisions_and_retention", self._migrate_observation_evidence),
                (9, "birthday_party_identity", self._migrate_birthday_party_identity),
                (10, "water_watch_materials", self._migrate_water_watch_materials),
                (11, "expand_water_watch_materials", self._expand_water_watch_materials),
            ):
                if version in versions:
                    continue
                await migrate(connection)
                await connection.execute(
                    "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                    (version, name, utc_now()),
                )
            await connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_mysekai_convert_batch "
                "ON mysekai_convert_slots(batch_id) WHERE batch_id IS NOT NULL"
            )
            await connection.commit()
        try:
            # 历史来访计数来自每天的基线表；排行榜上线后群友立刻能看到全量数据。
            await self.backfill_visit_totals()
        except Exception:
            logger.warning("来访次数回填失败", exc_info=True)

    async def _ensure_columns(self, connection, table: str, definitions: tuple) -> None:
        columns = {
            row["name"]
            for row in await (
                await connection.execute(f"PRAGMA table_info({table})")
            ).fetchall()
        }
        for name, definition in definitions:
            if name not in columns:
                await connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    async def _migrate_legacy_columns(self, connection) -> None:
        await self._ensure_columns(connection, "draw_results", (("special_asset", "TEXT"),))
        await self._ensure_columns(
            connection,
            "mysekai_catalog_state",
            (
                ("mysekai_rank", "INTEGER"),
                ("game_rank", "INTEGER"),
                ("refreshed_at_ms", "INTEGER"),
                ("fixtures", "TEXT"),
                ("convert_slots", "TEXT"),
                ("convert_histories", "TEXT"),
                ("suite_uploaded_at_ms", "INTEGER"),
                ("mysekai_uploaded_at_ms", "INTEGER"),
            ),
        )
        await self._ensure_columns(
            connection, "mysekai_latest_capture", (("uploaded_at_ms", "INTEGER"),)
        )
        await self._ensure_columns(
            connection, "mysekai_water_rounds", (("matched", "INTEGER NOT NULL DEFAULT 0"),)
        )

    async def _migrate_birthday_columns(self, connection) -> None:
        await self._ensure_columns(
            connection, "mysekai_birthday_state",
            (("captured_at_source", "TEXT"), ("observation_id", "TEXT")),
        )

    async def _migrate_convert_columns(self, connection) -> None:
        await self._ensure_columns(
            connection,
            "mysekai_convert_slots",
            (
                ("server", "TEXT NOT NULL DEFAULT 'cn'"),
                ("batch_id", "TEXT"),
                ("batch_start_at_ms", "INTEGER"),
                ("observed_at_ms", "INTEGER"),
                ("batch_source", "TEXT NOT NULL DEFAULT 'legacy_unknown'"),
                ("slot_payload", "TEXT"),
            ),
        )

    async def _migrate_convert_observations(self, connection) -> None:
        await self._ensure_columns(
            connection, "mysekai_convert_slots", (("observed_at_ms", "INTEGER"),)
        )
        await self._ensure_columns(
            connection, "mysekai_convert_batches",
            (("observed_at_ms", "INTEGER"), ("finish_at_ms", "INTEGER")),
        )

    async def _migrate_convert_region(self, connection) -> None:
        columns = await (
            await connection.execute("PRAGMA table_info(mysekai_convert_slots)")
        ).fetchall()
        primary_key = [
            row["name"] for row in sorted(columns, key=lambda row: row["pk"]) if row["pk"]
        ]
        if primary_key == ["server", "game_user_id", "slot_id"]:
            return
        await connection.execute(
            "ALTER TABLE mysekai_convert_slots RENAME TO mysekai_convert_slots_legacy"
        )
        for statement in SCHEMA.split(";"):
            if statement.strip().startswith("CREATE TABLE IF NOT EXISTS mysekai_convert_slots ("):
                await connection.execute(statement)
                break
        names = ", ".join(row["name"] for row in columns)
        await connection.execute(
            f"INSERT INTO mysekai_convert_slots ({names}) "
            f"SELECT {names} FROM mysekai_convert_slots_legacy"
        )
        await connection.execute("DROP TABLE mysekai_convert_slots_legacy")

    async def _migrate_observation_evidence(self, connection) -> None:
        await self._ensure_columns(
            connection, "mysekai_observations", (("source_time_raw", "TEXT"),)
        )

    async def _migrate_birthday_party_identity(self, connection) -> None:
        columns = await (
            await connection.execute("PRAGMA table_info(mysekai_birthday_state)")
        ).fetchall()
        primary_key = [
            row["name"] for row in sorted(columns, key=lambda row: row["pk"]) if row["pk"]
        ]
        if primary_key == ["server", "game_user_id", "party_id"]:
            return
        await connection.execute(
            "ALTER TABLE mysekai_birthday_state RENAME TO mysekai_birthday_state_legacy"
        )
        for statement in SCHEMA.split(";"):
            if statement.strip().startswith(
                "CREATE TABLE IF NOT EXISTS mysekai_birthday_state ("
            ):
                await connection.execute(statement)
                break
        names = ", ".join(row["name"] for row in columns)
        await connection.execute(
            f"INSERT INTO mysekai_birthday_state ({names}) "
            f"SELECT {names} FROM mysekai_birthday_state_legacy"
        )
        await connection.execute("DROP TABLE mysekai_birthday_state_legacy")

    async def _migrate_water_watch_materials(self, connection) -> None:
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS mysekai_water_watch_materials (
                qq TEXT NOT NULL,
                material_id INTEGER NOT NULL CHECK (material_id IN (5, 12, 20)),
                updated_at TEXT NOT NULL,
                PRIMARY KEY (qq, material_id)
            )
            """
        )

    async def _expand_water_watch_materials(self, connection) -> None:
        await connection.execute(
            "ALTER TABLE mysekai_water_watch_materials "
            "RENAME TO mysekai_water_watch_materials_legacy"
        )
        await connection.execute(
            """
            CREATE TABLE mysekai_water_watch_materials (
                qq TEXT NOT NULL,
                material_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (qq, material_id)
            )
            """
        )
        await connection.execute(
            "INSERT INTO mysekai_water_watch_materials "
            "SELECT qq, material_id, updated_at "
            "FROM mysekai_water_watch_materials_legacy"
        )
        await connection.execute("DROP TABLE mysekai_water_watch_materials_legacy")

    def _backup_before_migrations(self) -> Path | None:
        if not self.database_path.exists() or self.database_path.stat().st_size == 0:
            return None
        source = sqlite3.connect(self.database_path)
        try:
            has_tables = source.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1"
            ).fetchone()
            if not has_tables:
                return None
            migration_table = source.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'schema_migrations'"
            ).fetchone()
            version = 0
            if migration_table:
                row = source.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
                ).fetchone()
                version = int(row[0]) if row else 0
            if version >= SCHEMA_VERSION:
                return None
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            backup_path = self.database_path.with_name(
                f"{self.database_path.name}.pre-v{SCHEMA_VERSION}-{stamp}-{uuid.uuid4().hex[:8]}.bak"
            )
            target = sqlite3.connect(backup_path)
            try:
                source.backup(target)
            finally:
                target.close()
            return backup_path
        finally:
            source.close()

    async def _backfill_convert_batches(self, connection) -> None:
        await self._migrate_convert_observations(connection)
        rows = await (
            await connection.execute(
                "SELECT server, game_user_id, slot_id, item_id, finish_at_ms, batch_id "
                "FROM mysekai_convert_slots WHERE batch_id IS NULL"
            )
        ).fetchall()
        for row in rows:
            server = str(row["server"])
            payload = None
            start_at_ms = None
            state = await (
                await connection.execute(
                    "SELECT convert_slots FROM mysekai_catalog_state "
                    "WHERE server = ? AND game_user_id = ?",
                    (server, row["game_user_id"]),
                )
            ).fetchone()
            if state is not None and state["convert_slots"]:
                try:
                    slots = json.loads(state["convert_slots"])
                    if not isinstance(slots, list):
                        raise ValueError("Legacy conversion state must be a list")
                    payload = next(
                        (
                            item
                            for item in slots
                            if isinstance(item, dict)
                            and int(item.get("slotId", -1)) == int(row["slot_id"])
                        ),
                        None,
                    )
                    if payload is not None:
                        start_at_ms = int(payload["convertStartAt"])
                        finish_at_ms = (
                            start_at_ms + int(payload["convertCount"])
                            * int(payload["onceConvertMinutes"]) * 60_000
                        )
                        if (
                            int(payload["mysekaiConvertItemId"]) != int(row["item_id"])
                            or finish_at_ms != int(row["finish_at_ms"])
                        ):
                            payload = None
                            start_at_ms = None
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    payload = None
                    start_at_ms = None
            if start_at_ms is None:
                batch_id = (
                    f"legacy:{server}:{row['game_user_id']}:{row['slot_id']}:"
                    f"{row['finish_at_ms']}:{row['item_id']}"
                )
                source = "legacy_unknown"
            else:
                batch_id = _convert_batch_id(
                    server, row["game_user_id"], row["slot_id"], start_at_ms
                )
                source = "convert_start_at"
            await connection.execute(
                "UPDATE mysekai_convert_slots SET server = ?, batch_id = ?, "
                "batch_start_at_ms = ?, batch_source = ?, slot_payload = ? "
                "WHERE server = ? AND game_user_id = ? AND slot_id = ?",
                (
                    server,
                    batch_id,
                    start_at_ms,
                    source,
                    None if payload is None else json.dumps(payload),
                    server,
                    row["game_user_id"],
                    row["slot_id"],
                ),
            )
        await connection.execute(
            """
            INSERT OR IGNORE INTO mysekai_convert_batches(
                batch_id, server, game_user_id, slot_id, batch_start_at_ms,
                observed_at_ms, finish_at_ms, batch_source, slot_payload, updated_at
            )
            SELECT batch_id, server, game_user_id, slot_id, batch_start_at_ms,
                   observed_at_ms, finish_at_ms, batch_source, slot_payload, updated_at
              FROM mysekai_convert_slots
             WHERE batch_id IS NOT NULL
            """
        )

    async def _backfill_state_versions(self, connection) -> None:
        rows = await (
            await connection.execute(
                """
                SELECT server, game_user_id, music_records, blueprints, fixtures,
                       convert_slots, convert_histories, mysekai_rank, refreshed_at_ms
                  FROM mysekai_catalog_state
                 WHERE NOT EXISTS (
                       SELECT 1 FROM mysekai_state_versions versions
                        WHERE versions.server = mysekai_catalog_state.server
                          AND versions.game_user_id = mysekai_catalog_state.game_user_id
                 )
                """
            )
        ).fetchall()
        json_scopes = {
            "music_records",
            "blueprints",
            "fixtures",
            "convert_slots",
            "convert_histories",
        }
        for row in rows:
            observation_id = f"legacy:{row['server']}:{row['game_user_id']}"
            fields = {
                scope: row[scope] is not None
                for scope in (
                    "music_records",
                    "blueprints",
                    "fixtures",
                    "convert_slots",
                    "convert_histories",
                    "mysekai_rank",
                    "refreshed_at_ms",
                )
            }
            await connection.execute(
                """
                INSERT OR IGNORE INTO mysekai_observations(
                    observation_id, server, game_user_id, event_kind,
                    source_observed_at_ms, source_time_kind, refreshed_at_ms,
                    fields_present, body_sha256, received_at
                ) VALUES (?, ?, ?, 'legacy_migration', NULL, NULL, ?, ?, 'legacy', ?)
                """,
                (
                    observation_id,
                    row["server"],
                    row["game_user_id"],
                    row["refreshed_at_ms"],
                    json.dumps(fields, sort_keys=True),
                    utc_now(),
                ),
            )
            for scope, present in fields.items():
                if not present:
                    continue
                value = row[scope]
                if scope in json_scopes:
                    try:
                        value = json.loads(value)
                    except (TypeError, json.JSONDecodeError):
                        continue
                encoded = json.dumps(
                    value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )
                await connection.execute(
                    """
                    INSERT OR IGNORE INTO mysekai_state_versions(
                        server, game_user_id, state_scope, source_version_ms,
                        observation_id, content_sha256, updated_at
                    ) VALUES (?, ?, ?, NULL, ?, ?, ?)
                    """,
                    (
                        row["server"],
                        row["game_user_id"],
                        scope,
                        observation_id,
                        hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
                        utc_now(),
                    ),
                )

    async def healthcheck(self) -> bool:
        try:
            async with self.connect() as connection:
                row = await (await connection.execute("SELECT 1 AS ok")).fetchone()
                return bool(row and row["ok"] == 1)
        except Exception:
            return False

    async def get_or_create_visitor(self, token_hash: str) -> dict:
        now = utc_now()
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            row = await (
                await connection.execute(
                    "SELECT id, created_at FROM visitors WHERE token_hash = ?",
                    (token_hash,),
                )
            ).fetchone()
            if row:
                await connection.execute(
                    "UPDATE visitors SET last_seen_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                visitor = {"id": row["id"], "created_at": row["created_at"]}
            else:
                visitor = {"id": str(uuid.uuid4()), "created_at": now}
                await connection.execute(
                    "INSERT INTO visitors(id, token_hash, created_at, last_seen_at) VALUES (?, ?, ?, ?)",
                    (visitor["id"], token_hash, now, now),
                )
            await connection.commit()
            return visitor

    async def create_draw(
        self,
        *,
        visitor_id: str,
        requested_count: int,
        fixed_side: FixedSide,
        fixed_name: str | None,
        results: list[DrawResult],
        cooldown_seconds: int = 5,
    ) -> tuple[str, str, int]:
        batch_id = str(uuid.uuid4())
        now = datetime.now(UTC)
        created_at = now.isoformat().replace("+00:00", "Z")
        quota_day = now.astimezone(CHINA_TZ).date().isoformat()
        result_count = len(results)
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            try:
                await connection.execute(
                    """
                    INSERT INTO draw_limits(visitor_id, quota_day, daily_results)
                    VALUES (?, ?, 0)
                    ON CONFLICT(visitor_id) DO NOTHING
                    """,
                    (visitor_id, quota_day),
                )
                limit_row = await (
                    await connection.execute(
                        "SELECT last_draw_at, quota_day, daily_results FROM draw_limits WHERE visitor_id = ?",
                        (visitor_id,),
                    )
                ).fetchone()
                daily_results = int(limit_row["daily_results"])
                last_draw_at = limit_row["last_draw_at"]
                if limit_row["quota_day"] != quota_day:
                    daily_results = 0
                    last_draw_at = None
                    await connection.execute(
                        "UPDATE draw_limits SET quota_day = ?, last_draw_at = NULL, daily_results = 0 WHERE visitor_id = ?",
                        (quota_day, visitor_id),
                    )
                required_cooldown = cooldown_for_daily_results(daily_results, cooldown_seconds)
                if required_cooldown and last_draw_at:
                    last_draw_datetime = datetime.fromisoformat(last_draw_at.replace("Z", "+00:00"))
                    elapsed = (now - last_draw_datetime).total_seconds()
                    if elapsed < required_cooldown:
                        retry_after = max(1, math.ceil(required_cooldown - elapsed))
                        raise DrawLimitError(
                            "抽取间隔太短，请稍后再试",
                            retry_after=retry_after,
                            details={
                                "reason": "cooldown",
                                "retry_after": retry_after,
                                "daily_results": daily_results,
                                "cooldown_seconds": required_cooldown,
                            },
                        )
                await connection.execute(
                    """
                    INSERT INTO draw_batches(id, visitor_id, requested_count, fixed_side, fixed_name, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (batch_id, visitor_id, requested_count, fixed_side, fixed_name, created_at),
                )
                await connection.executemany(
                    """
                    INSERT INTO draw_results(
                        id, batch_id, position, akito_name, toya_name, is_cooking,
                        special_type, special_asset, counts_as_cooking, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            str(uuid.uuid4()),
                            batch_id,
                            position,
                            result.akito_name,
                            result.toya_name,
                            int(result.is_cooking),
                            result.special_type,
                            encode_special_asset(result.special_asset_stems),
                            int(result.counts_as_cooking),
                            created_at,
                        )
                        for position, result in enumerate(results, 1)
                    ],
                )
                await connection.execute(
                    "UPDATE draw_limits SET last_draw_at = ?, quota_day = ?, daily_results = ? WHERE visitor_id = ?",
                    (created_at, quota_day, daily_results + result_count, visitor_id),
                )
                await connection.commit()
            except Exception:
                await connection.rollback()
                raise
        next_cooldown = cooldown_for_daily_results(daily_results + result_count, cooldown_seconds)
        return batch_id, created_at, next_cooldown

    async def profile(
        self,
        visitor_id: str,
        *,
        recent_limit: int = 50,
        recent_offset: int = 0,
        ranking_limit: int = 3,
        cooldown_seconds: int | None = None,
    ) -> dict:
        async with self.connect() as connection:
            rows = await (
                await connection.execute(
                    """
                    SELECT r.id, r.position, r.akito_name, r.toya_name, r.is_cooking,
                           r.special_type, r.special_asset, r.counts_as_cooking, r.created_at,
                           b.id AS batch_id, b.requested_count, b.fixed_side, b.fixed_name
                    FROM draw_results r
                    JOIN draw_batches b ON b.id = r.batch_id
                    WHERE b.visitor_id = ?
                    ORDER BY r.created_at DESC, b.rowid DESC, r.position DESC
                    """,
                    (visitor_id,),
                )
            ).fetchall()
            cooldown_remaining = None
            if cooldown_seconds is not None:
                limit_row = await (
                    await connection.execute(
                        "SELECT last_draw_at, quota_day, daily_results FROM draw_limits WHERE visitor_id = ?",
                        (visitor_id,),
                    )
                ).fetchone()
                cooldown_remaining = 0
                now = datetime.now(UTC)
                quota_day = now.astimezone(CHINA_TZ).date().isoformat()
                if limit_row and limit_row["quota_day"] == quota_day and limit_row["last_draw_at"]:
                    required_cooldown = cooldown_for_daily_results(
                        int(limit_row["daily_results"]), cooldown_seconds
                    )
                    last_draw_datetime = datetime.fromisoformat(
                        limit_row["last_draw_at"].replace("Z", "+00:00")
                    )
                    elapsed = (now - last_draw_datetime).total_seconds()
                    cooldown_remaining = max(0, math.ceil(required_cooldown - elapsed))

        draw_count = len(rows)
        random_draw_count = sum(1 for row in rows if row["fixed_side"] == "none")
        cooking_count = sum(int(row["counts_as_cooking"]) for row in rows)
        specials = Counter(row["special_type"] for row in rows if row["special_type"])
        normal_rows = [row for row in rows if not row["special_type"]]
        akito_hits = Counter(row["akito_name"] for row in normal_rows if row["akito_name"])
        toya_hits = Counter(row["toya_name"] for row in normal_rows if row["toya_name"])
        pair_hits = Counter(
            (row["akito_name"], row["toya_name"])
            for row in normal_rows
            if row["akito_name"] and row["toya_name"]
        )
        cooking_pairs = Counter(
            (row["akito_name"], row["toya_name"])
            for row in normal_rows
            if row["counts_as_cooking"] and row["akito_name"] and row["toya_name"]
        )
        # 「我最常被抽到做饭的组合」用 is_cooking：不含狐兔饭，跟上面含狐兔饭的
        # cooking_pairs 是两个口径。个人侧统计全部记录（固定模式也算），
        # 与既有的 pair_top 保持一致 —— 全站榜只算双方随机，两边有意区分开。
        cooking_pair_hits = Counter(
            (row["akito_name"], row["toya_name"])
            for row in normal_rows
            if row["is_cooking"] and row["akito_name"] and row["toya_name"]
        )
        rank_order: dict[tuple[str, str], int] = {}
        akito_order: dict[str, int] = {}
        toya_order: dict[str, int] = {}
        cooking_rank_order: dict[tuple[str, str], int] = {}
        for index, row in enumerate(rows):
            if row["special_type"]:
                continue
            akito_order.setdefault(row["akito_name"], index)
            toya_order.setdefault(row["toya_name"], index)
            rank_order.setdefault((row["akito_name"], row["toya_name"]), index)
            if row["is_cooking"]:
                cooking_rank_order.setdefault((row["akito_name"], row["toya_name"]), index)

        def top_names(counter: Counter, order: dict, limit: int = 3) -> list[dict]:
            values = sorted(counter.items(), key=lambda item: (-item[1], order.get(item[0], 10**9), str(item[0])))
            return [{"name": name, "count": count} for name, count in values[:limit]]

        pair_values = sorted(pair_hits.items(), key=lambda item: (-item[1], rank_order.get(item[0], 10**9), item[0]))
        cooking_pair_values = sorted(
            cooking_pair_hits.items(),
            key=lambda item: (-item[1], cooking_rank_order.get(item[0], 10**9), item[0]),
        )
        profile = {
            "draw_count": draw_count,
            "random_draw_count": random_draw_count,
            "cooking_count": cooking_count,
            "special_counts": dict(sorted(specials.items())),
            "akito_top": top_names(akito_hits, akito_order, ranking_limit),
            "toya_top": top_names(toya_hits, toya_order, ranking_limit),
            "pair_top": [
                {"akito_name": pair[0], "toya_name": pair[1], "count": count}
                for pair, count in pair_values[:ranking_limit]
            ],
            "cooking_pairs": [
                {"akito_name": pair[0], "toya_name": pair[1], "count": count}
                for pair, count in cooking_pairs.most_common()
            ],
            "cooking_pair_top": [
                {"akito_name": pair[0], "toya_name": pair[1], "count": count}
                for pair, count in cooking_pair_values[:ranking_limit]
            ],
            "recent": [
                _with_decoded_asset(row)
                for row in rows[recent_offset : recent_offset + recent_limit]
            ],
            "recent_total": len(rows),
            "recent_offset": recent_offset,
            "recent_limit": recent_limit,
            "recent_has_more": recent_offset + recent_limit < len(rows),
        }
        if cooldown_remaining is not None:
            profile["cooldown_remaining_seconds"] = cooldown_remaining
        return profile

    async def _rankings(
        self,
        connection,
        *,
        limit: int,
        since: str | None,
    ) -> dict:
        """四张榜。``since`` 为 None 时是全量口径，否则只统计该时刻之后的记录。

        两个口径共用同一套 SQL，只差一个时间过滤条件 —— 排行榜的口径（双方随机、
        排除特殊结果、做饭榜用 is_cooking）必须一模一样，否则「总榜」和「近 7 天」
        摆在一起会互相打架。
        """
        window = " AND r.created_at >= ?" if since else ""
        params = (since, limit) if since else (limit,)
        akito_rows = await (
            await connection.execute(
                f"""
                SELECT r.akito_name AS name, COUNT(*) AS count
                FROM draw_results r
                JOIN draw_batches b ON b.id = r.batch_id
                WHERE b.fixed_side = 'none'
                  AND r.special_type IS NULL AND r.akito_name IS NOT NULL
                  {window}
                GROUP BY r.akito_name
                ORDER BY count DESC, name COLLATE NOCASE ASC
                LIMIT ?
                """,
                params,
            )
        ).fetchall()
        toya_rows = await (
            await connection.execute(
                f"""
                SELECT r.toya_name AS name, COUNT(*) AS count
                FROM draw_results r
                JOIN draw_batches b ON b.id = r.batch_id
                WHERE b.fixed_side = 'none'
                  AND r.special_type IS NULL AND r.toya_name IS NOT NULL
                  {window}
                GROUP BY r.toya_name
                ORDER BY count DESC, name COLLATE NOCASE ASC
                LIMIT ?
                """,
                params,
            )
        ).fetchall()
        pair_rows = await (
            await connection.execute(
                f"""
                SELECT r.akito_name, r.toya_name, COUNT(*) AS count
                FROM draw_results r
                JOIN draw_batches b ON b.id = r.batch_id
                WHERE b.fixed_side = 'none'
                  AND r.special_type IS NULL
                  AND r.akito_name IS NOT NULL
                  AND r.toya_name IS NOT NULL
                  {window}
                GROUP BY r.akito_name, r.toya_name
                ORDER BY count DESC, akito_name COLLATE NOCASE ASC, toya_name COLLATE NOCASE ASC
                LIMIT ?
                """,
                params,
            )
        ).fetchall()
        # 「最常被抽到做饭的组合」：口径是双方随机 + 普通做饭（is_cooking），
        # 不含狐兔饭 —— 那张卡跟「最常出现的组合」并排放，两张榜差就差在这个条件上
        cooking_pair_rows = await (
            await connection.execute(
                f"""
                SELECT r.akito_name, r.toya_name, COUNT(*) AS count
                FROM draw_results r
                JOIN draw_batches b ON b.id = r.batch_id
                WHERE b.fixed_side = 'none'
                  AND r.is_cooking = 1
                  AND r.akito_name IS NOT NULL
                  AND r.toya_name IS NOT NULL
                  {window}
                GROUP BY r.akito_name, r.toya_name
                ORDER BY count DESC, r.akito_name COLLATE NOCASE ASC, r.toya_name COLLATE NOCASE ASC
                LIMIT ?
                """,
                params,
            )
        ).fetchall()
        return {
            "akito_top": [dict(row) for row in akito_rows],
            "toya_top": [dict(row) for row in toya_rows],
            "pair_top": [dict(row) for row in pair_rows],
            "cooking_pair_top": [dict(row) for row in cooking_pair_rows],
        }

    async def community_stats(self, *, limit: int = 10, recent_days: int = 7) -> dict:
        # 滚动窗口而不是自然日：刚过零点时自然日口径几乎是空的，榜会整片消失。
        # created_at 存的是 UTC ISO 串（…Z），字符串比较与时间比较等价。
        since = (
            (datetime.now(UTC) - timedelta(days=recent_days)).isoformat().replace("+00:00", "Z")
            if recent_days > 0
            else None
        )
        async with self.connect() as connection:
            total_row = await (
                await connection.execute("SELECT COUNT(*) AS total_draws FROM draw_results")
            ).fetchone()
            random_total_row = await (
                await connection.execute(
                    """
                    SELECT COUNT(*) AS random_draws
                    FROM draw_results r
                    JOIN draw_batches b ON b.id = r.batch_id
                    WHERE b.fixed_side = 'none'
                    """
                )
            ).fetchone()
            all_time = await self._rankings(connection, limit=limit, since=None)
            recent = (
                await self._rankings(connection, limit=limit, since=since) if since else None
            )
            # 单人纪录：只取最大值，不暴露是谁（访客本来就是匿名 cookie）
            cooking_record_row = await (
                await connection.execute(
                    """
                    SELECT MAX(hits) AS top FROM (
                        SELECT b.visitor_id AS visitor_id, COUNT(*) AS hits
                        FROM draw_results r
                        JOIN draw_batches b ON b.id = r.batch_id
                        WHERE r.counts_as_cooking = 1
                        GROUP BY b.visitor_id
                    )
                    """
                )
            ).fetchone()
            special_record_rows = await (
                await connection.execute(
                    """
                    SELECT special_type, MAX(hits) AS top FROM (
                        SELECT b.visitor_id AS visitor_id, r.special_type AS special_type, COUNT(*) AS hits
                        FROM draw_results r
                        JOIN draw_batches b ON b.id = r.batch_id
                        WHERE r.special_type IS NOT NULL
                        GROUP BY b.visitor_id, r.special_type
                    )
                    GROUP BY special_type
                    """
                )
            ).fetchall()

        return {
            "total_draws": int(total_row["total_draws"] if total_row else 0),
            "random_draws": int(random_total_row["random_draws"] if random_total_row else 0),
            **all_time,
            # 单人纪录只给数字，不给身份
            "record_holders": {
                "cooking": int(cooking_record_row["top"] or 0) if cooking_record_row else 0,
                "specials": {
                    row["special_type"]: int(row["top"] or 0) for row in special_record_rows
                },
            },
            # 近 N 天榜：和全量榜同口径，只多一个时间过滤。
            # 放在同一次调用里返回，是为了跟全量榜共用那份 60 秒缓存 ——
            # 拆成两个接口就是两把锁、两份扫描。
            "recent": (
                {"days": recent_days, "since": since, **recent} if recent else None
            ),
        }

    async def _migrate_bindings_to_multi_role(self, connection) -> None:
        """Rebuild ``mysekai_bindings`` with a composite key, once.

        The original table keyed on ``qq`` alone, so one QQ could hold a single
        role. SQLite cannot alter a primary key, so the table is rebuilt and the
        existing rows become each QQ's first (and current) role.

        Safety: the rebuild runs inside one transaction (SQLite DDL is
        transactional), so a crash rolls back to the old table. A previous
        interrupted run that left ``mysekai_bindings_legacy`` behind is repaired
        first, and a snapshot of the database is written next to it before any
        table is touched.
        """
        if await self._has_table(connection, "mysekai_bindings_legacy"):
            await self._recover_interrupted_binding_migration(connection)

        rows = await (
            await connection.execute("PRAGMA table_info(mysekai_bindings)")
        ).fetchall()
        primary_key = {row["name"]: int(row["pk"] or 0) for row in rows}
        primary_columns = {name for name, position in primary_key.items() if position}
        if primary_columns != {"qq"}:
            return

        await self._snapshot_before_binding_migration(connection)
        await connection.execute("BEGIN IMMEDIATE")
        try:
            await connection.execute(
                "ALTER TABLE mysekai_bindings RENAME TO mysekai_bindings_legacy"
            )
            await connection.execute(
                """
                CREATE TABLE mysekai_bindings (
                    qq TEXT NOT NULL,
                    server TEXT NOT NULL,
                    game_user_id TEXT NOT NULL,
                    nickname TEXT,
                    deck_id INTEGER,
                    leader_card_id INTEGER,
                    leader_avatar TEXT,
                    profile_image_type TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (qq, server, game_user_id)
                )
                """
            )
            await connection.execute(
                """
                INSERT INTO mysekai_bindings(
                    qq, server, game_user_id, nickname, deck_id, leader_card_id,
                    leader_avatar, profile_image_type, created_at, updated_at
                )
                SELECT
                    qq, server, game_user_id, nickname, deck_id, leader_card_id,
                    leader_avatar, profile_image_type, created_at, updated_at
                  FROM mysekai_bindings_legacy
                """
            )
            await connection.execute("DROP TABLE mysekai_bindings_legacy")
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_mysekai_bindings_game
                    ON mysekai_bindings(server, game_user_id)
                """
            )
            await connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS uq_mysekai_bindings_game
                    ON mysekai_bindings(server, game_user_id)
                """
            )
            await connection.execute(
                """
                INSERT OR REPLACE INTO mysekai_current_role(
                    qq, server, game_user_id, updated_at
                )
                SELECT qq, server, game_user_id, updated_at FROM mysekai_bindings
                """
            )
            await connection.commit()
        except Exception:
            await connection.rollback()
            raise

    async def _has_table(self, connection, name: str) -> bool:
        row = await (
            await connection.execute(
                """
                SELECT 1 FROM sqlite_master
                 WHERE type = 'table' AND name = ?
                """,
                (name,),
            )
        ).fetchone()
        return row is not None

    async def _recover_interrupted_binding_migration(self, connection) -> None:
        """A previous run stopped after RENAME: move the rows back, drop the husk.

        ``INSERT OR IGNORE`` keeps anything the new table already received, so
        this is safe both mid-crash and after a completed-but-uncleaned run.
        """
        await connection.execute("BEGIN IMMEDIATE")
        try:
            await connection.execute(
                """
                INSERT OR IGNORE INTO mysekai_bindings(
                    qq, server, game_user_id, nickname, deck_id, leader_card_id,
                    leader_avatar, profile_image_type, created_at, updated_at
                )
                SELECT
                    qq, server, game_user_id, nickname, deck_id, leader_card_id,
                    leader_avatar, profile_image_type, created_at, updated_at
                  FROM mysekai_bindings_legacy
                """
            )
            await connection.execute("DROP TABLE mysekai_bindings_legacy")
            await connection.execute(
                """
                INSERT OR REPLACE INTO mysekai_current_role(
                    qq, server, game_user_id, updated_at
                )
                SELECT qq, server, game_user_id, updated_at FROM mysekai_bindings
                """
            )
            await connection.commit()
        except Exception:
            await connection.rollback()
            raise

    def _has_room_for_snapshot(self) -> bool:
        """Whether a full-database copy fits with headroom to spare."""
        try:
            free = shutil.disk_usage(self.database_path.parent).free
            size = self.database_path.stat().st_size
        except OSError:
            return True
        return free > size * 2 + 64 * 1024 * 1024

    async def _snapshot_before_binding_migration(self, connection) -> None:
        """Write ``<db>.pre-multi-role.bak`` once; never block the migration."""
        backup = self.database_path.with_name(
            self.database_path.name + ".pre-multi-role.bak"
        )
        if backup.exists():
            return
        if not self._has_room_for_snapshot():
            # 快照本身要占一份全库大小；磁盘紧张时写它会正好压垮迁移。
            logger.warning("跳过 %s：磁盘余量不足", backup.name)
            return
        try:
            await connection.execute("VACUUM INTO ?", (str(backup),))
        except Exception:
            # 备份只是额外保险；迁移本身有事务，失败也回滚到旧表。
            pass

    async def _primary_key(self, connection, table: str) -> set[str]:
        rows = await (
            await connection.execute(f"PRAGMA table_info({table})")
        ).fetchall()
        return {row["name"] for row in rows if int(row["pk"] or 0)}

    async def _migrate_convert_watches_to_roles(self, connection) -> None:
        """Split the QQ-level convert subscription into one row per bound role.

        The old table keyed on ``qq`` alone, so one subscription covered every
        role. Expanding it to all currently bound roles matches what the old due
        query did (``JOIN watches ON w.qq = b.qq``). A subscription whose QQ has
        no binding left is dropped — consistent with "after unsubscribing
        everything, a newly bound role does not auto-subscribe".
        """
        if await self._has_table(connection, "mysekai_convert_watches_legacy"):
            await self._recover_interrupted_convert_watch_migration(connection)
        if await self._primary_key(connection, "mysekai_convert_watches") != {"qq"}:
            return
        await self._snapshot_before_convert_watch_migration(connection)
        await connection.execute("BEGIN IMMEDIATE")
        try:
            await connection.execute(
                "ALTER TABLE mysekai_convert_watches RENAME TO mysekai_convert_watches_legacy"
            )
            await connection.execute(
                """
                CREATE TABLE mysekai_convert_watches (
                    qq TEXT NOT NULL,
                    game_user_id TEXT NOT NULL,
                    enabled_at TEXT NOT NULL,
                    PRIMARY KEY (qq, game_user_id)
                )
                """
            )
            await self._copy_legacy_convert_watches(connection)
            await connection.execute("DROP TABLE mysekai_convert_watches_legacy")
            await connection.commit()
        except Exception:
            await connection.rollback()
            raise

    async def _copy_legacy_convert_watches(self, connection) -> None:
        await connection.execute(
            """
            INSERT OR IGNORE INTO mysekai_convert_watches(qq, game_user_id, enabled_at)
            SELECT w.qq, b.game_user_id, w.enabled_at
              FROM mysekai_convert_watches_legacy w
              JOIN mysekai_bindings b ON b.qq = w.qq
            """
        )

    async def _recover_interrupted_convert_watch_migration(self, connection) -> None:
        await connection.execute("BEGIN IMMEDIATE")
        try:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS mysekai_convert_watches (
                    qq TEXT NOT NULL,
                    game_user_id TEXT NOT NULL,
                    enabled_at TEXT NOT NULL,
                    PRIMARY KEY (qq, game_user_id)
                )
                """
            )
            await self._copy_legacy_convert_watches(connection)
            await connection.execute("DROP TABLE mysekai_convert_watches_legacy")
            await connection.commit()
        except Exception:
            await connection.rollback()
            raise

    async def _snapshot_before_convert_watch_migration(self, connection) -> None:
        backup = self.database_path.with_name(
            self.database_path.name + ".pre-convert-role-watch.bak"
        )
        if backup.exists():
            return
        if not self._has_room_for_snapshot():
            logger.warning("跳过 %s：磁盘余量不足", backup.name)
            return
        try:
            await connection.execute("VACUUM INTO ?", (str(backup),))
        except Exception:
            # 备份只是额外保险；迁移本身在事务里，失败会回滚。
            pass

    async def _migrate_role_scoped_caches(self, connection) -> None:
        """Give ``latest_capture`` and ``visit_baselines`` a role in the key.

        Both are caches: a rebuilt table costs the player one re-upload, while
        copying them row by row costs a full-table write. On 2026-10-30 the
        136 MB copy plus its rollback journal filled the disk and left
        ``paro-web`` in a restart loop, so both are now simply rebuilt.
        """
        if await self._primary_key(connection, "mysekai_latest_capture") == {"qq"}:
            await connection.execute("BEGIN IMMEDIATE")
            try:
                await connection.execute(
                    "DROP TABLE IF EXISTS mysekai_latest_capture_legacy"
                )
                await connection.execute("DROP TABLE mysekai_latest_capture")
                await connection.execute(
                    """
                    CREATE TABLE mysekai_latest_capture (
                        qq TEXT NOT NULL,
                        game_user_id TEXT NOT NULL,
                        upload_id TEXT NOT NULL,
                        captured_at_ms INTEGER,
                        uploaded_at_ms INTEGER,
                        map_png BLOB NOT NULL,
                        card_png BLOB NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (qq, game_user_id)
                    )
                    """
                )
                await connection.commit()
            except Exception:
                await connection.rollback()
                raise

        if await self._primary_key(connection, "mysekai_visit_baselines") == {
            "qq",
            "day",
        }:
            await connection.execute("BEGIN IMMEDIATE")
            try:
                await connection.execute("DROP TABLE mysekai_visit_baselines")
                await connection.execute(
                    """
                    CREATE TABLE mysekai_visit_baselines (
                        qq TEXT NOT NULL,
                        game_user_id TEXT NOT NULL,
                        day TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (qq, game_user_id, day)
                    )
                    """
                )
                await connection.commit()
            except Exception:
                await connection.rollback()
                raise

    async def create_mysekai_binding(
        self,
        *,
        qq: str,
        server: str,
        game_user_id: str,
        nickname: str | None,
        deck_id: int | None,
        leader_card_id: int | None,
        leader_avatar: str | None,
        profile_image_type: str | None,
    ) -> str | None:
        now = utc_now()
        auto_watched = False
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            try:
                same_row = await (
                    await connection.execute(
                        """
                        SELECT 1 FROM mysekai_bindings
                         WHERE qq = ? AND server = ? AND game_user_id = ?
                        """,
                        (qq, server, game_user_id),
                    )
                ).fetchone()
                if same_row:
                    await connection.rollback()
                    return "already_bound"
                game_row = await (
                    await connection.execute(
                        "SELECT 1 FROM mysekai_bindings WHERE server = ? AND game_user_id = ?",
                        (server, game_user_id),
                    )
                ).fetchone()
                if game_row:
                    await connection.rollback()
                    return "game_user_id"
                await connection.execute(
                    """
                    INSERT INTO mysekai_bindings(
                        qq, server, game_user_id, nickname, deck_id,
                        leader_card_id, leader_avatar, profile_image_type,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        qq,
                        server,
                        game_user_id,
                        nickname,
                        deck_id,
                        leader_card_id,
                        leader_avatar,
                        profile_image_type,
                        now,
                        now,
                    ),
                )
                # The first binding becomes the current role; later ones only do
                # so when the player switches explicitly.
                await connection.execute(
                    """
                    INSERT INTO mysekai_current_role(
                        qq, server, game_user_id, updated_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(qq) DO NOTHING
                    """,
                    (qq, server, game_user_id, now),
                )
                # 该 QQ 还有角色在订阅转换机提醒时，新角色自动纳入，
                # 避免用户为每个新号再订阅一次。与绑定写入同一事务。
                watching = await (
                    await connection.execute(
                        "SELECT 1 FROM mysekai_convert_watches WHERE qq = ? LIMIT 1",
                        (qq,),
                    )
                ).fetchone()
                auto_watched = watching is not None
                if auto_watched:
                    await connection.execute(
                        """
                        INSERT OR IGNORE INTO mysekai_convert_watches(
                            qq, game_user_id, enabled_at
                        ) VALUES (?, ?, ?)
                        """,
                        (qq, game_user_id, now),
                    )
                    # 这个 game id 之前可能留下过陈旧槽位，别在纳入瞬间补推。
                    await connection.execute(
                        """
                        UPDATE mysekai_convert_slots
                           SET notified = 1
                         WHERE game_user_id = ? AND finish_at_ms <= ?
                        """,
                        (game_user_id, int(time.time() * 1000)),
                    )
                await connection.commit()
            except Exception:
                await connection.rollback()
                raise
        if auto_watched:
            # 纳入订阅等同于订阅：这个角色可能是在别的 QQ 下（或解绑前）
            # 传过抓包，槽位已经在转了，回填后才推得出来。回填只是缓存，
            # 失败不能把已经提交的绑定打回去。
            try:
                await self.backfill_mysekai_convert_slots(
                    server, game_user_id, quiet_past=True
                )
            except Exception:
                logger.warning("自动纳入订阅后回填槽位失败", exc_info=True)
        return None

    async def get_mysekai_binding(self, qq: str) -> dict | None:
        """The QQ's current role: the explicit choice, else the newest binding."""
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    """
                    SELECT b.*
                      FROM mysekai_bindings b
                      JOIN mysekai_current_role c
                        ON c.qq = b.qq
                       AND c.server = b.server
                       AND c.game_user_id = b.game_user_id
                     WHERE b.qq = ?
                    """,
                    (qq,),
                )
            ).fetchone()
            if row is None:
                row = await (
                    await connection.execute(
                        """
                        SELECT * FROM mysekai_bindings
                         WHERE qq = ?
                         ORDER BY updated_at DESC
                         LIMIT 1
                        """,
                        (qq,),
                    )
                ).fetchone()
        return dict(row) if row else None

    async def list_mysekai_bindings(self, qq: str) -> list[dict]:
        """Every role this QQ has bound, oldest first.

        The order is the u1/u2 numbering the group commands show, so it must not
        depend on which role is current or which was updated last.
        """
        async with self.connect() as connection:
            rows = await (
                await connection.execute(
                    """
                    SELECT * FROM mysekai_bindings
                     WHERE qq = ?
                     ORDER BY created_at ASC, game_user_id ASC
                    """,
                    (qq,),
                )
            ).fetchall()
        return [dict(row) for row in rows]

    async def set_current_mysekai_role(
        self, qq: str, server: str, game_user_id: str
    ) -> bool:
        """Point the QQ at one of its bound roles; False when not bound."""
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    """
                    SELECT 1 FROM mysekai_bindings
                     WHERE qq = ? AND server = ? AND game_user_id = ?
                    """,
                    (qq, server, game_user_id),
                )
            ).fetchone()
            if row is None:
                return False
            await connection.execute(
                """
                INSERT INTO mysekai_current_role(
                    qq, server, game_user_id, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(qq) DO UPDATE SET
                    server = excluded.server,
                    game_user_id = excluded.game_user_id,
                    updated_at = excluded.updated_at
                """,
                (qq, server, game_user_id, utc_now()),
            )
            await connection.commit()
        return True

    async def get_mysekai_binding_by_game(
        self, server: str, game_user_id: str
    ) -> dict | None:
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    "SELECT * FROM mysekai_bindings WHERE server = ? AND game_user_id = ?",
                    (server, game_user_id),
                )
            ).fetchone()
        return dict(row) if row else None

    async def update_mysekai_binding_profile(
        self,
        *,
        qq: str,
        nickname: str | None,
        deck_id: int | None,
        leader_card_id: int | None,
        leader_avatar: str | None,
        profile_image_type: str | None,
        #: Required: defaulting to the current role is what caused an uploaded
        #: second role to be filed under the first one.
        game_user_id: str,
    ) -> dict | None:
        target = game_user_id
        async with self.connect() as connection:
            await connection.execute(
                """
                UPDATE mysekai_bindings
                SET nickname = ?, deck_id = ?, leader_card_id = ?,
                    leader_avatar = ?, profile_image_type = ?, updated_at = ?
                WHERE qq = ? AND game_user_id = ?
                """,
                (
                    nickname,
                    deck_id,
                    leader_card_id,
                    leader_avatar,
                    profile_image_type,
                    utc_now(),
                    qq,
                    target,
                ),
            )
            row = await (
                await connection.execute(
                    """
                    SELECT * FROM mysekai_bindings
                     WHERE qq = ? AND game_user_id = ?
                    """,
                    (qq, target),
                )
            ).fetchone()
            await connection.commit()
        return dict(row) if row else None

    async def delete_mysekai_binding(
        self, qq: str, game_user_id: str | None = None
    ) -> dict | None:
        """Unbind one role (default: the current one) and keep the rest."""
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            try:
                current = await (
                    await connection.execute(
                        "SELECT game_user_id FROM mysekai_current_role WHERE qq = ?",
                        (qq,),
                    )
                ).fetchone()
                current_id = current["game_user_id"] if current else None
                target = game_user_id or current_id
                if target is None:
                    newest = await (
                        await connection.execute(
                            """
                            SELECT game_user_id FROM mysekai_bindings
                             WHERE qq = ?
                             ORDER BY updated_at DESC LIMIT 1
                            """,
                            (qq,),
                        )
                    ).fetchone()
                    target = newest["game_user_id"] if newest else None
                if target is None:
                    await connection.rollback()
                    return None
                row = await (
                    await connection.execute(
                        """
                        SELECT * FROM mysekai_bindings
                         WHERE qq = ? AND game_user_id = ?
                        """,
                        (qq, target),
                    )
                ).fetchone()
                if row is None:
                    await connection.rollback()
                    return None
                await connection.execute(
                    """
                    DELETE FROM mysekai_bindings
                     WHERE qq = ? AND game_user_id = ?
                    """,
                    (qq, target),
                )
                await connection.execute(
                    """
                    DELETE FROM mysekai_latest_capture
                     WHERE qq = ? AND game_user_id = ?
                    """,
                    (qq, target),
                )
                await connection.execute(
                    """
                    DELETE FROM mysekai_visit_baselines
                     WHERE qq = ? AND game_user_id = ?
                    """,
                    (qq, target),
                )
                # 角色没了，它的订阅必须一起删：否则「该 QQ 还有角色在订阅」
                # 会永远成立，之后新绑的角色会被错误地自动纳入。
                await connection.execute(
                    """
                    DELETE FROM mysekai_convert_watches
                     WHERE qq = ? AND game_user_id = ?
                    """,
                    (qq, target),
                )
                await connection.execute(
                    "DELETE FROM mysekai_convert_slots WHERE game_user_id = ?",
                    (target,),
                )
                remaining = await (
                    await connection.execute(
                        """
                        SELECT server, game_user_id FROM mysekai_bindings
                         WHERE qq = ?
                         ORDER BY updated_at DESC LIMIT 1
                        """,
                        (qq,),
                    )
                ).fetchone()
                if remaining is None:
                    await connection.execute(
                        "DELETE FROM mysekai_current_role WHERE qq = ?", (qq,)
                    )
                elif target == current_id:
                    # 删掉的正是当前角色：回退到最近的一个。
                    await connection.execute(
                        """
                        INSERT INTO mysekai_current_role(
                            qq, server, game_user_id, updated_at
                        ) VALUES (?, ?, ?, ?)
                        ON CONFLICT(qq) DO UPDATE SET
                            server = excluded.server,
                            game_user_id = excluded.game_user_id,
                            updated_at = excluded.updated_at
                        """,
                        (qq, remaining["server"], remaining["game_user_id"], utc_now()),
                    )
                await connection.commit()
                return dict(row)
            except Exception:
                await connection.rollback()
                raise

    async def backfill_visit_totals(self) -> int:
        """Seed ``mysekai_visit_totals`` from the per-day visit baselines.

        每次上传都会把当天的来访计数写成基线（``mysekai_visit_baselines``），
        那是现成的历史数据：按角色逐组取最大值合并进来，排行功能一上线就能
        看到群友过去的表现，不用等他们重新上传。幂等，启动时跑一次即可。
        """
        async with self.connect() as connection:
            rows = await (
                await connection.execute(
                    """
                    SELECT b.qq, b.game_user_id, b.day, b.payload, d.server
                      FROM mysekai_visit_baselines b
                      LEFT JOIN mysekai_bindings d
                             ON d.qq = b.qq AND d.game_user_id = b.game_user_id
                     ORDER BY b.day
                    """
                )
            ).fetchall()
            if not rows:
                return 0
            merged: dict[tuple[str, str], dict[str, int]] = {}
            for row in rows:
                try:
                    payload = json.loads(row["payload"])
                except (ValueError, TypeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                key = (row["server"] or "cn", row["game_user_id"])
                bucket = merged.setdefault(key, {})
                for group_id, count in payload.items():
                    try:
                        value = int(count)
                    except (TypeError, ValueError):
                        continue
                    bucket[str(group_id)] = max(value, bucket.get(str(group_id), 0))
            stored = 0
            for (server, game_user_id), groups in merged.items():
                existing = await (
                    await connection.execute(
                        "SELECT groups FROM mysekai_visit_totals"
                        " WHERE server = ? AND game_user_id = ?",
                        (server, game_user_id),
                    )
                ).fetchone()
                if existing is not None:
                    try:
                        current = json.loads(existing["groups"])
                    except (ValueError, TypeError):
                        current = {}
                    for group_id, value in current.items():
                        groups[group_id] = max(int(value), groups.get(group_id, 0))
                await connection.execute(
                    """
                    INSERT INTO mysekai_visit_totals(
                        server, game_user_id, groups, captured_at_ms, updated_at
                    ) VALUES (?, ?, ?, NULL, ?)
                    ON CONFLICT(server, game_user_id) DO UPDATE SET
                        groups = excluded.groups,
                        updated_at = excluded.updated_at
                    """,
                    (
                        server,
                        game_user_id,
                        json.dumps(groups, separators=(",", ":")),
                        utc_now(),
                    ),
                )
                stored += 1
            await connection.commit()
        return stored

    async def get_mysekai_visit_totals(
        self, server: str, game_user_id: str
    ) -> dict | None:
        """``{"groups": {group_id: count}, "captured_at_ms": int | None}``."""
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    """
                    SELECT groups, captured_at_ms FROM mysekai_visit_totals
                     WHERE server = ? AND game_user_id = ?
                    """,
                    (server, game_user_id),
                )
            ).fetchone()
        if row is None:
            return None
        try:
            groups = json.loads(row["groups"])
        except (ValueError, TypeError):
            return None
        if not isinstance(groups, dict):
            return None
        return {"groups": groups, "captured_at_ms": row["captured_at_ms"]}

    async def set_mysekai_visit_totals(
        self,
        server: str,
        game_user_id: str,
        groups: dict,
        captured_at_ms: int | None,
    ) -> None:
        async with self.connect() as connection:
            await connection.execute(
                """
                INSERT INTO mysekai_visit_totals(
                    server, game_user_id, groups, captured_at_ms, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(server, game_user_id) DO UPDATE SET
                    groups = excluded.groups,
                    captured_at_ms = excluded.captured_at_ms,
                    updated_at = excluded.updated_at
                """,
                (
                    server,
                    game_user_id,
                    json.dumps(groups, separators=(",", ":")),
                    captured_at_ms,
                    utc_now(),
                ),
            )
            await connection.commit()

    async def get_mysekai_visit_baseline(
        self, qq: str, game_user_id: str, day: str
    ) -> dict | None:
        """The visit counts captured on this role's first upload of ``day``.

        ``day`` is the game day (05:00 → 04:59), not the calendar day: each
        character hands out one memoria per game day, so a baseline only means
        anything inside one game day.
        """
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    """
                    SELECT payload FROM mysekai_visit_baselines
                     WHERE qq = ? AND game_user_id = ? AND day = ?
                    """,
                    (qq, game_user_id, day),
                )
            ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["payload"])
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    async def set_mysekai_visit_baseline(
        self, qq: str, game_user_id: str, day: str, payload: dict
    ) -> None:
        """Record the game day's first baseline; later uploads never overwrite it."""
        async with self.connect() as connection:
            await connection.execute(
                """
                INSERT INTO mysekai_visit_baselines(
                    qq, game_user_id, day, payload, created_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(qq, game_user_id, day) DO NOTHING
                """,
                (
                    qq,
                    game_user_id,
                    day,
                    json.dumps(payload, ensure_ascii=False),
                    utc_now(),
                ),
            )
            await connection.commit()

    async def set_mysekai_water_watch(self, qq: str, enabled: bool) -> None:
        """Turn the watering watch on or off for one QQ.

        Enabling an already-enabled watch is a no-op: ``enabled_at`` is the
        counting start, and a repeated command must not reset it. To start a
        fresh count, close first and then open again.
        """
        async with self.connect() as connection:
            if enabled:
                await connection.execute(
                    """
                    INSERT INTO mysekai_water_watches(qq, enabled_at)
                    VALUES (?, ?)
                    ON CONFLICT(qq) DO NOTHING
                    """,
                    (qq, utc_now()),
                )
            else:
                await connection.execute(
                    "DELETE FROM mysekai_water_watches WHERE qq = ?", (qq,)
                )
            await connection.commit()

    async def is_mysekai_water_watch(self, qq: str) -> bool:
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    "SELECT 1 FROM mysekai_water_watches WHERE qq = ?", (qq,)
                )
            ).fetchone()
        return row is not None

    async def mysekai_water_watch_enabled_at(self, qq: str) -> str | None:
        """When this QQ last opened the watering watch."""
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    "SELECT enabled_at FROM mysekai_water_watches WHERE qq = ?", (qq,)
                )
            ).fetchone()
        return str(row[0]) if row is not None else None

    async def list_mysekai_water_watch_materials(self, qq: str) -> list[int]:
        """Explicit material ids for this QQ; configured-empty stays empty."""
        async with self.connect() as connection:
            rows = await (
                await connection.execute(
                    "SELECT material_id FROM mysekai_water_watch_materials "
                    "WHERE qq = ? ORDER BY material_id",
                    (qq,),
                )
            ).fetchall()
        return [int(row["material_id"]) for row in rows]

    async def replace_mysekai_water_watch_materials(
        self, qq: str, material_ids: frozenset[int]
    ) -> None:
        """Replace the persisted selection without touching the watch switch."""
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            await connection.execute(
                "DELETE FROM mysekai_water_watch_materials WHERE qq = ?", (qq,)
            )
            now = utc_now()
            await connection.executemany(
                "INSERT INTO mysekai_water_watch_materials"
                "(qq, material_id, updated_at) VALUES (?, ?, ?)",
                [(qq, material_id, now) for material_id in sorted(material_ids)],
            )
            await connection.commit()

    async def set_mysekai_convert_watch(
        self, qq: str, enabled: bool, game_user_id: str | None = None
    ) -> list[str]:
        """Turn the converter-completion watch on or off.

        ``game_user_id=None`` covers every role bound to the QQ (or clears them
        all); passing one id scopes the change to that role. Returns the role
        ids the call touched, in binding order, so the caller can render uN.
        """
        now_ms = int(time.time() * 1000)
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            try:
                if enabled:
                    rows = await (
                        await connection.execute(
                            """
                            SELECT game_user_id FROM mysekai_bindings
                             WHERE qq = ?
                             ORDER BY created_at ASC, game_user_id ASC
                            """,
                            (qq,),
                        )
                    ).fetchall()
                    targets = [row["game_user_id"] for row in rows]
                    if game_user_id is not None:
                        targets = [game_user_id]
                    for target in targets:
                        await connection.execute(
                            """
                            INSERT INTO mysekai_convert_watches(
                                qq, game_user_id, enabled_at
                            ) VALUES (?, ?, ?)
                            ON CONFLICT(qq, game_user_id) DO UPDATE SET
                                enabled_at = excluded.enabled_at
                            """,
                            (qq, target, utc_now()),
                        )
                    if targets:
                        # 订阅这一刻之前就已完成（甚至已领取）的槽不再补推，
                        # 否则刚订阅就被历史槽刷屏。范围必须与本次订阅一致，
                        # 否则只订 u2 会把 u1 的待推槽一起静音。
                        placeholders = ",".join("?" for _ in targets)
                        await connection.execute(
                            f"""
                            UPDATE mysekai_convert_slots
                               SET notified = 1
                             WHERE finish_at_ms <= ?
                               AND game_user_id IN ({placeholders})
                            """,
                            (now_ms, *targets),
                        )
                else:
                    if game_user_id is None:
                        await connection.execute(
                            "DELETE FROM mysekai_convert_watches WHERE qq = ?",
                            (qq,),
                        )
                    else:
                        await connection.execute(
                            """
                            DELETE FROM mysekai_convert_watches
                             WHERE qq = ? AND game_user_id = ?
                            """,
                            (qq, game_user_id),
                        )
                    targets = []
                await connection.commit()
            except Exception:
                await connection.rollback()
                raise
        return targets

    async def clear_mysekai_water_watches(self) -> int:
        """Turn the watering watch off for every QQ.

        Used by the superuser command after a logic change that old
        subscriptions would misrepresent; players opt in again themselves.
        Round history is kept, but counting restarts from each player's
        next ``开启浇水监听``.
        """
        async with self.connect() as connection:
            row = await (
                await connection.execute("SELECT COUNT(*) FROM mysekai_water_watches")
            ).fetchone()
            await connection.execute("DELETE FROM mysekai_water_watches")
            await connection.commit()
        return int(row[0]) if row else 0

    async def count_mysekai_water_watches(self) -> int:
        """How many QQs currently have a watering watch open."""
        async with self.connect() as connection:
            row = await (
                await connection.execute("SELECT COUNT(*) FROM mysekai_water_watches")
            ).fetchone()
        return int(row[0]) if row else 0

    async def set_mysekai_birthday_window(
        self,
        *,
        character_id: int,
        character_name: str | None,
        start_ms: int,
        end_ms: int,
    ) -> None:
        """Remember the birthday window currently being observed."""
        async with self.connect() as connection:
            await connection.execute(
                """
                INSERT INTO mysekai_birthday_window(
                    id, character_id, character_name, start_ms, end_ms, observed_at
                )
                VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    character_id = excluded.character_id,
                    character_name = excluded.character_name,
                    start_ms = excluded.start_ms,
                    end_ms = excluded.end_ms,
                    observed_at = excluded.observed_at
                """,
                (character_id, character_name, start_ms, end_ms, utc_now()),
            )
            await connection.commit()

    async def get_mysekai_birthday_window(self) -> dict | None:
        """The last birthday window this service observed, if any."""
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    """
                    SELECT character_id, character_name, start_ms, end_ms, observed_at
                      FROM mysekai_birthday_window
                     WHERE id = 1
                    """
                )
            ).fetchone()
        return dict(row) if row is not None else None

    async def delete_mysekai_birthday_window(self) -> None:
        """Forget the observed window once its watches have been closed."""
        async with self.connect() as connection:
            await connection.execute(
                "DELETE FROM mysekai_birthday_window WHERE id = 1"
            )
            await connection.commit()

    async def list_mysekai_highlight_materials(self, qq: str) -> list[int]:
        """Material ids this QQ asked to highlight, in insertion order."""
        async with self.connect() as connection:
            rows = await (
                await connection.execute(
                    """
                    SELECT resource_id
                      FROM mysekai_highlight_materials
                     WHERE qq = ? AND resource_type = 'mysekai_material'
                     ORDER BY added_at, resource_id
                    """,
                    (qq,),
                )
            ).fetchall()
        return [int(row[0]) for row in rows]

    async def set_mysekai_highlight_materials(
        self, qq: str, resource_ids: list[int]
    ) -> None:
        """Replace this QQ's whole highlight list in one transaction."""
        async with self.connect() as connection:
            await connection.execute(
                "DELETE FROM mysekai_highlight_materials WHERE qq = ?", (qq,)
            )
            now = utc_now()
            await connection.executemany(
                """
                INSERT INTO mysekai_highlight_materials(
                    qq, resource_type, resource_id, added_at
                ) VALUES (?, 'mysekai_material', ?, ?)
                """,
                [(qq, int(resource_id), now) for resource_id in resource_ids],
            )
            await connection.commit()

    async def remove_mysekai_highlight_materials(
        self, qq: str, resource_ids: list[int]
    ) -> int:
        """Remove the named material ids; returns how many rows were deleted."""
        if not resource_ids:
            return 0
        placeholders = ",".join("?" for _ in resource_ids)
        async with self.connect() as connection:
            cursor = await connection.execute(
                f"""
                DELETE FROM mysekai_highlight_materials
                 WHERE qq = ?
                   AND resource_type = 'mysekai_material'
                   AND resource_id IN ({placeholders})
                """,
                (qq, *resource_ids),
            )
            await connection.commit()
        return int(cursor.rowcount or 0)

    async def clear_mysekai_highlight_materials(self, qq: str) -> int:
        """Drop every extra highlight for one QQ; returns the old count."""
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    "SELECT COUNT(*) FROM mysekai_highlight_materials WHERE qq = ?",
                    (qq,),
                )
            ).fetchone()
            await connection.execute(
                "DELETE FROM mysekai_highlight_materials WHERE qq = ?", (qq,)
            )
            await connection.commit()
        return int(row[0]) if row else 0

    async def clear_mysekai_convert_watches(self) -> tuple[int, int]:
        """Drop every converter subscription together with its slot rows.

        Used by the superuser command after a change the old rows would
        misrepresent: players subscribe again, and subscribing re-reads their
        latest capture.
        """
        async with self.connect() as connection:
            watched = await (
                await connection.execute("SELECT COUNT(*) FROM mysekai_convert_watches")
            ).fetchone()
            slotted = await (
                await connection.execute("SELECT COUNT(*) FROM mysekai_convert_slots")
            ).fetchone()
            await connection.execute("DELETE FROM mysekai_convert_watches")
            await connection.execute("DELETE FROM mysekai_convert_slots")
            await connection.commit()
        return (int(watched[0]) if watched else 0, int(slotted[0]) if slotted else 0)

    async def save_mysekai_latest_capture(
        self,
        *,
        qq: str,
        game_user_id: str,
        upload_id: str,
        captured_at_ms: int | None,
        uploaded_at_ms: int | None,
        map_png: bytes,
        card_png: bytes,
    ) -> None:
        """Keep the newest upload's two images so the bot can show them on demand."""
        async with self.connect() as connection:
            await connection.execute(
                """
                INSERT INTO mysekai_latest_capture(
                    qq, game_user_id, upload_id, captured_at_ms, uploaded_at_ms,
                    map_png, card_png, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qq, game_user_id) DO UPDATE SET
                    upload_id = excluded.upload_id,
                    captured_at_ms = excluded.captured_at_ms,
                    uploaded_at_ms = excluded.uploaded_at_ms,
                    map_png = excluded.map_png,
                    card_png = excluded.card_png,
                    updated_at = excluded.updated_at
                """,
                (
                    qq,
                    game_user_id,
                    upload_id,
                    captured_at_ms,
                    uploaded_at_ms,
                    map_png,
                    card_png,
                    utc_now(),
                ),
            )
            await connection.commit()

    async def get_mysekai_latest_capture(
        self, qq: str, game_user_id: str
    ) -> dict | None:
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    """
                    SELECT captured_at_ms, uploaded_at_ms, map_png, card_png
                      FROM mysekai_latest_capture
                     WHERE qq = ? AND game_user_id = ?
                    """,
                    (qq, game_user_id),
                )
            ).fetchone()
        if row is None:
            return None
        return {
            "captured_at_ms": row[0],
            "uploaded_at_ms": row[1],
            "map_png": bytes(row[2]),
            "card_png": bytes(row[3]),
        }

    async def set_mysekai_data_times(
        self,
        *,
        server: str,
        game_user_id: str,
        suite_uploaded_at_ms: int | None = None,
        mysekai_uploaded_at_ms: int | None = None,
    ) -> None:
        """Record when each kind of data last reached us.

        ``suite`` is Haruki's own upload time for the published suite;
        ``mysekai`` is when the capture carrying the MySekai data arrived.
        Either may be omitted, and omitting one keeps the stored value.
        """
        async with self.connect() as connection:
            await connection.execute(
                """
                INSERT INTO mysekai_catalog_state(
                    server, game_user_id, suite_uploaded_at_ms,
                    mysekai_uploaded_at_ms, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(server, game_user_id) DO UPDATE SET
                    suite_uploaded_at_ms=COALESCE(
                        excluded.suite_uploaded_at_ms, suite_uploaded_at_ms
                    ),
                    mysekai_uploaded_at_ms=COALESCE(
                        excluded.mysekai_uploaded_at_ms, mysekai_uploaded_at_ms
                    ),
                    updated_at=excluded.updated_at
                """,
                (
                    server,
                    game_user_id,
                    suite_uploaded_at_ms,
                    mysekai_uploaded_at_ms,
                    utc_now(),
                ),
            )
            await connection.commit()

    async def claim_mysekai_push_window(
        self, game_user_id: str, window_key: str, upload_id: str
    ) -> bool:
        """Take this player's one push slot for the refresh window.

        Returns ``True`` only for the first upload in the window, so the
        caller pushes then and stays silent for the rest of it. A failed
        push releases the slot again (see ``release_mysekai_push_window``).
        """
        async with self.connect() as connection:
            cursor = await connection.execute(
                """
                INSERT OR IGNORE INTO mysekai_push_windows(
                    game_user_id, window_key, upload_id, pushed_at
                ) VALUES (?, ?, ?, ?)
                """,
                (game_user_id, window_key, upload_id, utc_now()),
            )
            await connection.commit()
            claimed = cursor.rowcount == 1
            await cursor.close()
        return claimed

    async def release_mysekai_push_window(
        self, game_user_id: str, window_key: str, upload_id: str
    ) -> None:
        """Give the window back after a failed push so a retry can still send."""
        async with self.connect() as connection:
            await connection.execute(
                """
                DELETE FROM mysekai_push_windows
                 WHERE game_user_id = ? AND window_key = ? AND upload_id = ?
                """,
                (game_user_id, window_key, upload_id),
            )
            await connection.commit()

    async def is_mysekai_convert_watch(self, qq: str, game_user_id: str) -> bool:
        async with self.connect() as connection:
            row = await (
                await connection.execute(
                    """
                    SELECT 1 FROM mysekai_convert_watches
                     WHERE qq = ? AND game_user_id = ?
                    """,
                    (qq, game_user_id),
                )
            ).fetchone()
        return row is not None

    async def record_mysekai_convert_slots(
        self,
        game_user_id: str,
        slots: list,
        *,
        server: str = "cn",
        quiet_past: bool = False,
        observed_at_ms: int | None = None,
    ) -> None:
        """Apply the same snapshot to catalog state and conversion reminders."""
        observation_id = str(uuid.uuid4())
        await self.record_mysekai_observation(
            observation_id=observation_id,
            server=server,
            game_user_id=game_user_id,
            event_kind="convert_subscription" if quiet_past else "convert_state",
            source_observed_at_ms=observed_at_ms,
            source_time_kind="provided" if observed_at_ms is not None else None,
            refreshed_at_ms=None,
            fields_present={"convert_slots": True},
            body_sha256=hashlib.sha256(json.dumps(slots, sort_keys=True).encode()).hexdigest(),
        )
        await self.set_mysekai_catalog_state(
            server=server,
            game_user_id=game_user_id,
            music_records=None,
            blueprints=None,
            convert_slots=slots,
            observation_id=observation_id,
            source_version_ms=observed_at_ms,
            track_convert_slots=True,
            quiet_past=quiet_past,
        )

    async def _record_mysekai_convert_slots(
        self,
        connection,
        game_user_id: str,
        slots: list,
        *,
        server: str,
        quiet_past: bool,
        observed_at_ms: int | None,
    ) -> None:
        now_ms = int(time.time() * 1000)
        slot_ids = []
        for slot in slots:
            start_at = int(slot["convertStartAt"])
            finish_at = start_at + int(slot["convertCount"]) * int(slot["onceConvertMinutes"]) * 60_000
            item_id = int(slot["mysekaiConvertItemId"])
            slot_id = int(slot["slotId"])
            slot_ids.append(slot_id)
            outcome_count = len(slot.get("userMysekaiConvertObtainResources") or [])
            notified = 1 if quiet_past and finish_at <= now_ms else 0
            batch_id = _convert_batch_id(server, game_user_id, slot_id, start_at)
            await connection.execute(
                """
                INSERT INTO mysekai_convert_batches(
                    batch_id, server, game_user_id, slot_id,
                    batch_start_at_ms, observed_at_ms, finish_at_ms,
                    batch_source, slot_payload, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'convert_start_at', ?, ?)
                ON CONFLICT(batch_id) DO UPDATE SET
                    slot_payload = excluded.slot_payload,
                    observed_at_ms = COALESCE(excluded.observed_at_ms, observed_at_ms),
                    finish_at_ms = excluded.finish_at_ms,
                    updated_at = excluded.updated_at
                """,
                (batch_id, server, game_user_id, slot_id, start_at, observed_at_ms,
                 finish_at, json.dumps(slot), utc_now()),
            )
            await connection.execute(
                """
                INSERT INTO mysekai_convert_slots(
                    game_user_id, slot_id, server, batch_id,
                    batch_start_at_ms, observed_at_ms, batch_source, slot_payload,
                    item_id, finish_at_ms, outcome_count, notified, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'convert_start_at', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(server, game_user_id, slot_id) DO UPDATE SET
                    notified = CASE
                        WHEN excluded.batch_start_at_ms > mysekai_convert_slots.batch_start_at_ms
                        THEN excluded.notified ELSE mysekai_convert_slots.notified
                    END,
                    server = excluded.server,
                    batch_id = excluded.batch_id,
                    batch_start_at_ms = excluded.batch_start_at_ms,
                    observed_at_ms = COALESCE(excluded.observed_at_ms, observed_at_ms),
                    batch_source = excluded.batch_source,
                    slot_payload = excluded.slot_payload,
                    item_id = excluded.item_id,
                    finish_at_ms = excluded.finish_at_ms,
                    outcome_count = excluded.outcome_count,
                    updated_at = excluded.updated_at
                """,
                (game_user_id, slot_id, server, batch_id, start_at, observed_at_ms,
                 json.dumps(slot), item_id, finish_at, outcome_count, notified, utc_now()),
            )
        excluded = ""
        parameters: list[object] = [game_user_id, server]
        if slot_ids:
            placeholders = ",".join("?" for _ in slot_ids)
            excluded = f" AND slot_id NOT IN ({placeholders})"
            parameters.extend(slot_ids)
        await connection.execute(
            "DELETE FROM mysekai_convert_slots "
            "WHERE game_user_id = ? AND server = ?" + excluded,
            parameters,
        )

    async def backfill_mysekai_convert_slots(
        self, server: str, game_user_id: str, *, quiet_past: bool = False
    ) -> int:
        """Refill a role's slots from its last capture when it starts watching.

        Subscribing a role, or auto-including one at bind time, must pick up the
        batches already running in that role's ``mysekai_catalog_state``: the
        player may well have uploaded a capture first and opted in afterwards.
        ``quiet_past`` is passed through, so batches finished before the opt-in
        stay silent.
        """
        state = await self.get_mysekai_catalog_state(server, game_user_id)
        slots = (state or {}).get("convert_slots") or []
        if not slots:
            return 0
        await self.record_mysekai_convert_slots(
            game_user_id, slots, server=server, quiet_past=quiet_past
        )
        return len(slots)

    async def due_mysekai_convert_slots(self, now_ms: int) -> list[dict]:
        """Finished slots of subscribed players, oldest finish first."""
        async with self.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT s.game_user_id, s.slot_id, s.server, s.batch_id,
                       s.batch_start_at_ms, s.batch_source, s.item_id,
                       s.finish_at_ms, s.outcome_count, b.qq,
                       (
                         SELECT COUNT(*)
                           FROM mysekai_bindings b2
                          WHERE b2.qq = b.qq
                            AND (
                                 b2.created_at < b.created_at
                                 OR (b2.created_at = b.created_at
                                     AND b2.game_user_id <= b.game_user_id)
                            )
                       ) AS role_index
                  FROM mysekai_convert_slots s
                  JOIN mysekai_bindings b
                    ON b.game_user_id = s.game_user_id AND b.server = s.server
                  JOIN mysekai_convert_watches w
                    ON w.qq = b.qq AND w.game_user_id = b.game_user_id
                 WHERE s.notified = 0 AND s.finish_at_ms <= ?
                 ORDER BY s.finish_at_ms
                """,
                (now_ms,),
            )
            rows = await cursor.fetchall()
        return [
            {
                "game_user_id": row[0],
                "slot_id": row[1],
                "server": row[2],
                "batch_id": row[3],
                "convert_start_at_ms": row[4],
                "batch_source": row[5],
                "item_id": row[6],
                "finish_at_ms": row[7],
                "outcome_count": row[8],
                "qq": row[9],
                # 与群指令的 u1/u2 编号一致，提醒里才说得清是哪个角色。
                "role_label": f"u{int(row[10] or 1)}",
            }
            for row in rows
        ]

    async def get_mysekai_convert_batch_slots(
        self, game_user_id: str, batches: list[dict]
    ) -> list[dict] | None:
        if not batches:
            return []
        batch_ids = [str(batch["batch_id"]) for batch in batches]
        placeholders = ",".join("?" for _ in batch_ids)
        async with self.connect() as connection:
            rows = await (
                await connection.execute(
                    f"""
                    SELECT batch_id, server, slot_id, slot_payload
                      FROM mysekai_convert_batches
                     WHERE game_user_id = ? AND batch_id IN ({placeholders})
                    """,
                    (game_user_id, *batch_ids),
                )
            ).fetchall()
        stored = {str(row["batch_id"]): row for row in rows}
        result: list[dict] = []
        for batch in batches:
            batch_id = str(batch["batch_id"])
            row = stored.get(batch_id)
            if (
                row is None
                or str(row["server"]) != str(batch["server"])
                or int(row["slot_id"]) != int(batch["slot_id"])
                or not row["slot_payload"]
            ):
                return None
            try:
                result.append(json.loads(row["slot_payload"]))
            except (TypeError, json.JSONDecodeError):
                return None
        return result

    async def ack_mysekai_convert_slots(
        self, game_user_id: str, batches: list[dict]
    ) -> dict:
        if not batches:
            return {"acked": [], "expired": []}
        requested = {str(batch["batch_id"]): batch for batch in batches}
        placeholders = ",".join("?" for _ in requested)
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            rows = await (
                await connection.execute(
                    f"""
                    SELECT batch_id, server, slot_id FROM mysekai_convert_slots
                     WHERE game_user_id = ? AND batch_id IN ({placeholders})
                    """,
                    (game_user_id, *requested),
                )
            ).fetchall()
            matched = {
                str(row["batch_id"])
                for row in rows
                if str(row["server"])
                == str(requested[str(row["batch_id"])]["server"])
                and int(row["slot_id"])
                == int(requested[str(row["batch_id"])]["slot_id"])
            }
            if matched:
                matched_placeholders = ",".join("?" for _ in matched)
                await connection.execute(
                    f"""
                    UPDATE mysekai_convert_slots
                       SET notified = 1
                     WHERE game_user_id = ?
                       AND batch_id IN ({matched_placeholders})
                    """,
                    (game_user_id, *matched),
                )
            await connection.commit()
        return {
            "acked": [batch_id for batch_id in requested if batch_id in matched],
            "expired": [batch_id for batch_id in requested if batch_id not in matched],
        }

    async def release_mysekai_water_round(
        self, game_user_id: str, round_key: str
    ) -> None:
        """Release a failed push; only the successful claimant may call this."""
        async with self.connect() as connection:
            await connection.execute(
                "DELETE FROM mysekai_water_rounds WHERE game_user_id = ? AND round_key = ?",
                (game_user_id, round_key),
            )
            await connection.commit()

    async def claim_mysekai_water_round(
        self, game_user_id: str, round_key: str
    ) -> bool:
        """Claim an unseen round without moving a party's progress backwards."""
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            parts = round_key.split(":")
            if len(parts) == 4 and parts[0] == "party" and parts[2] == "progress" and parts[3].isdigit():
                prefix = ":".join(parts[:3]) + ":"
                async with connection.execute(
                    "SELECT round_key FROM mysekai_water_rounds WHERE game_user_id = ? AND round_key LIKE ?",
                    (game_user_id, prefix + "%"),
                ) as previous:
                    rows = await previous.fetchall()
                if any(
                    row[0][len(prefix):].isdigit()
                    and int(row[0][len(prefix):]) >= int(parts[3])
                    for row in rows
                ):
                    return False
            cursor = await connection.execute(
                """
                INSERT OR IGNORE INTO mysekai_water_rounds(
                    game_user_id, round_key, pushed_at
                ) VALUES (?, ?, ?)
                """,
                (game_user_id, round_key, utc_now()),
            )
            await connection.commit()
        return cursor.rowcount > 0

    async def mark_mysekai_water_round_matched(
        self, game_user_id: str, round_key: str
    ) -> None:
        """Remember that this round carried a watched drop."""
        async with self.connect() as connection:
            await connection.execute(
                """
                UPDATE mysekai_water_rounds SET matched = 1
                 WHERE game_user_id = ? AND round_key = ?
                """,
                (game_user_id, round_key),
            )
            await connection.commit()

    async def mysekai_water_round_stats(
        self, game_user_id: str, *, since: str | None = None
    ) -> dict:
        """How many rounds were observed for this account, and how many hit.

        ``since`` is the watch-enable timestamp, so the count answers
        "since I opened the listener", not "since this account ever played".
        """
        clause = " AND pushed_at >= ?" if since else ""
        params = (game_user_id, since) if since else (game_user_id,)
        async with self.connect() as connection:
            async with connection.execute(
                f"""
                SELECT COUNT(*),
                       COALESCE(SUM(matched), 0),
                       MAX(pushed_at)
                  FROM mysekai_water_rounds
                 WHERE game_user_id = ?{clause}
                """,
                params,
            ) as cursor:
                total, matched, latest = await cursor.fetchone()
        return {
            "rounds": int(total or 0),
            "matched_rounds": int(matched or 0),
            "latest_round_at": latest,
        }

    async def set_mysekai_watch_web(self, qq: str) -> None:
        """记下这个 QQ 已经开始用网页看板（群里不再推浇水播报）。"""
        async with self.connect() as connection:
            await connection.execute(
                """
                INSERT INTO mysekai_watch_web(qq, enabled_at)
                VALUES (?, ?)
                ON CONFLICT(qq) DO NOTHING
                """,
                (qq, utc_now()),
            )
            await connection.commit()

    async def clear_mysekai_watch_web(self, qq: str | None = None) -> None:
        async with self.connect() as connection:
            if qq is None:
                await connection.execute("DELETE FROM mysekai_watch_web")
            else:
                await connection.execute(
                    "DELETE FROM mysekai_watch_web WHERE qq = ?", (qq,)
                )
            await connection.commit()

    async def is_mysekai_watch_web(self, qq: str) -> bool:
        async with self.connect() as connection:
            async with connection.execute(
                "SELECT 1 FROM mysekai_watch_web WHERE qq = ?", (qq,)
            ) as cursor:
                return await cursor.fetchone() is not None

    #: 心跳（每 15 秒一次）超过这么久没刷新，就认为页面已经关了。
    #: 30 秒 = 容忍丢一次心跳；再短会把网络抖动误判成关闭。
    WATCH_PRESENCE_SECONDS = 30

    async def touch_mysekai_watch_presence(self, qq: str) -> None:
        async with self.connect() as connection:
            await connection.execute(
                """
                INSERT INTO mysekai_watch_presence(qq, last_seen_at)
                VALUES (?, ?)
                ON CONFLICT(qq) DO UPDATE SET last_seen_at = excluded.last_seen_at
                """,
                (qq, utc_now()),
            )
            await connection.commit()

    async def is_mysekai_watch_presence_fresh(
        self, qq: str, seconds: int | None = None
    ) -> bool:
        limit = self.WATCH_PRESENCE_SECONDS if seconds is None else int(seconds)
        async with self.connect() as connection:
            async with connection.execute(
                "SELECT last_seen_at FROM mysekai_watch_presence WHERE qq = ?",
                (qq,),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return False
        try:
            seen = datetime.fromisoformat(
                str(row["last_seen_at"]).replace("Z", "+00:00")
            )
        except ValueError:
            return False
        return (datetime.now(UTC) - seen).total_seconds() <= limit

    async def clear_mysekai_watch_presence(self, qq: str | None = None) -> None:
        async with self.connect() as connection:
            if qq is None:
                await connection.execute("DELETE FROM mysekai_watch_presence")
            else:
                await connection.execute(
                    "DELETE FROM mysekai_watch_presence WHERE qq = ?", (qq,)
                )
            await connection.commit()

    async def add_mysekai_watch_event(
        self,
        *,
        qq: str,
        game_user_id: str,
        round_key: str,
        kind: str,
        targets: list | None = None,
        image_path: str | None = None,
        rounds: int = 0,
    ) -> int:
        """记一条浇水检查事件，供实时看板回放。"""
        async with self.connect() as connection:
            cursor = await connection.execute(
                """
                INSERT INTO mysekai_watch_events(
                    qq, game_user_id, round_key, kind, targets_json, image_path,
                    rounds, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    qq,
                    game_user_id,
                    round_key,
                    kind,
                    json.dumps(targets or [], ensure_ascii=False),
                    image_path,
                    int(rounds),
                    utc_now(),
                ),
            )
            await connection.commit()
            event_id = int(cursor.lastrowid or 0)
            await cursor.close()
        return event_id

    async def prune_mysekai_watch_images(
        self, qq: str, keep: int = 3
    ) -> list[str]:
        """每个 QQ 只保留最近 ``keep`` 张稀有图，返回需要删除的文件名。

        事件本身保留（文字还在），只是把旧图的 ``image_path`` 清空。
        """
        async with self.connect() as connection:
            async with connection.execute(
                """
                SELECT id, image_path
                  FROM mysekai_watch_events
                 WHERE qq = ? AND image_path IS NOT NULL
                 ORDER BY id DESC
                """,
                (qq,),
            ) as cursor:
                rows = await cursor.fetchall()
            stale = rows[max(0, int(keep)):]
            if not stale:
                return []
            await connection.executemany(
                "UPDATE mysekai_watch_events SET image_path = NULL WHERE id = ?",
                [(row["id"],) for row in stale],
            )
            await connection.commit()
        return [row["image_path"] for row in stale if row["image_path"]]

    async def get_mysekai_watch_event(self, event_id: int) -> dict | None:
        async with self.connect() as connection:
            async with connection.execute(
                """
                SELECT id, qq, game_user_id, round_key, kind, targets_json,
                       image_path, rounds, created_at
                  FROM mysekai_watch_events
                 WHERE id = ?
                """,
                (int(event_id),),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        try:
            targets = json.loads(row["targets_json"] or "[]")
        except ValueError:
            targets = []
        return {
            "id": row["id"],
            "qq": row["qq"],
            "game_user_id": row["game_user_id"],
            "round_key": row["round_key"],
            "kind": row["kind"],
            "targets": targets,
            "image_path": row["image_path"],
            "rounds": row["rounds"],
            "created_at": row["created_at"],
        }

    async def latest_mysekai_watch_event_id(self, qq: str) -> int:
        """This QQ's newest watch-event id (0 when it has no events yet)."""
        async with self.connect() as connection:
            async with connection.execute(
                "SELECT COALESCE(MAX(id), 0) FROM mysekai_watch_events WHERE qq = ?",
                (qq,),
            ) as cursor:
                row = await cursor.fetchone()
        return int(row[0] or 0) if row else 0

    async def list_mysekai_watch_events(
        self, qq: str, *, after_id: int = 0, limit: int = 50
    ) -> list[dict]:
        async with self.connect() as connection:
            async with connection.execute(
                """
                SELECT id, qq, game_user_id, round_key, kind, targets_json,
                       image_path, rounds, created_at
                  FROM mysekai_watch_events
                 WHERE qq = ? AND id > ?
                 ORDER BY id ASC
                 LIMIT ?
                """,
                (qq, int(after_id), int(limit)),
            ) as cursor:
                rows = await cursor.fetchall()
        out = []
        for row in rows:
            try:
                targets = json.loads(row["targets_json"] or "[]")
            except ValueError:
                targets = []
            out.append(
                {
                    "id": row["id"],
                    "qq": row["qq"],
                    "game_user_id": row["game_user_id"],
                    "round_key": row["round_key"],
                    "kind": row["kind"],
                    "targets": targets,
                    "image_path": row["image_path"],
                    "rounds": row["rounds"],
                    "created_at": row["created_at"],
                }
            )
        return out

    async def set_mysekai_catalog_state(
        self,
        *,
        server: str,
        game_user_id: str,
        music_records: list | None,
        blueprints: list | None,
        fixtures: list | None = None,
        convert_slots: list | None = None,
        convert_histories: list | None = None,
        mysekai_rank: int | None = None,
        refreshed_at_ms: int | None = None,
        observation_id: str | None = None,
        source_version_ms: int | None = None,
        track_convert_slots: bool = False,
        quiet_past: bool = False,
    ) -> dict[str, str]:
        """Keep the id rows from the account's most recent capture.

        ``None`` and ``[]`` mean different things here: ``None`` is "this capture
        did not refresh the resource", ``[]`` is "refreshed, and the player owns
        none". The renderer greys tiles only in the second case.
        """
        values = {
            "music_records": music_records,
            "blueprints": blueprints,
            "fixtures": fixtures,
            "convert_slots": convert_slots,
            "convert_histories": convert_histories,
            "mysekai_rank": mysekai_rank,
            "refreshed_at_ms": refreshed_at_ms,
        }
        statuses: dict[str, str] = {}
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            older_batch = False
            can_order_unknown = False
            if convert_slots is not None:
                stored = await (
                    await connection.execute(
                        "SELECT convert_slots FROM mysekai_catalog_state "
                        "WHERE server = ? AND game_user_id = ?",
                        (server, game_user_id),
                    )
                ).fetchone()
                if stored is not None and stored["convert_slots"]:
                    older_batch, can_order_unknown = _convert_batch_order(
                        json.loads(stored["convert_slots"]), convert_slots
                    )
            if observation_id is not None:
                for scope, value in tuple(values.items()):
                    if value is None:
                        continue
                    encoded = json.dumps(
                        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    )
                    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                    previous = await (
                        await connection.execute(
                            "SELECT source_version_ms, content_sha256 "
                            "FROM mysekai_state_versions "
                            "WHERE server = ? AND game_user_id = ? AND state_scope = ?",
                            (server, game_user_id, scope),
                        )
                    ).fetchone()
                    status = "accepted"
                    if previous is not None:
                        previous_version = previous["source_version_ms"]
                        previous_digest = str(previous["content_sha256"])
                        if source_version_ms is None:
                            status = (
                                "idempotent"
                                if digest == previous_digest
                                else "unknown_rejected"
                            )
                            if (
                                status == "unknown_rejected"
                                and previous_version is None
                                and scope == "convert_slots"
                                and can_order_unknown
                            ):
                                status = "accepted"
                        elif previous_version is not None and source_version_ms < int(previous_version):
                            status = "older_rejected"
                        elif previous_version is not None and source_version_ms == int(previous_version):
                            status = (
                                "idempotent"
                                if digest == previous_digest
                                else "conflict_rejected"
                            )
                    if scope == "convert_slots" and older_batch:
                        status = "older_batch_rejected"
                    statuses[scope] = status
                    await self._record_observation_result(
                        connection,
                        observation_id=observation_id,
                        state_scope=scope,
                        status=status,
                        content_sha256=digest,
                    )
                    if status.endswith("rejected"):
                        values[scope] = None
                        continue
                    if status == "idempotent":
                        values[scope] = None
                        continue
                    await connection.execute(
                        """
                        INSERT INTO mysekai_state_versions(
                            server, game_user_id, state_scope, source_version_ms,
                            observation_id, content_sha256, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(server, game_user_id, state_scope) DO UPDATE SET
                            source_version_ms = excluded.source_version_ms,
                            observation_id = excluded.observation_id,
                            content_sha256 = excluded.content_sha256,
                            updated_at = excluded.updated_at
                        """,
                        (
                            server,
                            game_user_id,
                            scope,
                            source_version_ms,
                            observation_id,
                            digest,
                            utc_now(),
                        ),
                    )
            if (
                track_convert_slots
                and convert_slots is not None
                and statuses.get("convert_slots", "accepted") in {"accepted", "idempotent"}
            ):
                await self._record_mysekai_convert_slots(
                    connection,
                    game_user_id,
                    convert_slots,
                    server=server,
                    quiet_past=quiet_past,
                    observed_at_ms=source_version_ms,
                )
            if observation_id is not None and not any(
                value is not None for value in values.values()
            ):
                await connection.commit()
                return statuses
            await connection.execute(
                """
                INSERT INTO mysekai_catalog_state(
                    server, game_user_id, music_records, blueprints, fixtures,
                    convert_slots, convert_histories,
                    mysekai_rank, refreshed_at_ms, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(server, game_user_id) DO UPDATE SET
                    -- 抓包只带变化的子表；NULL 表示「这次没刷新」，必须保留旧值。
                    -- 空列表是「刷新了、一个都没有」，会正常覆盖。
                    music_records=COALESCE(excluded.music_records, music_records),
                    blueprints=COALESCE(excluded.blueprints, blueprints),
                    fixtures=COALESCE(excluded.fixtures, fixtures),
                    convert_slots=COALESCE(excluded.convert_slots, convert_slots),
                    convert_histories=COALESCE(
                        excluded.convert_histories, convert_histories
                    ),
                    mysekai_rank=COALESCE(excluded.mysekai_rank, mysekai_rank),
                    refreshed_at_ms=COALESCE(
                        excluded.refreshed_at_ms, refreshed_at_ms
                    ),
                    updated_at=excluded.updated_at
                """,
                (
                    server,
                    game_user_id,
                    None if values["music_records"] is None else json.dumps(values["music_records"]),
                    None if values["blueprints"] is None else json.dumps(values["blueprints"]),
                    None if values["fixtures"] is None else json.dumps(values["fixtures"]),
                    None if values["convert_slots"] is None else json.dumps(values["convert_slots"]),
                    None if values["convert_histories"] is None else json.dumps(values["convert_histories"]),
                    values["mysekai_rank"],
                    values["refreshed_at_ms"],
                    utc_now(),
                ),
            )
            await connection.commit()
        return statuses

    async def record_mysekai_observation(
        self,
        *,
        observation_id: str,
        server: str,
        game_user_id: str,
        event_kind: str,
        source_observed_at_ms: int | None,
        source_time_kind: str | None,
        refreshed_at_ms: int | None,
        fields_present: dict,
        body_sha256: str,
        source_time_raw: object = None,
    ) -> None:
        async with self.connect() as connection:
            await connection.execute(
                """
                INSERT INTO mysekai_observations(
                    observation_id, server, game_user_id, event_kind,
                    source_observed_at_ms, source_time_kind, source_time_raw, refreshed_at_ms,
                    fields_present, body_sha256, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    observation_id,
                    server,
                    game_user_id,
                    event_kind,
                    source_observed_at_ms,
                    source_time_kind,
                    None if source_time_raw is None else json.dumps(source_time_raw),
                    refreshed_at_ms,
                    json.dumps(fields_present, sort_keys=True),
                    body_sha256,
                    utc_now(),
                ),
            )
            await self._prune_mysekai_history(connection, datetime.now(UTC))
            await connection.commit()

    async def _record_observation_result(
        self,
        connection,
        *,
        observation_id: str,
        state_scope: str,
        status: str,
        content_sha256: str,
    ) -> None:
        await connection.execute(
            """
            INSERT OR REPLACE INTO mysekai_observation_results(
                observation_id, state_scope, status, content_sha256, decided_at
            )
            SELECT ?, ?, ?, ?, ?
             WHERE EXISTS(
                   SELECT 1 FROM mysekai_observations WHERE observation_id = ?
             )
            """,
            (
                observation_id,
                state_scope,
                status,
                content_sha256,
                utc_now(),
                observation_id,
            ),
        )

    async def _prune_mysekai_history(self, connection, now: datetime) -> dict[str, int]:
        observation_cutoff = (
            now - timedelta(days=OBSERVATION_RETENTION_DAYS)
        ).isoformat().replace("+00:00", "Z")
        batch_cutoff = (
            now - timedelta(days=CONVERT_BATCH_RETENTION_DAYS)
        ).isoformat().replace("+00:00", "Z")
        batches = await connection.execute(
            """
            DELETE FROM mysekai_convert_batches
             WHERE updated_at < ?
               AND NOT EXISTS(
                   SELECT 1 FROM mysekai_convert_slots current
                    WHERE current.batch_id = mysekai_convert_batches.batch_id
               )
            """,
            (batch_cutoff,),
        )
        observations = await connection.execute(
            """
            DELETE FROM mysekai_observations
             WHERE received_at < ?
               AND NOT EXISTS(
                   SELECT 1 FROM mysekai_state_versions current
                    WHERE current.observation_id = mysekai_observations.observation_id
               )
               AND NOT EXISTS(
                   SELECT 1 FROM mysekai_birthday_state birthday
                    WHERE birthday.observation_id = mysekai_observations.observation_id
               )
            """,
            (observation_cutoff,),
        )
        return {
            "observations": observations.rowcount,
            "convert_batches": batches.rowcount,
        }

    async def prune_mysekai_history(self, now: datetime | None = None) -> dict[str, int]:
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            result = await self._prune_mysekai_history(
                connection, now or datetime.now(UTC)
            )
            await connection.commit()
        return result

    async def get_mysekai_catalog_state(
        self, server: str, game_user_id: str
    ) -> dict | None:
        async with self.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT music_records, blueprints, fixtures,
                       convert_slots, convert_histories,
                       mysekai_rank, refreshed_at_ms, updated_at,
                       suite_uploaded_at_ms, mysekai_uploaded_at_ms, game_rank
                FROM mysekai_catalog_state
                WHERE server = ? AND game_user_id = ?
                """,
                (server, game_user_id),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "music_records": None if row[0] is None else json.loads(row[0]),
            "blueprints": None if row[1] is None else json.loads(row[1]),
            "fixtures": None if row[2] is None else json.loads(row[2]),
            "convert_slots": None if row[3] is None else json.loads(row[3]),
            "convert_histories": None if row[4] is None else json.loads(row[4]),
            "mysekai_rank": row[5],
            "refreshed_at_ms": row[6],
            "updated_at": row[7],
            "suite_uploaded_at_ms": row[8],
            "mysekai_uploaded_at_ms": row[9],
            "game_rank": row[10],
        }

    async def set_mysekai_birthday_state(
        self,
        *,
        server: str,
        game_user_id: str,
        party_id: int,
        character_id: int,
        obtained: int,
        dropped: int,
        total_point: int,
        captured_at_ms: int | None,
        captured_at_source: str | None = "provided",
        observation_id: str | None = None,
    ) -> str:
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            previous = await (
                await connection.execute(
                    """
                    SELECT party_id, character_id, obtained, dropped,
                           total_point, captured_at_ms, captured_at_source
                      FROM mysekai_birthday_state
                     WHERE server = ? AND game_user_id = ? AND party_id = ?
                    """,
                    (server, game_user_id, party_id),
                )
            ).fetchone()
            incoming = (party_id, character_id, obtained, dropped, total_point)
            encoded = json.dumps(incoming, separators=(",", ":"))
            digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            if previous is not None:
                stored = tuple(previous[index] for index in range(5))
                previous_version = (
                    previous["captured_at_ms"]
                    if previous["captured_at_source"] is not None
                    else None
                )
                incoming_version = (
                    captured_at_ms if captured_at_source is not None else None
                )
                if incoming_version is None:
                    status = "idempotent" if incoming == stored else "unknown_rejected"
                elif previous_version is not None and incoming_version < int(previous_version):
                    status = "older_rejected"
                elif previous_version is not None and incoming_version == int(previous_version):
                    status = (
                        "idempotent" if incoming == stored else "conflict_rejected"
                    )
                else:
                    status = "accepted"
                if status != "accepted":
                    if observation_id is not None:
                        await self._record_observation_result(
                            connection,
                            observation_id=observation_id,
                            state_scope=f"birthday:{party_id}",
                            status=status,
                            content_sha256=digest,
                        )
                    await connection.commit()
                    return status
            await connection.execute(
                """
                INSERT INTO mysekai_birthday_state(
                    server, game_user_id, party_id, character_id,
                    obtained, dropped, total_point, captured_at_ms,
                    captured_at_source, observation_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(server, game_user_id, party_id) DO UPDATE SET
                    character_id=excluded.character_id,
                    obtained=excluded.obtained,
                    dropped=excluded.dropped,
                    total_point=excluded.total_point,
                    captured_at_ms=excluded.captured_at_ms,
                    captured_at_source=excluded.captured_at_source,
                    observation_id=excluded.observation_id,
                    updated_at=excluded.updated_at
                """,
                (
                    server,
                    game_user_id,
                    party_id,
                    character_id,
                    obtained,
                    dropped,
                    total_point,
                    captured_at_ms,
                    captured_at_source,
                    observation_id,
                    utc_now(),
                ),
            )
            if observation_id is not None:
                await self._record_observation_result(
                    connection,
                    observation_id=observation_id,
                    state_scope=f"birthday:{party_id}",
                    status="accepted",
                    content_sha256=digest,
                )
            await connection.commit()
        return "accepted"

    async def get_mysekai_birthday_state(
        self, server: str, game_user_id: str, party_id: int | None = None
    ) -> dict | None:
        states = await self.list_mysekai_birthday_states(server, game_user_id)
        if party_id is not None:
            return next(
                (state for state in states if state["party_id"] == party_id), None
            )
        return states[0] if states else None

    async def list_mysekai_birthday_states(
        self, server: str, game_user_id: str
    ) -> list[dict]:
        async with self.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT party_id, character_id, obtained, dropped,
                       total_point, captured_at_ms, captured_at_source,
                       observation_id, updated_at
                FROM mysekai_birthday_state
                WHERE server = ? AND game_user_id = ?
                ORDER BY updated_at DESC, party_id
                """,
                (server, game_user_id),
            )
            rows = await cursor.fetchall()
        return [
            {
                "party_id": row[0],
                "character_id": row[1],
                "obtained": row[2],
                "dropped": row[3],
                "total_point": row[4],
                "captured_at_ms": row[5],
                "captured_at_source": row[6],
                "observation_id": row[7],
                "updated_at": row[8],
            }
            for row in rows
        ]

    async def set_mysekai_game_rank(
        self, server: str, game_user_id: str, rank: int
    ) -> None:
        """Cache the account's game level.

        The capture carries only the 烤森 level, so this is the one value that
        has to come from Haruki. Cached here so the cards do not pay an extra
        request on every command.
        """
        async with self.connect() as connection:
            await connection.execute(
                """
                INSERT INTO mysekai_catalog_state(
                    server, game_user_id, game_rank, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(server, game_user_id) DO UPDATE SET
                    game_rank = excluded.game_rank
                """,
                (server, game_user_id, rank, utc_now()),
            )
            await connection.commit()

    async def record_mysekai_upload(
        self,
        *,
        upload_id: str,
        qq: str,
        server: str,
        game_user_id: str,
        body_sha256: str,
        sites: int,
        points: int,
        drops: int,
        push_status: str,
    ) -> None:
        async with self.connect() as connection:
            await connection.execute(
                """
                INSERT INTO mysekai_uploads(
                    id, qq, server, game_user_id, body_sha256,
                    sites, points, drops, push_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    upload_id,
                    qq,
                    server,
                    game_user_id,
                    body_sha256,
                    sites,
                    points,
                    drops,
                    push_status,
                    utc_now(),
                ),
            )
            await connection.commit()

    async def update_mysekai_upload_push_status(
        self, upload_id: str, push_status: str
    ) -> None:
        async with self.connect() as connection:
            await connection.execute(
                "UPDATE mysekai_uploads SET push_status = ? WHERE id = ?",
                (push_status, upload_id),
            )
            await connection.commit()

    async def clear_history(self, visitor_id: str) -> None:
        async with self.connect() as connection:
            await connection.execute("BEGIN IMMEDIATE")
            try:
                await connection.execute("DELETE FROM draw_batches WHERE visitor_id = ?", (visitor_id,))
                await connection.commit()
            except Exception:
                await connection.rollback()
                raise
