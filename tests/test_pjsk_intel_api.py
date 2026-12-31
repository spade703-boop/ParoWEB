"""pjsk-intel：入库幂等、鉴权、report_id 校验和图片端点（§13、§12）。"""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.main import create_app

from test_mysekai import TINY_PNG, _mock_transport, _settings

INGEST_TOKEN = "intel-ingest-token"
BOT_TOKEN = "intel-bot-token"


def _intel_settings(tmp_path: Path) -> Settings:
    base = _settings(tmp_path)
    return replace(
        base,
        pjsk_intel_ingest_token=INGEST_TOKEN,
        pjsk_intel_bot_token=BOT_TOKEN,
        pjsk_intel_push_url="",
        pjsk_intel_push_token="",
        pjsk_intel_image_dir=tmp_path / "intel-images",
        pjsk_intel_image_ttl_days=7,
        pjsk_intel_target_group="default",
    )


def _report(source: str = "master:sc", to_sha: str = "b" * 40) -> dict:
    return {
        "schema": "intel-report-v1",
        "source": source,
        "region": "sc",
        "from_sha": "a" * 40,
        "to_sha": to_sha,
        "detected_at": 1735689600000,
        "generated_at": 1735689700000,
        "title": "国服 Master 更新",
        "summary": "1 项更新",
        "objects": [
            {
                "entity_type": "music",
                "entity_id": "music:900",
                "change_type": "added",
                "title": "新歌",
                "starts_at": 0,
                "ends_at": 0,
                "summary": "新歌曲",
                "details": ["开放时间：…"],
                "assets": [
                    {"kind": "music_jacket", "name": "jacket_s_900", "hash": "x" * 64, "missing": False}
                ],
                "completeness": 1.0,
            }
        ],
        "corrections": [],
        "unclassified_count": 0,
        "excluded_count": 0,
    }


def _rid(report: dict) -> str:
    canonical = json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@asynccontextmanager
async def _app(tmp_path: Path):
    app = create_app(_intel_settings(tmp_path))
    app.state.services.mysekai.transport = _mock_transport()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", timeout=30
        ) as client:
            yield client


def _ingest_body(report: dict, image: bytes | None = TINY_PNG) -> dict:
    return {
        "report_id": _rid(report),
        "run_id": "run-1",
        "report": report,
        "audit": {"diff_summary": {"musics.json": {"added": 1}}},
        "image_png_base64": base64.b64encode(image).decode("ascii") if image else "",
    }


async def test_topics_without_png_and_duplicate_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("PARO_PJSK_INTEL_FONT_DIR", str(tmp_path / "no-fonts"))
    url = "/internal/v1/pjsk-intel"
    bot = {"Authorization": "Bearer " + BOT_TOKEN}
    worker = {"Authorization": "Bearer " + INGEST_TOKEN}
    async with _app(tmp_path) as client:
        async def submit(report):
            body = _ingest_body(report)
            body["image_png_base64"] = None
            response = await client.post(url + "/ingest", json=body, headers=worker)
            assert response.status_code == 200, response.text
            return response.json()

        r = dict(_report(), data_version="6.4.1.12")
        r["objects"] = [dict(r["objects"][0], entity_id=f"music:{i}") for i in range(5)]
        first = await submit(r)
        retry = await submit(dict(r, generated_at=r["generated_at"] + 1))
        assert retry["duplicate"] and retry["report_id"] == first["report_id"]
        newer = dict(_report(to_sha="c"*40), data_version="6.4.1.16")
        newer["objects"] = [
            dict(r["objects"][0], entity_type="card", entity_id=key, change_type=change)
            for key, change in (("card:1", "featured"), ("preview:card:b", "added"), ("card:3", "added"))
        ]
        await submit(newer)
        await submit(_report(source="preview:sc", to_sha="asset:29"))
        await submit(_report(source="master:sc-replay", to_sha="e"*40))
        assert (await client.get(url + "/source-state", headers=bot)).status_code == 200
        assert (await client.get(url + "/latest", headers=bot)).json()["has_image"] is False
        topic = url + "/details?category="
        assert (await client.get(topic+"music")).status_code == 403
        current = (await client.get(topic+"music", headers=bot)).json()
        assert current["items"] == [] and current["version"] == "6.4.1.16"
        assert current["previous_version"] == "6.4.1.12"
        preview = (await client.get(topic+"music&version=预告", headers=bot)).json()
        assert preview["total"] == 1 and preview["source"] == "preview:sc"
        all_music = (await client.get(topic+"music&version=6.4.1.12", headers=bot)).json()
        assert all_music["page"] is None and len(all_music["items"]) == 5
        page = (await client.get(topic+"music&version=6.4.1.12&page=2", headers=bot)).json()
        assert (page["version"], page["total"], page["pages"]) == ("6.4.1.12", 5, 2)
        assert page["items"][0]["entity_id"] == "music:4" and "page_image" not in page
        cards = (await client.get(topic+"card&version=6.4.1.16", headers=bot)).json()
        assert cards["total"] == len(cards["items"]) == 3
        assert (await client.get(topic+"card&page=2", headers=bot)).json()["items"][0]["entity_id"] == "preview:card:b"
        new = (await client.get(topic+"new_card", headers=bot)).json()
        assert new["total"] == 1 and new["items"][0]["entity_id"] == "card:3"
        assert (await client.get(topic+"music&version=6.4.1.17", headers=bot)).status_code == 404
        assert (await client.get(topic+"music&page=0", headers=bot)).status_code == 422
        assert (await client.get(topic+"music&page=3", headers=bot)).json()["items"] == []


