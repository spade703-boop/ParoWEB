"""从可信离线回放补建历史分类索引。默认只校验，永不调用投递接口。"""

import argparse
import hashlib
import json
import re
import sqlite3
from pathlib import Path

from app.config import Settings
from app.services.pjsk_intel import INDEX_INSERT, _counts, index_rows


def _verified_wish_fix(report, missing, existing):
    """6.4.1.17 单期纠错。只允许将自选清单的十个展示位从查询索引中移出。"""
    if (
        report["data_version"] != "6.4.1.17"
        or report["from_sha"] != "7ac5c8a49a3e23b45ac1197b5d2dd1f0661bf9f1"
        or report["to_sha"] != "789df2a0dae2208f6b60832a3d74ee6712f03dd5"
    ):
        return False
    showcase = {875, 1176, 1122, 829, 1208, 939, 719, 1016, 1050, 903}
    if missing != {("card", f"card:{cid}") for cid in showcase}:
        return False
    for kind, key, change, payload in existing:
        if (kind, key) not in missing:
            continue
        sources = [line for line in json.loads(payload).get("details", []) if line.startswith("精选于 ")]
        if change != "featured" or sources != ["精选于 自选清单招募"]:
            return False
    pools = {o["entity_id"]: o for o in report["objects"] if o["entity_type"] == "gacha"}
    lines = pools.get("gacha:912", {}).get("details", [])
    if not all(any(line.startswith(prefix) for line in lines) for prefix in ("自选：", "起始：", "截至：")):
        return False
    cards = {(o["entity_id"], o["change_type"]) for o in report["objects"] if o["entity_type"] == "card"}
    return cards == {(f"card:{cid}", "featured") for cid in (1344, 1132, 883, 605, 390)}


