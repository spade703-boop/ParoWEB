"""浇水看板：专属链接、事件流、权限。"""

from __future__ import annotations

import base64
import hashlib
import hmac
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import httpx

from app.main import create_app

from test_mysekai import BOT_TOKEN, GAME_ID, QQ, _settings


@asynccontextmanager
async def _app(tmp_path, *, watch: bool = True, public_base_url: str = ""):
    settings = _settings(tmp_path, public_base_url=public_base_url)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        repository = app.state.services.repository
        await repository.create_mysekai_binding(
            qq=QQ,
            server="cn",
            game_user_id=GAME_ID,
            nickname="测试玩家",
            deck_id=None,
            leader_card_id=None,
            leader_avatar=None,
            profile_image_type=None,
        )
        if watch:
            await repository.set_mysekai_water_watch(QQ, True)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", timeout=30
        ) as client:
            yield client, repository


async def _link(client) -> tuple[str, str]:
    response = await client.post(
        "/internal/v1/mysekai/watch-link",
        json={"qq": QQ},
        headers={"Authorization": f"Bearer {BOT_TOKEN}"},
    )
    assert response.status_code == 200, response.text
    url = response.json()["url"]
    query = parse_qs(urlparse(url).query)
    return query["qq"][0], query["t"][0]


async def test_watch_link_is_per_qq_and_needs_the_internal_token(tmp_path) -> None:
    async with _app(tmp_path) as (client, _repo):
        qq, token = await _link(client)
        assert qq == QQ and token

        rejected = await client.post(
            "/internal/v1/mysekai/watch-link", json={"qq": QQ}
        )
    assert rejected.status_code == 403


async def test_feed_returns_only_events_for_a_valid_token(tmp_path) -> None:
    async with _app(tmp_path) as (client, repository):
        qq, token = await _link(client)
        await repository.add_mysekai_watch_event(
            qq=QQ,
            game_user_id=GAME_ID,
            round_key="party:2:progress:8",
            kind="empty",
            rounds=3,
        )

        ok = await client.get(
            f"/api/v1/mysekai/watch/feed?qq={qq}&t={token}&after=0"
        )
        bad = await client.get(
            f"/api/v1/mysekai/watch/feed?qq={qq}&t=wrong"
        )

    assert ok.status_code == 200
    payload = ok.json()
    assert len(payload["events"]) == 1
    assert payload["events"][0]["kind"] == "empty"
    assert payload["events"][0]["rounds"] == 3
    assert payload["roles"][0]["game_user_id"] == GAME_ID
    assert bad.status_code == 403
    # 页面拉取即刷新在线心跳，群里暂停浇水播报
    assert await repository.is_mysekai_watch_presence_fresh(QQ) is True


async def test_feed_after_id_skips_history(tmp_path) -> None:
    async with _app(tmp_path) as (client, repository):
        qq, token = await _link(client)
        first = await repository.add_mysekai_watch_event(
            qq=QQ, game_user_id=GAME_ID, round_key="r1", kind="empty", rounds=1
        )
        second = await repository.add_mysekai_watch_event(
            qq=QQ, game_user_id=GAME_ID, round_key="r2", kind="empty", rounds=2
        )

        response = await client.get(
            f"/api/v1/mysekai/watch/feed?qq={qq}&t={token}&after={first}"
        )

    events = response.json()["events"]
    assert [event["id"] for event in events] == [second]


async def test_feed_history_flag_skips_old_events_and_reports_latest_id(tmp_path) -> None:
    """打开看板时不回放历史：history=0 只回最新 id，之后的新事件照常推。"""
    async with _app(tmp_path) as (client, repository):
        qq, token = await _link(client)
        await repository.add_mysekai_watch_event(
            qq=QQ, game_user_id=GAME_ID, round_key="old1", kind="empty", rounds=1
        )
        newest = await repository.add_mysekai_watch_event(
            qq=QQ, game_user_id=GAME_ID, round_key="old2", kind="empty", rounds=2
        )

        initial = await client.get(
            f"/api/v1/mysekai/watch/feed?qq={qq}&t={token}&after=0&history=0"
        )
        fresh = await repository.add_mysekai_watch_event(
            qq=QQ, game_user_id=GAME_ID, round_key="new", kind="empty", rounds=3
        )
        latest = initial.json()["latest_id"]
        after_open = await client.get(
            f"/api/v1/mysekai/watch/feed?qq={qq}&t={token}&after={latest}"
        )

    assert initial.status_code == 200
    assert initial.json()["events"] == []
    assert latest == newest
    assert [event["id"] for event in initial.json().get("events", [])] == []
    assert [event["id"] for event in after_open.json()["events"]] == [fresh]


async def test_watch_page_is_served(tmp_path) -> None:
    async with _app(tmp_path) as (client, _repo):
        response = await client.get("/roomlist/watch")
    assert response.status_code == 200
    assert "烤森浇水看板" in response.text


async def test_watch_open_reopens_a_closed_watch_from_the_page(tmp_path, monkeypatch) -> None:
    """旧链接点开时监听若已关闭，页面能直接重新开启（令牌有效即可）。"""
    from app.services.mysekai import MysekaiService

    calls = []

    async def open_watch(self, qq, enabled):
        calls.append((qq, enabled))
        return {"enabled": True, "changed": True, "birthday": None}

    monkeypatch.setattr(MysekaiService, "set_water_watch", open_watch)
    async with _app(tmp_path, watch=False) as (client, _repo):
        token = _token(QQ)
        response = await client.get(f"/api/v1/mysekai/watch/open?qq={QQ}&t={token}")
        bad = await client.get(f"/api/v1/mysekai/watch/open?qq={QQ}&t=wrong")

    assert response.status_code == 200
    assert response.json()["enabled"] is True
    assert calls == [(QQ, True)]
    assert bad.status_code == 403