@pytest.mark.parametrize(
    ("category", "kinds"),
    [
        ("card", ("card",)),
        ("new_card", ("card",)),
        ("music", ("music",)),
        ("gacha", ("gacha",)),
        ("event", ("mission", "login_bonus", "event")),
        ("pack", ("billing_pack",)),
        ("other", ("shop", "honor")),
        ("correction", ("correction",)),
    ],
)
async def test_opening_order_before_pagination(tmp_path, monkeypatch, category, kinds):
    from app.services.pjsk_intel import PjskIntelStore

    monkeypatch.setenv("PARO_PJSK_INTEL_FONT_DIR", str(tmp_path / "no-fonts"))
    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    report = dict(_report(), data_version="6.4.1.16")
    template = report["objects"].pop()
    target = report["corrections"] if category == "correction" else report["objects"]
    # 无时间、并列时间、跨页和不同活动类型混排。ID 顺序故意与报告顺序相反。
    for i, timestamp in enumerate((0, 3000, 1000, 3000, 2000, -1, 1000)):
        kind = kinds[i % len(kinds)]
        target.append(dict(template, entity_type=kind, entity_id=f"{kind}:{9-i}", starts_at=timestamp))
    await store.ingest(_ingest_body(report, image=None))
    expected = [target[i]["entity_id"] for i in (2, 6, 4, 1, 3, 0, 5)]
    overview = await store.details(category, "")
    assert [item["entity_id"] for item in overview["items"]] == expected
    paged = []
    for number in range(1, overview["pages"] + 1):
        page = await store.details(category, "6.4.1.16", number)
        paged.extend(item["entity_id"] for item in page["items"])
    assert paged == expected


def test_compact_sheet_keeps_only_applicable_counts_and_actions():
    from app.services.pjsk_intel_render import _sheet_footer, _sheet_heading

    item = dict(entity_id="card:1", change_type="featured")
    data = dict(source="master:sc", version="6.4.1.17", page=None, pages=2, total=2, items=[item, item])
    assert _sheet_heading("card", data, 1, 1) == ("卡面图鉴", "精选 2", "国服 6.4.1.17   ·   北京时间")
    assert _sheet_footer("card", data) == ("查看大图   看卡 6.4.1.17 1", "")
    assert _sheet_footer("gacha", dict(data, pages=1)) == ("", "")
    assert _sheet_footer("card", dict(data, page=2)) == ("", "")
    mixed = [item, dict(item, entity_id="preview:card:a", change_type="added")]
    assert _sheet_heading("card", dict(data, items=mixed), 2, 3)[1:] == (
        "精选 1  ·  预告 1", "国服 6.4.1.17   ·   北京时间   ·   第 2/3 张"
    )
    preview = dict(data, source="preview:sc", page=1)
    assert _sheet_footer("pack", preview) == ("下一页   看礼包 预告 2", "")
    assert "待确认" in _sheet_heading("pack", preview, 1, 1)[2]


def test_short_dates_preserve_differences():
    from app.services.pjsk_intel_render import _date_range

    assert _date_range("2027-01-01 00:00 ～ 2027-01-01 23:59") == "2027-01-01 00:00–23:59"
    assert _date_range("2027-02-23 12:00 ～ 2027-03-04 11:59") == "2027-02-23 12:00 ～ 03-04 11:59"
    across = "2026-12-31 12:00 ～ 2027-01-01 11:59"
    assert _date_range(across) == across


async def test_only_verified_store_prices_including_historical_text_fallback(tmp_path, monkeypatch):
    import time
    from app.services.pjsk_intel import PjskIntelStore

    monkeypatch.setenv("PARO_PJSK_INTEL_ART_DIR", str(tmp_path))
    monkeypatch.setenv("PARO_PJSK_INTEL_FONT_DIR", str(tmp_path / "no-fonts"))
    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    r = _report()
    r["objects"] = [
        dict(r["objects"][0], entity_id=f"billing_item:{i}", entity_type="billing_pack",
             details=[old, "限购 2 次", "招募券×5"], detail_icons=[None, None, {"kind": "ticket"}])
        for i, old in enumerate(("配置价：iOS ¥9 / Android ¥10", "¥18", "价格：¥9", "兑换：水晶 ×3000"))
    ]
    await store.ingest(_ingest_body(r, image=None))
    prices = tmp_path / "shop-prices.json"
    offer = dict(starts_at=0, ends_at=0, product_id="mk.zh.set.0107", price="商城价 ¥68", expires_at=time.time()+60)
    prices.write_text(json.dumps({"billing_item:0": offer, "billing_item:1": dict(offer, expires_at=1),
                                  "billing_item:2": dict(offer, starts_at=1)}), encoding="utf8")
    payload = await store.details("pack", "")
    assert "sheets" not in payload
    items = payload["items"]
    assert items[0]["details"] == ["商城价 ¥68", "限购 2 次", "招募券×5"]
    assert items[1]["details"] == items[2]["details"] == ["限购 2 次", "招募券×5"]
    assert items[3]["details"][0] == "兑换：水晶 ×3000"
    assert items[1]["detail_icons"] == [None, {"kind": "ticket"}]
    prices.write_text("broken", encoding="utf8")
    assert (await store.details("pack", "", 1))["items"][0]["details"] == ["限购 2 次", "招募券×5"]


def test_compact_rows_keep_distinct_titles_and_details(tmp_path, monkeypatch):
    from app.services import pjsk_intel_render as render

    class Font:
        def getlength(self, text):
            return len(text) * 20

    monkeypatch.setattr(render, "_font", lambda *args: Font())
    prefix = "生日限定 小豆泽心羽 Happy Birthday！！"
    labels = [prefix + name for name in ("2026", "2025", "Stamp", "Flower")]
    panel = render.Panel(tmp_path, 1170)
    render._pickups(panel, 0, "精选：" + "、".join(labels), ["art"] * 4)
    assert [args[0] for op, _, _, args in panel.parts if op == "text"] == [
        prefix, "2026", "2025", "Stamp", "Flower"
    ]
    assert sum(op == "art" for op, *_ in panel.parts) == 4
    panel = render.Panel(tmp_path, 1170)
    mixed = [labels[0], "生日限定 宵崎奏 Happy Birthday！！2026"]
    render._pickups(panel, 0, "精选：" + "、".join(mixed), [])
    assert [args[0] for op, _, _, args in panel.parts if op == "text"] == mixed
    panel = render.Panel(tmp_path, 1170)
    fixture = dict(title="圣诞树", entity_type="mysekai", details=["摆件", "圣诞树"])
    render._other_row(panel, fixture, 17)
    assert [args[0] for op, _, _, args in panel.parts if op == "text"] == ["17", "摆件", "圣诞树"]
    assert panel.h < 100
    assert fixture["details"] == ["摆件", "圣诞树"]