def _rank_supplement(item):
    """仅识别 6.4.1.17 快照中 20 个等级礼包的历史补图，不能按限购次数清理。"""
    if not (
        item.get("entity_type") == "billing_pack" and item.get("change_type") == "updated"
        and item.get("summary") == "补图" and item.get("starts_at") == 1188500979000
        and item.get("ends_at") == 4097145599000
    ):
        return False
    match = re.fullmatch(r"billing_item:(600[34][0-9])", item.get("entity_id", ""))
    if not match:
        return False
    offset = int(match[1]) - 60030
    rank = (5, 10, 15, 20, 30, 40, 50, 60, 70, 80)[offset // 2]
    title = f"{rank}级{'付费' if offset % 2 else '免费'}礼包"
    texture = 6100 + {4: 2, 6: 2, 11: 9}.get(offset, offset)
    return item.get("title") == title and any(
        a.get("kind") == "billing_product" and a.get("name") == f"shop_{texture}"
        for a in item.get("assets", [])
    )


def _repair_rank_index(db, current, report, rows):
    # 补图会向已建立的索引追加实体，即使回放摘要相同，现有内容也可能更多。
    if (report["data_version"] != "6.4.1.17"
            or report["to_sha"] != "789df2a0dae2208f6b60832a3d74ee6712f03dd5"):
        return None
    expected = {row[1:3] for row in rows}
    items = [json.loads(row[0]) for row in db.execute(
        "SELECT payload FROM pjsk_intel_entities WHERE report_id=? ORDER BY rowid", (current,)
    )]
    keep, removed = [], []
    for item in items:
        key = (item["entity_type"], item["entity_id"])
        if key not in expected and _rank_supplement(item):
            removed.append(key[1])
        else:
            keep.append(item)
    if not removed:
        return None
    if not expected.issubset({(o["entity_type"], o["entity_id"]) for o in keep}):
        raise ValueError("当前索引缺少回放条目，停止等级礼包修正")
    from intel.render.overview import indexed_report

    # 复制到新索引，保留原索引、其他后到配图、原报告和群回执。
    clean = dict(report, objects=[o for o in keep if o["entity_type"] != "correction"],
                 corrections=[o for o in keep if o["entity_type"] == "correction"],
                 summary=indexed_report(report["data_version"], 0, keep).summary)
    digest = hashlib.sha256((current + json.dumps(keep, sort_keys=True)).encode()).hexdigest()
    revision = rows[0][0] + ":rank-" + digest
    return clean, list(index_rows(revision, clean)), removed


def _read(path: Path, region="sc"):
    report = json.loads(path.read_text(encoding="utf-8"))
    canonical = json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if (
        path.name != digest + ".report.json"
        or report.get("schema") != "intel-report-v1"
        or report.get("source") != f"master:{region}"
        or report.get("region") != region
        or not re.fullmatch(r"\d+(?:\.\d+){2,4}", report.get("data_version") or "")
        or not all(re.fullmatch("[a-f0-9]{40}", report.get(k) or "") for k in ("from_sha", "to_sha"))
    ):
        raise ValueError(f"{path.name} 不是指定区服的完整回放报告或摘要不匹配")
    rows = list(index_rows("history:" + digest, report))
    if not rows or len(set(row[1:3] for row in rows)) != len(rows):
        raise ValueError(f"{path.name} 内容为空或存在重复条目")
    return report, rows


def reindex(
    database: Path, directory: Path, *, apply: bool = False, refresh_version: str | None = None,
    require_latest_delivered: bool = False, region: str = "sc",
) -> list[str]:
    if region not in ("sc", "jp"):
        raise ValueError("未知区服")
    if require_latest_delivered and not refresh_version:
        raise ValueError("校验最新回执需要指定单期版本")
    files = sorted(directory.glob("*.report.json"))
    if not files:
        raise ValueError("目录中没有 *.report.json 文件")
    if refresh_version is not None and len(files) != 1:
        raise ValueError("刷新已发布版本时目录中只能有一份回放报告")
    mode = "rw" if apply else "ro"
    db = sqlite3.connect(database.resolve().as_uri() + "?mode=" + mode, uri=True)
    results = []
    try:
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        for path in files:
            report, rows = _read(path, region)
            version = report["data_version"]
            if refresh_version is not None and refresh_version != version:
                raise ValueError("指定版本与回放报告不符")
            matches = db.execute(
                "SELECT r.report_id, h.revision_id FROM pjsk_intel_reports r "
                "LEFT JOIN pjsk_intel_query_revisions h ON h.report_id=r.report_id "
                "WHERE r.source=? AND json_extract(r.public_json,'$.from_sha')=? "
                "AND json_extract(r.public_json,'$.to_sha')=? "
                "AND COALESCE(json_extract(r.public_json,'$.data_version'),'')=?",
                (f"master:{region}", report["from_sha"], report["to_sha"], refresh_version or ""),
            ).fetchall()
            if len(matches) != 1:
                if require_latest_delivered:
                    raise ValueError("未唯一匹配已发布的正式报告，未写入索引")
                results.append(f"{version} 跳过，未唯一匹配旧报告")
                continue
            original, current = matches[0]
            if require_latest_delivered:
                latest = db.execute(
                    "SELECT report_id FROM pjsk_intel_reports WHERE source=? "
                    "ORDER BY created_at DESC,rowid DESC LIMIT 1", (f"master:{region}",)
                ).fetchone()
                delivery_sql = "SELECT * FROM pjsk_intel_deliveries WHERE report_id=? ORDER BY target"
                deliveries = db.execute(delivery_sql, (original,)).fetchall()
                done = db.execute(
                    "SELECT count(*) FROM pjsk_intel_deliveries WHERE report_id=? "
                    "AND status='delivered' AND coalesce(message_id,'')<>''", (original,)
                ).fetchone()[0]
                if latest != (original,) or not deliveries or done != len(deliveries):
                    raise ValueError("目标不是最新正式报告或缺少已投递回执，未写入索引")
                results.append(f"{version} 已核对最新报告及群投递回执")
            revision = rows[0][0]
            if current == revision or (current and current.startswith(revision + ":rank-")):
                repair = _repair_rank_index(db, current, report, rows) if require_latest_delivered and region == "sc" else None
                if not repair:
                    results.append(f"{version} 已建立索引")
                    continue
                report, rows, removed = repair
                revision = rows[0][0]
                results.append(f"{version} 仅从新索引排除 {len(removed)} 个等级礼包补图：{', '.join(removed)}")
            elif refresh_version:
                existing = db.execute(
                    "SELECT entity_type, entity_id, change_type, payload FROM pjsk_intel_entities WHERE report_id=?",
                    (current or original,),
                ).fetchall()
                missing = {row[:2] for row in existing} - {row[1:3] for row in rows}
                if missing and not (region == "sc" and require_latest_delivered and _verified_wish_fix(report, missing, existing)):
                    raise ValueError(f"{version} 回放缺少已有条目，已停止刷新")
                if missing:
                    results.append(f"{version} 已核对自选池 10 个展示位与生日池 5 张精选，原报告保留")
            if apply:
                db.executemany(INDEX_INSERT, rows)
                db.execute(
                    "INSERT INTO pjsk_intel_query_revisions VALUES(?,?,?,?,?) "
                    "ON CONFLICT(report_id) DO UPDATE SET revision_id=excluded.revision_id, "
                    "data_version=excluded.data_version, summary=excluded.summary, counts=excluded.counts",
                    (original, revision, version, report["summary"], json.dumps(_counts(report))),
                )
            if require_latest_delivered and db.execute(delivery_sql, (original,)).fetchall() != deliveries:
                raise RuntimeError("投递记录变化，回滚本次刷新")
            results.append(f"{version} {'已索引' if apply else '可索引'} {len(rows)} 项（含修正）")
        db.commit()
        return results
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="离线回放的 reports 目录")
    parser.add_argument("--region", choices=("sc", "jp"), default="sc")
    parser.add_argument("--apply", action="store_true", help="写入独立查询索引，保留原始报告与投递记录")
    parser.add_argument("--refresh-version", help="仅刷新同版本、同起止提交的一份已发布报告的查询索引")
    parser.add_argument("--require-latest-delivered", action="store_true", help="仅刷新已收到群消息回执的最新一期")
    args = parser.parse_args()
    print(*reindex(Settings.from_env().database_path, args.directory,
                   apply=args.apply, region=args.region, refresh_version=args.refresh_version,
                   require_latest_delivered=args.require_latest_delivered), sep="\n")