async def test_watch_open_rejects_an_unbound_qq(tmp_path) -> None:
    other = "999999"
    async with _app(tmp_path, watch=False) as (client, _repo):
        response = await client.get(
            f"/api/v1/mysekai/watch/open?qq={other}&t={_token(other)}"
        )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_bound"


async def test_watch_open_reports_a_closed_window(tmp_path, monkeypatch) -> None:
    from app.services.mysekai import MysekaiError, MysekaiService

    async def open_watch(self, qq, enabled):
        raise MysekaiError("现在还不能开启烤森监听", code="watch_window_closed", status=409)

    monkeypatch.setattr(MysekaiService, "set_water_watch", open_watch)
    async with _app(tmp_path, watch=False) as (client, _repo):
        response = await client.get(
            f"/api/v1/mysekai/watch/open?qq={QQ}&t={_token(QQ)}"
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "watch_window_closed"


def _token(qq: str) -> str:
    """直接算令牌，避免走 watch-link（那会顺手开启监听）。"""
    digest = hmac.new(b"session-secret", f"watch:{qq}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:12]).decode().rstrip("=")


async def test_feed_is_closed_with_the_watch(tmp_path) -> None:
    async with _app(tmp_path, watch=False) as (client, repository):
        qq, token = QQ, _token(QQ)

        response = await client.get(
            f"/api/v1/mysekai/watch/feed?qq={qq}&t={token}&after=0"
        )
        # 没开监听时不标记网页模式
        page = await repository.is_mysekai_watch_presence_fresh(QQ)

    assert response.status_code == 410
    assert response.json()["error"]["code"] == "watch_closed"
    assert page is False


async def test_each_qq_keeps_only_the_three_newest_images(tmp_path) -> None:
    async with _app(tmp_path) as (_client, repository):
        for index in range(5):
            await repository.add_mysekai_watch_event(
                qq=QQ,
                game_user_id=GAME_ID,
                round_key=f"r{index}",
                kind="rare",
                image_path=f"img{index}.png",
                rounds=index,
            )

        stale = await repository.prune_mysekai_watch_images(QQ, keep=3)
        events = await repository.list_mysekai_watch_events(QQ)

    assert sorted(stale) == ["img0.png", "img1.png"]
    kept = [event["image_path"] for event in events if event["image_path"]]
    assert kept == ["img2.png", "img3.png", "img4.png"]
    # 事件本身都还在，只是旧图被清空
    assert len(events) == 5


async def test_watch_link_enables_the_watch_when_it_is_off(tmp_path, monkeypatch) -> None:
    """群友不用先发「开启监听」，直接取看板就顺手开启。"""
    from app.services.mysekai import MysekaiService

    async def open_watch(self, qq, enabled):
        assert enabled is True
        return {
            "enabled": True,
            "changed": True,
            "birthday": {"active": True, "character_name": "东云彰人"},
        }

    monkeypatch.setattr(MysekaiService, "set_water_watch", open_watch)
    async with _app(tmp_path, watch=False) as (client, _repo):
        response = await client.post(
            "/internal/v1/mysekai/watch-link",
            json={"qq": QQ},
            headers={"Authorization": f"Bearer {BOT_TOKEN}"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["changed"] is True
    assert "/roomlist/watch?qq=" in payload["url"]


async def test_watch_link_reports_a_closed_window(tmp_path, monkeypatch) -> None:
    from app.services.mysekai import MysekaiError, MysekaiService

    async def open_watch(self, qq, enabled):
        raise MysekaiError("现在还不能开启烤森监听", code="watch_window_closed", status=409)

    monkeypatch.setattr(MysekaiService, "set_water_watch", open_watch)
    async with _app(tmp_path, watch=False) as (client, _repo):
        response = await client.post(
            "/internal/v1/mysekai/watch-link",
            json={"qq": QQ},
            headers={"Authorization": f"Bearer {BOT_TOKEN}"},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "watch_window_closed"


async def test_board_images_are_downscaled(tmp_path) -> None:
    from io import BytesIO

    from PIL import Image

    from app.services.mysekai import _board_thumbnail

    source = Image.new("RGB", (1600, 1200), (230, 235, 245))
    buffer = BytesIO()
    source.save(buffer, format="PNG")

    thumb = _board_thumbnail(buffer.getvalue())

    with Image.open(BytesIO(thumb)) as image:
        assert max(image.size) == 900
    assert len(thumb) < len(buffer.getvalue())


async def test_presence_expires_so_group_pushes_resume(tmp_path) -> None:
    """页面关掉后心跳过期，播报自动回到群里。"""
    async with _app(tmp_path) as (_client, repository):
        await repository.touch_mysekai_watch_presence(QQ)

        fresh = await repository.is_mysekai_watch_presence_fresh(QQ)
        # 默认容忍 30 秒（两倍心跳间隔），更早就认为页面关了
        assert repository.WATCH_PRESENCE_SECONDS == 30
        stale = await repository.is_mysekai_watch_presence_fresh(QQ, seconds=-1)

    assert fresh is True
    assert stale is False


async def test_watch_link_uses_the_public_base_url(tmp_path) -> None:
    """机器人从容器内调用时，链接必须是公网域名而不是 127.0.0.1。"""
    async with _app(tmp_path, public_base_url="https://akitoya.top") as (client, _repo):
        response = await client.post(
            "/internal/v1/mysekai/watch-link",
            json={"qq": QQ},
            headers={"Authorization": f"Bearer {BOT_TOKEN}"},
        )

    url = response.json()["url"]
    assert url.startswith("https://akitoya.top/roomlist/watch?qq=")