def test_music_overview_uses_compact_rows_and_continuous_numbers(tmp_path, monkeypatch):
    from app.services import pjsk_intel_render as render

    class Font:
        def getlength(self, text):
            return len(text) * 20

    (tmp_path / "NotoSansSC-Regular.otf").touch()
    monkeypatch.setattr(render, "_font", lambda *args: Font())
    batches = []

    def sheet(category, payload, fonts, rows, width, sheet, count):
        assert render.HEADER + render.FOOTER + sum(h + render.GAP for _, h in rows) - render.GAP <= width * 1.6
        labels = [[v[3][0] for v in group[0].parts if v[0] == "text"] for group, _ in rows]
        assert all("APPEND" in row and "28" in row and "2027-01-01 15:00" in row for row in labels)
        batches.append([row[0] for row in labels])
        return b"ok"

    monkeypatch.setattr(render, "_sheet", sheet)
    song = dict(title="曲名", images=["sample"], details=[
        "开放时间：2027-01-01 15:00（北京时间）", "作曲：作曲者", "演唱版本：原唱",
        "EASY 7  NORMAL 12  HARD 18  EXPERT 24  MASTER 29  APPEND 28",
    ])
    for n in (9, 19):
        batches.clear()
        songs = [song] * n
        if n > 9:
            songs[10] = dict(song, title="长标题" * 20, images=[])
        render.render_sheets("music", dict(page=None, items=songs, page_size=4), tmp_path)
        assert (len(batches) == 1) == (n == 9)
        assert [number for batch in batches for number in batch] == [f"{i:02d}" for i in range(1, n + 1)]


async def test_whole_category_multi_image_and_fallback(tmp_path, monkeypatch):
    from app.services import pjsk_intel

    def render(category, data, fonts):
        assert category == "card"
        assert len(data["items"]) == data["total"] == 32
        return [b"left", b"right"]

    monkeypatch.setattr(pjsk_intel, "render_sheets", render)
    async with _app(tmp_path) as client:
        r = dict(_report(), data_version="6.4.1.16")
        r["objects"] = [dict(r["objects"][0], entity_type="card", entity_id=f"card:{i}") for i in range(32)]
        body = dict(_ingest_body(r), image_png_base64=None)
        url = "/internal/v1/pjsk-intel"
        resp = await client.post(url+"/ingest", json=body, headers={"Authorization": "Bearer "+INGEST_TOKEN})
        assert resp.status_code == 200
        query = url+"/details?category=card"
        headers = {"Authorization": "Bearer "+BOT_TOKEN}
        data = (await client.get(query, headers=headers)).json()
        assert [base64.b64decode(b) for b in data["sheets"]] == [b"left", b"right"]
        assert all("images" not in item for item in data["items"])
        monkeypatch.setattr(pjsk_intel, "render_sheets", lambda *args: 1 / 0)
        fallback = (await client.get(query, headers=headers)).json()
        assert "sheets" not in fallback and fallback["items"] == data["items"]


async def test_ingest_then_duplicate(tmp_path) -> None:
    async with _app(tmp_path) as client:
        headers = {"Authorization": "Bearer %s" % INGEST_TOKEN}
        first = await client.post(
            "/internal/v1/pjsk-intel/ingest", json=_ingest_body(_report()), headers=headers
        )
        assert first.status_code == 200, first.text
        assert first.json()["duplicate"] is False

        again = await client.post(
            "/internal/v1/pjsk-intel/ingest", json=_ingest_body(_report()), headers=headers
        )
        assert again.status_code == 200
        assert again.json()["duplicate"] is True

        latest = await client.get(
            "/internal/v1/pjsk-intel/latest", headers={"Authorization": "Bearer %s" % BOT_TOKEN}
        )
        assert latest.status_code == 200
        payload = latest.json()
        assert payload["has_image"] is True
        assert payload["counts"]["music"] == 1


async def test_push_and_overview_use_same_index_without_sending_on_query(tmp_path, monkeypatch):
    from app.services.pjsk_intel import PjskIntelStore

    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    first = dict(_report(), data_version="6.4.1.16", summary="第一期")
    second = dict(_report(to_sha="c"*40), data_version="6.4.1.17", summary="第二期")
    for report in (first, second):
        await store.ingest(_ingest_body(report, None))
    monkeypatch.setattr(store, "_overview_png", lambda version, stamp, rows, region: version.encode())
    assert (await store.overview())["version"] == "6.4.1.17"
    assert await store.overview("1.2.3") is None
    for report in (first, second):
        rid, target, summary = await store.claim_delivery()
        push = await store.push_payload(rid, summary)
        query = await store.overview(report["data_version"])
        assert push["summary"] == query["summary"] == report["summary"]
        assert push["image_png_base64"] == query["image_png_base64"]
        assert base64.b64decode(push["image_png_base64"]).decode() == report["data_version"]
        await store.finish_delivery(rid, target, "receipt")
    assert await store.claim_delivery() is None
    def broken(*args, **kwargs):
        raise ValueError("missing fonts")
    monkeypatch.setattr(store, "_overview_png", broken)
    assert (await store.push_payload(rid, summary))["image_png_base64"] is None
    assert (await store.overview())["summary"] == "第二期"
    assert await store.claim_delivery() is None


async def test_overview_auth_and_version(tmp_path):
    async with _app(tmp_path) as client:
        url = "/internal/v1/pjsk-intel/overview"
        bot = {"Authorization": "Bearer " + BOT_TOKEN}
        assert (await client.get(url)).status_code == 403
        assert (await client.get(url + "?version=1", headers=bot)).status_code == 422
        assert (await client.get(url, headers=bot)).status_code == 404


async def test_auto_preview_is_quiet_and_master_image_is_query_only(tmp_path):
    from app.services.pjsk_intel import PjskIntelStore

    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    master = _ingest_body(_report())
    await store.ingest(master)
    preview = _ingest_body(_report(source="preview:sc", to_sha="asset:123"))
    await store.ingest(dict(preview, run_id="preview"))
    assert (await store.details("music", "预告"))["total"] == 1
    assert (await store.latest_report())["report_id"] == master["report_id"]
    assert (await store.history())[0]["delivery_status"] is None
    assert (await store.report_image(master["report_id"])).is_file()
    assert await store.report_image(master["report_id"], for_push=True) is None
    assert (await store.claim_delivery())[0] == master["report_id"]
    assert await store.claim_delivery() is None
    manual = _ingest_body(_report(source="preview:sc", to_sha="manual:124"))
    await store.ingest(dict(manual, run_id="manual-preview"))
    assert (await store.claim_delivery())[0] == manual["report_id"]
    assert (await store.report_image(manual["report_id"], for_push=True)).is_file()


async def test_reindex_keeps_delivery_and_original_report(tmp_path):
    from app.reindex_pjsk_intel import reindex
    from app.services.pjsk_intel import PjskIntelStore

    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    original = _report()
    body = _ingest_body(original)
    await store.ingest(body)
    await store.finish_delivery(body["report_id"], "default", "receipt-1")
    def snapshot():
        with sqlite3.connect(store.database_path) as db:
            return [db.execute(f"SELECT * FROM pjsk_intel_{name}").fetchall()
                    for name in ("reports", "deliveries", "sources", "runs")]

    before = snapshot()
    current = dict(original, data_version="6.4.1.16", summary="新版摘要")
    current["objects"] = [dict(original["objects"][0], entity_type="card", entity_id="card:3")]
    path = tmp_path/(_rid(current)+".report.json")
    path.write_text(json.dumps(current), encoding="utf-8")
    assert "可索引" in reindex(store.database_path, tmp_path)[0]
    assert not await store.details("card", "6.4.1.16")
    assert "已索引" in reindex(store.database_path, tmp_path, apply=True)[0]
    assert "已建立索引" in reindex(store.database_path, tmp_path, apply=True)[0]
    assert (await store.details("card", "6.4.1.16"))["total"] == 1
    assert (await store.latest_report())["summary"] == "新版摘要"
    assert (await store.history())[0]["counts"]["card"] == 1
    assert snapshot() == before
    path.write_text(json.dumps(original), encoding="utf8")
    with pytest.raises(ValueError):
        reindex(store.database_path, tmp_path, apply=True)


async def test_refresh_exact_gacha_version_preserves_delivery_and_members(tmp_path, monkeypatch):
    from app.reindex_pjsk_intel import reindex
    from app.services.pjsk_intel import PjskIntelStore

    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    version = "1.2.3"
    original = dict(_report(), data_version=version)
    pool = dict(original["objects"][0], entity_type="gacha", entity_id="gacha:1", title="自选招募",
                details=["精选：样例", "十连：3000有偿水晶（限 1 次，含 4 星保底）",
                         "单抽：免费（Colorful Pass，每天 1 次） / 300水晶"])
    original["objects"].append(pool)
    body = _ingest_body(original, image=None)
    await store.ingest(body)
    await store.finish_delivery(body["report_id"], "default", "receipt")
    old = await store.details("gacha", version)
    assert old["items"][0]["details"] == [
        "精选：样例", "十连：3000 水晶（仅限付费）", "单抽：通行证专享 免费 / 300 水晶（免费、付费均可）"
    ]
    lines = ["自选：常驻 ★4  ·  300 张中选 10 张", "起始：初期  /  白昼招募", "截至：末期  /  夜晚招募",
             "范围：含首尾", "不含：例外  /  例外招募", "十连：3000 水晶（仅限付费）",
             "单抽：100 水晶（仅限付费） / 1 招募券 / 300 水晶（免费、付费均可）"]
    updated = dict(pool, details=lines)

    def write(report):
        path = tmp_path / (_rid(report) + ".report.json")
        path.write_text(json.dumps(report), encoding="utf8")
        return path

    def refresh(version=version, apply=True):
        return reindex(store.database_path, tmp_path, refresh_version=version, apply=apply)[0]

    partial = write(dict(original, objects=[updated]))
    with pytest.raises(ValueError, match="缺少已有条目"):
        refresh()
    partial.unlink()
    other = write(dict(original, from_sha="c" * 40))
    assert "跳过" in refresh()
    other.unlink()
    write(dict(original, objects=[original["objects"][0], updated]))
    guarded = dict(refresh_version=version, require_latest_delivered=True)
    assert "已核对" in reindex(store.database_path, tmp_path, **guarded)[0]
    with sqlite3.connect(store.database_path) as db:
        db.execute("UPDATE pjsk_intel_deliveries SET status='pending'")
    with pytest.raises(ValueError, match="回执"):
        reindex(store.database_path, tmp_path, apply=True, **guarded)
    await store.finish_delivery(body["report_id"], "default", "receipt")
    assert "跳过" in reindex(store.database_path, tmp_path, apply=True)[0]
    with pytest.raises(ValueError, match="版本"):
        refresh("1.2.4")
    assert "可索引" in refresh(apply=False)
    assert await store.details("gacha", version) == old
    assert "已索引" in refresh()
    assert "已建立索引" in refresh()
    assert (await store.details("gacha", version))["items"][0]["details"] == lines
    assert (await store.details("music", version))["total"] == 1
    with sqlite3.connect(store.database_path) as db:
        assert db.execute("SELECT status,message_id FROM pjsk_intel_deliveries").fetchall() == [
            ("delivered", "receipt")
        ]
        assert json.loads(db.execute("SELECT public_json FROM pjsk_intel_reports").fetchone()[0]) == original

    from app.services import pjsk_intel_render as render

    class Font:
        def getlength(self, text):
            return len(text) * 20

    monkeypatch.setattr(render, "_font", lambda *args: Font())
    panel = render.Panel(tmp_path, 1154)
    render._entry(panel, updated, 1)
    labels = {data[0]: (x, y, data[2]) for kind, x, y, data in panel.parts if kind == "text"}
    assert labels["起始"][0] == labels["初期"][0] == labels["白昼招募"][0]
    assert labels["截至"][0] == labels["末期"][0] == labels["夜晚招募"][0]
    assert labels["初期"][1] == labels["末期"][1] < labels["白昼招募"][1] == labels["夜晚招募"][1]
    assert labels["活动"][1] == labels["初期"][1] and labels["卡池"][1] == labels["白昼招募"][1]
    assert labels["仅限付费"][2] == labels["3000 水晶"][2] == render.WARM
    assert labels["免费、付费均可"][2] == render.COOL
    assert labels["1 招募券"][0] < labels["300 水晶"][0] < labels["免费、付费均可"][0]
    assert "不含：例外  /  例外招募" in labels and "样例" not in labels


def test_featured_groups_keep_shared_detail_number():
    from app.services.pjsk_intel_render import _numbered_rows

    picks = [
        {"change_type": "featured", "details": ["精选于 A", "精选于 B", "精选于 A"]},
        {"change_type": "featured", "details": ["精选于 B"]},
    ]
    rows = _numbered_rows(picks, 3, 4, group_picks=True)
    assert [(name, count, [n for n, _ in row]) for name, count, row in rows] == [
        ("A", 1, [4]), ("B", 2, [4, 5])
    ]


async def test_wish_showcase_refresh_is_guarded_and_quiet(tmp_path, monkeypatch):
    from app.reindex_pjsk_intel import reindex
    from app.services.pjsk_intel import PjskIntelStore
    from app.services.pjsk_intel_render import _numbered_rows

    monkeypatch.setenv("PARO_PJSK_INTEL_FONT_DIR", str(tmp_path / "no-fonts"))
    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    version = "6.4.1.17"
    report = dict(_report(), data_version=version, from_sha="7ac5c8a49a3e23b45ac1197b5d2dd1f0661bf9f1",
                  to_sha="789df2a0dae2208f6b60832a3d74ee6712f03dd5")
    base = dict(report["objects"][0], assets=[])
    pool = dict(base, entity_type="gacha", entity_id="gacha:912", title="自选清单招募",
                details=["自选：常驻", "起始：A", "截至：B"])

    def pick(cid, source):
        return dict(base, entity_type="card", entity_id=f"card:{cid}", change_type="featured",
                    starts_at=cid, details=["精选于 " + source])

    removed = [pick(cid, pool["title"]) for cid in (875, 1176, 1122, 829, 1208, 939, 719, 1016, 1050, 903)]
    kept = [pick(cid, "2027" if cid == 1344 else "Memories") for cid in (1344, 1132, 883, 605, 390)]
    report["objects"] = [pool, *removed, *kept]
    body = _ingest_body(report, None)
    await store.ingest(body)

    def refresh(objects, *, guarded=True):
        updated = dict(report, objects=objects)
        export = tmp_path / _rid(updated)
        export.mkdir(exist_ok=True)
        (export / (_rid(updated) + ".report.json")).write_text(json.dumps(updated), encoding="utf8")
        return reindex(store.database_path, export, refresh_version=version, apply=True,
                       require_latest_delivered=guarded)

    revised = [pool, *kept]
    with pytest.raises(ValueError, match="回执"):
        refresh(revised)
    await store.finish_delivery(body["report_id"], "default", "receipt")
    with pytest.raises(ValueError, match="缺少已有条目"):
        refresh(revised, guarded=False)
    with pytest.raises(ValueError, match="缺少已有条目"):
        refresh(revised[:-1])
    with pytest.raises(ValueError, match="缺少已有条目"):
        refresh([dict(pool, details=[]), *kept])
    assert "已索引" in refresh(revised)[-1]
    assert "已建立索引" in refresh(revised)[-1]
    assert await store.claim_delivery() is None
    latest = await store.latest_report()
    assert latest["report_id"] == body["report_id"] and latest["message_id"] == "receipt"
    data = await store.details("card", version)
    assert [o["entity_id"] for o in data["items"]] == [o["entity_id"] for o in kept]
    rows = _numbered_rows(data["items"], 0, 4, group_picks=True)
    assert [(name, count) for name, count, _ in rows] == [("2027", 1), ("Memories", 4)]
    for number, obj in enumerate(kept, 1):
        assert (await store.details("card", version, number))["items"][0]["entity_id"] == obj["entity_id"]


async def test_guarded_refresh_repairs_appended_rank_art_preserving_other_art(tmp_path):
    pytest.importorskip("intel.render.overview")
    from app.reindex_pjsk_intel import reindex
    from app.services.pjsk_intel import PjskIntelStore

    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    report = dict(_report(), data_version="6.4.1.17",
                  from_sha="7ac5c8a49a3e23b45ac1197b5d2dd1f0661bf9f1",
                  to_sha="789df2a0dae2208f6b60832a3d74ee6712f03dd5")
    body = _ingest_body(report, None)
    await store.ingest(body)
    await store.finish_delivery(body["report_id"], "default", "receipt")
    (tmp_path / (_rid(report) + ".report.json")).write_text(json.dumps(report), encoding="utf8")

    def refresh(apply=True):
        return reindex(store.database_path, tmp_path, apply=apply,
                       refresh_version="6.4.1.17", require_latest_delivered=True)

    refresh()
    rank = dict(report["objects"][0], entity_type="billing_pack", change_type="updated", summary="补图",
                entity_id="billing_item:60034", title="15级免费礼包", starts_at=1188500979000,
                ends_at=4097145599000, assets=[{"kind": "billing_product", "name": "shop_6102"}])
    keep = dict(rank, entity_id="billing_item:273001", title="小寒",
                assets=[{"kind": "billing_product", "name": "shop_273001"}])
    batch = _ingest_body(dict(report, source="supplement:sc", objects=[rank, keep]), None)
    await store.ingest(batch)
    assert "60034" in str(refresh(False))
    assert (await store.details("pack", ""))["total"] == 2
    assert "已索引" in refresh()[-1]
    assert "已建立索引" in refresh()[-1]
    assert (await store.ingest(batch))["duplicate"]
    assert [o["title"] for o in (await store.details("pack", ""))["items"]] == ["小寒"]
    latest = await store.latest_report()
    assert "看礼包（补图 1）" in latest["summary"]
    assert latest["message_id"] == "receipt" and latest["public"] == report
    assert await store.claim_delivery() is None


async def test_ingest_rejects_bad_token_and_bad_report_id(tmp_path) -> None:
    async with _app(tmp_path) as client:
        body = _ingest_body(_report())
        no_auth = await client.post("/internal/v1/pjsk-intel/ingest", json=body)
        assert no_auth.status_code == 403

        wrong_token = await client.post(
            "/internal/v1/pjsk-intel/ingest",
            json=body,
            headers={"Authorization": "Bearer nope"},
        )
        assert wrong_token.status_code == 403

        tampered = _ingest_body(_report())
        tampered["report_id"] = "c" * 64
        tampered = await client.post(
            "/internal/v1/pjsk-intel/ingest",
            json=tampered,
            headers={"Authorization": "Bearer %s" % INGEST_TOKEN},
        )
        assert tampered.status_code == 422


async def test_image_served_and_gone_after_expiry(tmp_path) -> None:
    async with _app(tmp_path) as client:
        headers = {"Authorization": "Bearer %s" % INGEST_TOKEN}
        report = _report()
        rid = _rid(report)
        await client.post(
            "/internal/v1/pjsk-intel/ingest", json=_ingest_body(report), headers=headers
        )
        bot_headers = {"Authorization": "Bearer %s" % BOT_TOKEN}
        image = await client.get(
            "/internal/v1/pjsk-intel/image/%s" % rid, headers=bot_headers
        )
        assert image.status_code == 200
        assert image.content.startswith(b"\x89PNG")

        # 直接把过期时间写死到过去，再查应 404（图片过期只留文字日志 §11.3）。
        import sqlite3

        database = tmp_path / "test.sqlite3"
        connection = sqlite3.connect(database)
        connection.execute(
            "UPDATE pjsk_intel_reports SET image_expires_at = 1 WHERE report_id = ?", (rid,)
        )
        connection.commit()
        connection.close()
        gone = await client.get(
            "/internal/v1/pjsk-intel/image/%s" % rid, headers=bot_headers
        )
        assert gone.status_code == 404

        latest = await client.get("/internal/v1/pjsk-intel/latest", headers=bot_headers)
        assert latest.json()["has_image"] is False


async def test_run_status_and_source_state(tmp_path) -> None:
    async with _app(tmp_path) as client:
        headers = {"Authorization": "Bearer %s" % INGEST_TOKEN}
        body = {
            "source": "master:sc",
            "run_id": "run-42",
            "from_sha": "a" * 40,
            "to_sha": "b" * 40,
            "status": "published",
            "error": None,
        }
        response = await client.post(
            "/internal/v1/pjsk-intel/run-status", json=body, headers=headers
        )
        assert response.status_code == 200

        state = await client.get(
            "/internal/v1/pjsk-intel/source-state", headers=headers
        )
        assert state.status_code == 200
        rows = state.json()
        assert rows[0]["published_sha"] == "b" * 40


async def test_history_lists_reports(tmp_path) -> None:
    async with _app(tmp_path) as client:
        headers = {"Authorization": "Bearer %s" % INGEST_TOKEN}
        for sha in ("b" * 40, "c" * 40):
            report = _report(to_sha=sha)
            await client.post(
                "/internal/v1/pjsk-intel/ingest", json=_ingest_body(report), headers=headers
            )
        history = await client.get(
            "/internal/v1/pjsk-intel/history?limit=5",
            headers={"Authorization": "Bearer %s" % BOT_TOKEN},
        )
        assert history.status_code == 200
        rows = history.json()
        assert len(rows) == 2
        assert all(row["title"] == "国服 Master 更新" for row in rows)


async def test_art_supplement_latest_only_and_idempotent(tmp_path):
    from app.services.pjsk_intel import PjskIntelStore

    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    first = dict(_report(), data_version="6.4.1.12")
    old = dict(first["objects"][0], entity_type="billing_pack", entity_id="billing_item:273001",
               title="小寒", assets=[{"kind": "billing_product", "name": "shop_273001"}])
    first["objects"] = [old]
    await store.ingest(_ingest_body(first, None))
    second = dict(_report(to_sha="c"*40), data_version="6.4.1.17")
    await store.ingest(_ingest_body(second, None))
    update = _report(source="supplement:sc")
    update["objects"] = [dict(obj, change_type="updated", summary="补图") for obj in (old, second["objects"][0])]
    data = _ingest_body(update, None)
    assert not (await store.ingest(data))["duplicate"]
    assert (await store.ingest(data))["duplicate"]
    current = await store.details("pack", "")
    assert current["version"] == "6.4.1.17" and current["total"] == 1
    assert current["items"][0]["summary"] == "补图"
    assert (await store.details("music", ""))["items"][0]["change_type"] == "added"
    assert (await store.details("pack", "6.4.1.12"))["items"][0]["change_type"] == "added"
    latest = await store.latest_report()
    assert latest["public"] == second and latest["counts"]["billing_pack"] == 1
    assert len(await store.history()) == 2
    claimed = [await store.claim_delivery() for _ in range(3)]
    assert claimed[0] and claimed[1] and not claimed[2]
    assert any("看礼包" in c[2] for c in claimed if c)


async def test_regional_queries_and_duplicate_commits(tmp_path, monkeypatch):
    monkeypatch.setenv("PARO_PJSK_INTEL_FONT_DIR", str(tmp_path / "none"))
    url = "/internal/v1/pjsk-intel/"
    bot = {"Authorization": "Bearer " + BOT_TOKEN}
    worker = {"Authorization": "Bearer " + INGEST_TOKEN}
    async with _app(tmp_path) as client:
        async def submit(report):
            return await client.post(url + "ingest", headers=worker, json=_ingest_body(report))

        ids = {}
        for region in ("sc", "jp"):
            report = dict(_report("master:" + region), region=region, summary=region, data_version="7.2.0.51")
            report["objects"][0]["title"] = region
            response = await submit(report)
            assert response.status_code == 200 and not response.json()["duplicate"]
            ids[region] = response.json()["report_id"]
            assert (await submit(dict(report, generated_at=1))).json()["duplicate"]
        assert (await submit(dict(report, region="sc"))).status_code == 422
        assert (await client.get(url + "latest?region=tc", headers=bot)).status_code == 422
        for region in ("sc", "jp"):
            async def get(path, **params):
                if region == "jp":
                    params["region"] = region
                return await client.get(url + path, headers=bot, params=params)

            assert (await get("latest")).json()["summary"] == region
            assert (await get("overview", version="7.2.0.51")).json()["summary"] == region
            assert (await get("details", version="7.2.0.51", category="music")).json()["items"][0]["title"] == region
            assert [r["summary"] for r in (await get("history")).json()] == [region]
            assert (await get("health")).json()["reports"] == 1
            assert (await get("source-state")).json()[0]["source"] == "master:" + region
            assert (await get("image/" + ids[region])).status_code == 200
            assert (await get("image/" + ids["sc" if region == "jp" else "jp"])).status_code == 404
        assert (await get("details", category="music", version="预告")).status_code == 404


async def test_jp_supplement_and_delivery_isolation(tmp_path, monkeypatch):
    from app.services.pjsk_intel import PjskIntelStore

    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    store.art_dir, store.jp_art_dir = tmp_path / "sc", tmp_path / "jp"
    monkeypatch.setattr(store, "_overview_png", lambda *args, region: region.encode())
    for region in ("jp", "sc"):
        report = dict(_report("master:" + region), region=region, summary=region, data_version="7.2.0.51")
        await store.ingest(_ingest_body(report))
        directory = store._art_dir(region)
        directory.mkdir()
        key = hashlib.sha256(b"music_jacket:jacket_s_900").hexdigest()
        (directory / (key + ".jpg")).write_bytes(region.encode())
        item = report["objects"][0]
        store._attach_art([item], region)
        assert base64.b64decode(item["images"][0]) == region.encode()
        await store.record_run("master:" + region, "same", None, "b"*40, "published", None)
    with sqlite3.connect(store.database_path) as db:
        assert db.execute("SELECT count(*) FROM pjsk_intel_runs").fetchone()[0] == 2
    update = dict(_report("supplement:jp"), region="jp")
    update["objects"][0].update(change_type="updated", entity_id="music:901", summary="补图")
    await store.ingest(_ingest_body(update))
    assert (await store.latest_report("jp"))["counts"]["music"] == 2
    assert (await store.latest_report())["counts"]["music"] == 1
    for region in ("jp", "sc"):
        rid, target, summary = await store.claim_delivery()
        data = await store.push_payload(rid, summary)
        assert data["region"] == region
        assert base64.b64decode(data["image_png_base64"]) == region.encode()
        if region == "jp":
            await store.skip_delivery(rid, target)
        else:
            await store.finish_delivery(rid, target, "123")
    assert await store.claim_delivery() is None
    assert (await store.latest_report("jp"))["delivery_status"] is None
    assert (await store.latest_report())["message_id"] == "123"


@pytest.mark.parametrize("source", ["master:sc", "master:jp"])
@pytest.mark.parametrize("category,count", [("new_card", 8), ("gacha", 11)])
def test_compact_topic_overview(tmp_path, monkeypatch, source, category, count):
    from app.services import pjsk_intel_render as render

    class Font:
        def getlength(self, text):
            return len(text) * 25

    (tmp_path / "NotoSansSC-Regular.otf").touch()
    monkeypatch.setattr(render, "_font", lambda *args: Font())
    labels = []

    def sheet(category, payload, fonts, rows, width, sheet, total):
        for panels, _ in rows:
            for panel in panels:
                labels.extend(part[3][0] for part in panel.parts if part[0] == "text")
        return b"ok"

    monkeypatch.setattr(render, "_sheet", sheet)
    item = dict(title="4星 初音ミク 新春限定" if category == "new_card" else "新春招募",
                assets=[dict(kind="card"), dict(kind="card_trained")], images=["art"],
                details=["开放时间：2027-01-01 11:00（北京时间）", "精选：4星 初音ミク 新春限定",
                         "通常抽取 ★4 合计 6%", "附赠：详细奖励"])
    payload = dict(page=None, source=source, items=[item] * count, page_size=1)
    assert render.render_sheets(category, payload, tmp_path) == [b"ok"]
    assert [line for line in labels if line.isdigit()] == [f"{i:02d}" for i in range(1, count + 1)]
    assert "附赠：详细奖励" not in labels
    if category == "gacha":
        assert "精选 初音ミク" in labels and any("★4 6%" in line for line in labels)
    else:
        assert "01/01 11:00" in labels and "新春限定" in labels


@pytest.mark.parametrize("source", ["master:sc", "master:jp"])
@pytest.mark.parametrize("category,kind,count", [
    ("pack", "billing_pack", 29), ("event", "virtual_live", 19), ("world", "mysekai", 31)
])
def test_one_sheet_compact_lists(tmp_path, monkeypatch, source, category, kind, count):
    from app.services import pjsk_intel_render as render

    class Font:
        def getlength(self, text):
            return len(text) * 16

    (tmp_path / "NotoSansSC-Regular.otf").touch()
    monkeypatch.setattr(render, "_font", lambda *args: Font())
    labels = []

    def sheet(category, payload, fonts, rows, width, sheet, total):
        assert sum(h + render.GAP for _, h in rows) + render.HEADER + render.FOOTER <= render.MAX_HEIGHT
        for panels, _ in rows:
            for panel in panels:
                labels.extend(part[3][0] for part in panel.parts if part[0] == "text")
        return b"ok"

    monkeypatch.setattr(render, "_sheet", sheet)
    lines = ["售价：官方商店 · 免费", "限购 1 次", "・水晶×10", "■公式ストアボーナス", "・专享奖励",
             "共 48 场 · 首场 2026-12-31 22:58"] + ["完整说明"] * 50
    items = [dict(entity_type=kind, title=f"记录{i}", details=lines, starts_at=1798686000000,
                  ends_at=1799636399000) for i in range(count)]
    payload = dict(page=None, source=source, items=items, page_size=2)
    assert render.render_sheets(category, payload, tmp_path) == [b"ok"]
    assert all(f"记录{i}" in labels for i in range(count))
    assert "完整说明" not in labels
    if category == "pack":
        assert "水晶×10" in labels and "专享奖励" not in labels
        assert any("免费" in s and "限购 1 次" in s for s in labels)
    if category == "event":
        assert any("11:00" in s and "共 48 场" in s for s in labels)


def test_other_size_variants_keep_detail_numbers():
    from app.services.pjsk_intel_render import _other_variants

    rows = [dict(entity_type="mysekai", title="玩偶/" + size) for size in "SML"]
    rows.extend([dict(rows[0], starts_at=100), dict(rows[1], entity_type="shop")])
    result = _other_variants(rows)
    assert [r["_first"] for r in result] == [1, 4, 5]
    assert result[0]["_last"] == 3 and result[0]["title"] == "玩偶 · S/M/L"
    assert rows[0] == dict(entity_type="mysekai", title="玩偶/S")


@pytest.mark.parametrize("region,prefix", [("sc", ""), ("jp", "日服")])
async def test_other_directory_and_short_commands(tmp_path, monkeypatch, region, prefix):
    from app.services.pjsk_intel import OTHER_TOPICS, PjskIntelStore
    from app.services.pjsk_intel_render import _sheet_footer

    monkeypatch.setenv("PARO_PJSK_INTEL_FONT_DIR", str(tmp_path / "no-fonts"))
    store = PjskIntelStore(_intel_settings(tmp_path))
    await store.initialize()
    report = dict(_report("master:" + region), region=region, data_version="7.2.0.51")
    base = report["objects"].pop()
    for kinds in OTHER_TOPICS.values():
        for kind in kinds:
            report["objects"].append(dict(base, entity_type=kind, entity_id=kind + ":1"))
    report["objects"].append(dict(base, entity_type="mysekai", entity_id="mysekai_fixture:2"))
    await store.ingest(_ingest_body(report, image=None))
    overview = await store.details("other", "", region=region)
    assert sum(s["count"] for s in overview["sections"]) == overview["total"] == 11
    assert all(s["command"].startswith(prefix + "看") for s in overview["sections"])
    assert all("shortcut" not in s for s in overview["sections"])
    assert "sections" not in await store.details("other", "", 1, region=region)
    assert await store.details("other", "", region="sc" if region == "jp" else "jp") is None
    for category, kinds in OTHER_TOPICS.items():
        result = await store.details(category, "", region=region)
        assert {i["entity_type"] for i in result["items"]} == set(kinds)
    furniture = await store.details("furniture", "", region=region)
    assert furniture == await store.details("world", "", region=region)
    current = await store.details("profile", "", 1, region=region)
    history = await store.details("profile", "7.2.0.51", 1, region=region)
    assert _sheet_footer("profile", current)[0] == f"下一页   {prefix}看资料 2"
    assert _sheet_footer("profile", history)[0] == f"下一页   {prefix}看资料 7.2.0.51 2"


def test_illustrated_and_costume_rows(monkeypatch):
    from app.services import pjsk_intel_render as render

    class Font:
        def getlength(self, text):
            return len(text) * 30

    monkeypatch.setattr(render, "_font", lambda *args: Font())
    panel = render.Panel(None, 1100)
    render._illustrated_row(panel, dict(title="贴纸名", images=["picture"], details=["说明"]), 1)
    title_y = next(y for op, _, y, args in panel.parts if op == "text" and args[0] == "贴纸名")
    image_y = next(y + args[2] // 2 for op, _, y, args in panel.parts if op == "art")
    assert title_y == image_y
    panel = render.Panel(None, 1100)
    render._catalog_row(panel, dict(title="新春", entity_type="costume", details=[
        "服装：甲（女性服装）、乙（男性服装）", "部位：上衣", "稀有度：普通", "获取：新春礼包"
    ]), 1)
    lines = {args[0]: y for op, _, y, args in panel.parts if op == "text"}
    assert lines["女性服装　·　甲"] < lines["男性服装　·　乙"] < lines["获取：新春礼包"]
    assert not any(line.startswith(("部位", "稀有度")) for line in lines)


def test_large_featured_pool_keeps_numbers_without_thumbnails(monkeypatch):
    from app.services import pjsk_intel_render as render

    class Font:
        def getlength(self, text):
            return len(text) * 16

    monkeypatch.setattr(render, "_font", lambda *args: Font())
    items = [dict(change_type="featured", details=["精选于 新春"], starts_at=1)] * 6
    [(name, count, members)] = render._numbered_rows(items, 8, 4, group_picks=True)
    assert count == 6
    pool = dict(starts_at=1798686000000, ends_at=1799636340000, details=["收录：池一 → 池二"])
    panel = render._pool_summary(None, 1440, name, members, [pool])
    assert all(op != "art" for op, *_ in panel.parts)
    text = [args[0] for op, _, _, args in panel.parts if op == "text"]
    assert "09–14" in text and "收录：池一 → 池二" in text
    assert render._period(pool) in text


def test_banner_scope_images_are_regional_and_all_or_none(tmp_path, monkeypatch):
    import hashlib
    from types import SimpleNamespace
    from app.services import pjsk_intel_render as render
    from app.services.pjsk_intel import PjskIntelStore

    class Font:
        def getlength(self, text):
            return len(text) * 16

    monkeypatch.setattr(render, "_font", lambda *args: Font())
    store = SimpleNamespace(_art_dir=lambda region: tmp_path / region)
    markers = [dict(name=n, actor=n, role=r) for n, r in zip("甲乙丙", ("起始", "截至", "不含"))]
    pool = dict(scope=dict(cards=markers, note="另含 4 张初始卡"),
                details=["收录：常驻 ★4 共 408 张　原始文字"])
    for region in ("jp", "sc"):
        (tmp_path / region).mkdir()
    for i, m in enumerate(markers):
        key = hashlib.sha256(("card:" + m["name"]).encode()).hexdigest() + ".jpg"
        if i == 2:
            (tmp_path / "sc" / key).write_bytes(b"sc")
            PjskIntelStore._attach_art(store, [], "jp", pools=[pool])
            assert "scope_images" not in pool
        (tmp_path / "jp" / key).write_bytes(b"jp")
    PjskIntelStore._attach_art(store, [], "jp", pools=[pool])
    panel = render._pool_summary(None, 1440, "新春", [(n, {}) for n in range(1, 7)], [pool])
    assert sum(op == "art" for op, *_ in panel.parts) == 3
    text = "".join(args[0] for op, _, _, args in panel.parts if op == "text")
    assert all(role in text for role in ("起始", "截至", "不含"))
    assert not any(word in text for word in ("甲", "乙", "丙", "原始文字", "另含"))
