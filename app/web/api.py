from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.models import DrawLimitError
from app.web.errors import error_response


router = APIRouter(prefix="/api/v1")


class DrawRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: Annotated[int, Field(strict=True, ge=1, le=3)] = 1
    fixed_side: Literal["none", "akito", "toya"] = "none"
    fixed_name: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def validate_fixed_name(self) -> "DrawRequest":
        if self.fixed_side == "none" and self.fixed_name and self.fixed_name.strip():
            raise ValueError("双方随机时不能指定派生名称")
        if self.fixed_side != "none" and (not self.fixed_name or not self.fixed_name.strip()):
            raise ValueError("固定一方时必须选择派生名称")
        return self


def _services(request: Request):
    return request.app.state.services


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _cooking_category_id(snapshot) -> str | None:
    return next(
        (
            category.id
            for category in snapshot.egg_categories
            if category.result_type == "cooking"
        ),
        None,
    )


def _serialize_profile(profile: dict, snapshot) -> dict:
    outcome_map = snapshot.outcome_map()
    cooking_category_id = _cooking_category_id(snapshot)
    special_counts = [
        {
            "id": outcome.id,
            "category_id": outcome.category_id,
            "label": outcome.label,
            "count": profile["special_counts"].get(outcome.id, 0),
            "asset_urls": list(snapshot.special_assets.get(outcome.id, ())),
            "counts_as_cooking": outcome.counts_as_cooking,
            "layout": outcome.layout,
            "tags": list(outcome.tags),
            "accents": outcome.accents,
        }
        for outcome in snapshot.special_outcomes
    ]
    recent = []
    for item in profile["recent"]:
        special_type = item["special_type"]
        outcome = outcome_map.get(special_type)
        recent.append(
            {
                **item,
                "is_cooking": bool(item["is_cooking"]),
                "counts_as_cooking": bool(item["counts_as_cooking"]),
                "category_id": (
                    outcome.category_id
                    if outcome
                    else cooking_category_id if item["is_cooking"] else None
                ),
                "akito_avatar_url": snapshot.avatar_for("akito", item["akito_name"]),
                "toya_avatar_url": snapshot.avatar_for("toya", item["toya_name"]),
                "special_label": outcome.label if outcome else None,
                "special_message": outcome.message if outcome else None,
                "special_layout": outcome.layout if outcome else None,
                "special_tags": list(outcome.tags) if outcome else [],
                "special_accents": outcome.accents if outcome else {},
                # 历史回看用抽卡时存下来的那张；老记录或图被删了就回落主图。
                "special_asset_urls": snapshot.asset_urls_for(
                    special_type, item.get("special_asset") or ()
                ),
            }
        )
    return {
        "draw_count": profile["draw_count"],
        "cooking_count": profile["cooking_count"],
        "special_counts": special_counts,
        "akito_top": [
            {**item, "avatar_url": snapshot.avatar_for("akito", item["name"])}
            for item in profile["akito_top"]
        ],
        "toya_top": [
            {**item, "avatar_url": snapshot.avatar_for("toya", item["name"])}
            for item in profile["toya_top"]
        ],
        "pair_top": [
            {
                **item,
                "akito_avatar_url": snapshot.avatar_for("akito", item["akito_name"]),
                "toya_avatar_url": snapshot.avatar_for("toya", item["toya_name"]),
            }
            for item in profile["pair_top"]
        ],
        "cooking_pairs": [
            {
                **item,
                "akito_avatar_url": snapshot.avatar_for("akito", item["akito_name"]),
                "toya_avatar_url": snapshot.avatar_for("toya", item["toya_name"]),
            }
            for item in profile["cooking_pairs"]
        ],
        "cooking_pair_top": [
            {
                **item,
                "akito_avatar_url": snapshot.avatar_for("akito", item["akito_name"]),
                "toya_avatar_url": snapshot.avatar_for("toya", item["toya_name"]),
            }
            for item in profile["cooking_pair_top"]
        ],
        "recent": recent,
        "recent_total": profile["recent_total"],
        "recent_offset": profile["recent_offset"],
        "recent_limit": profile["recent_limit"],
        "recent_has_more": profile["recent_has_more"],
    }


@router.post("/session")
async def create_session(request: Request, response: Response) -> dict:
    services = _services(request)
    visitor, token, _is_new = await services.sessions.resolve(request)
    services.sessions.set_cookie(response, token)
    return {"visitor": {"created_at": visitor["created_at"]}}


@router.get("/catalog")
async def get_catalog(request: Request, response: Response) -> dict:
    services = _services(request)
    response.headers["Cache-Control"] = "no-store"
    _visitor, token, _is_new = await services.sessions.resolve(request)
    services.sessions.set_cookie(response, token)
    snapshot = services.catalog.snapshot
    response.headers["ETag"] = f'"{snapshot.version}"'
    return {
        "version": snapshot.version,
        "max_draw_count": 3,
        "akito": [
            {
                "name": name,
                "avatar_url": snapshot.avatar_for("akito", name),
                # 旧名当同义词用：选择器拿它匹配关键词，选中后仍然提交正式名。
                "aliases": [
                    alias
                    for alias, canonical in snapshot.name_aliases.items()
                    if canonical == name
                ],
            }
            for name in snapshot.akito_pool
        ],
        "toya": [
            {
                "name": name,
                "avatar_url": snapshot.avatar_for("toya", name),
                "aliases": [
                    alias
                    for alias, canonical in snapshot.name_aliases.items()
                    if canonical == name
                ],
            }
            for name in snapshot.toya_pool
        ],
        "egg_categories": [
            {
                "id": category.id,
                "rate": category.rate,
                "priority": category.priority,
                "result_type": category.result_type,
                "outcomes": [outcome.id for outcome in category.outcomes],
            }
            for category in snapshot.egg_categories
        ],
        "special_outcomes": [
            {
                "id": outcome.id,
                "category_id": outcome.category_id,
                "label": outcome.label,
                "message": outcome.message,
                "asset_urls": list(snapshot.special_assets.get(outcome.id, ())),
                # 按 assets 槽位分组的候选图，派生池拿它做相册堆叠。
                # 组内多于一张才堆；「狐+兔」这类两个槽位各一张的结果不受影响。
                "variant_urls": [
                    list(urls.values())
                    for urls in snapshot.special_variant_urls.get(outcome.id, {}).values()
                    if urls
                ],
                "counts_as_cooking": outcome.counts_as_cooking,
                "layout": outcome.layout,
                "tags": list(outcome.tags),
                "accents": outcome.accents,
            }
            for outcome in snapshot.special_outcomes
        ],
    }


@router.get("/announcements")
async def get_announcements(request: Request, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return _services(request).announcements.payload()


@router.get("/community-stats")
async def get_community_stats(request: Request, response: Response) -> dict:
    services = _services(request)
    response.headers["Cache-Control"] = "no-store"
    # 全表聚合很贵（11 万行上 2.4~2.7 秒），套一层短期缓存让密集访问只算一次；
    # 头像 URL 仍每次现拼，换图能立刻生效。抽卡 / 清空记录会 invalidate
    stats, generated_at = await services.stats_cache.get(
        lambda: services.repository.community_stats(limit=10)
    )
    snapshot = services.catalog.snapshot

    def decorate(block: dict) -> dict:
        return {
            "akito_top": [
                {**item, "avatar_url": snapshot.avatar_for("akito", item["name"])}
                for item in block["akito_top"]
            ],
            "toya_top": [
                {**item, "avatar_url": snapshot.avatar_for("toya", item["name"])}
                for item in block["toya_top"]
            ],
            "pair_top": [
                {
                    **item,
                    "akito_avatar_url": snapshot.avatar_for("akito", item["akito_name"]),
                    "toya_avatar_url": snapshot.avatar_for("toya", item["toya_name"]),
                }
                for item in block["pair_top"]
            ],
            "cooking_pair_top": [
                {
                    **item,
                    "akito_avatar_url": snapshot.avatar_for("akito", item["akito_name"]),
                    "toya_avatar_url": snapshot.avatar_for("toya", item["toya_name"]),
                }
                for item in block["cooking_pair_top"]
            ],
        }

    recent = stats.get("recent")
    return {
        # 这份数据真正算出来的时刻；命中缓存时是缓存生成的那一刻
        "generated_at": generated_at,
        "total_draws": stats["total_draws"],
        "random_draws": stats["random_draws"],
        **decorate(stats),
        # 单人纪录只有全站口径；个人侧不返回，"我的数据"下那三张卡自动隐藏
        "record_holders": stats["record_holders"],
        # 近 7 天榜与全量榜同口径，只是多一个时间过滤；跟全量榜一起算、一起缓存
        "recent": (
            {
                "days": recent["days"],
                "since": recent["since"],
                **decorate(recent),
            }
            if recent
            else None
        ),
    }


@router.post("/draw")
async def create_draw(payload: DrawRequest, request: Request, response: Response):
    services = _services(request)
    visitor, token, _is_new = await services.sessions.resolve(request)
    allowed, retry_after = services.visitor_limiter.check(visitor["id"])
    if allowed:
        allowed, retry_after = services.ip_limiter.check(_client_ip(request))
    if not allowed:
        return error_response(
            429,
            "rate_limited",
            "抽取太快了，请稍后再试",
            {"retry_after": retry_after},
            {"Retry-After": str(retry_after)},
        )
    try:
        result = await services.draws.draw(
            visitor_id=visitor["id"],
            count=payload.count,
            fixed_side=payload.fixed_side,
            fixed_name=payload.fixed_name.strip() if payload.fixed_name else None,
        )
    except DrawLimitError as exc:
        return error_response(
            429,
            "draw_limited",
            exc.message,
            exc.details,
            {"Retry-After": str(exc.retry_after)},
        )
    services.sessions.set_cookie(response, token)
    # 这批结果已经落库，社区统计得重新算
    services.stats_cache.invalidate()
    return result


@router.get("/me")
async def get_profile(
    request: Request,
    response: Response,
    recent_offset: int = Query(default=0, ge=0),
    recent_limit: int = Query(default=50, ge=1, le=100),
) -> dict:
    services = _services(request)
    visitor, token, _is_new = await services.sessions.resolve(request)
    profile = await services.repository.profile(
        visitor["id"],
        recent_limit=recent_limit,
        recent_offset=recent_offset,
        cooldown_seconds=services.draws.cooldown_seconds,
    )
    services.sessions.set_cookie(response, token)
    payload = _serialize_profile(profile, services.catalog.snapshot)
    payload["cooldown_remaining_seconds"] = profile["cooldown_remaining_seconds"]
    return payload


@router.get("/me/report")
async def get_personal_report(request: Request, response: Response) -> dict:
    services = _services(request)
    response.headers["Cache-Control"] = "no-store"
    visitor, token, _is_new = await services.sessions.resolve(request)
    profile = await services.repository.profile(visitor["id"], recent_limit=0)
    services.sessions.set_cookie(response, token)
    return _serialize_profile(profile, services.catalog.snapshot)


@router.get("/me/stats")
async def get_personal_stats(request: Request, response: Response) -> dict:
    services = _services(request)
    response.headers["Cache-Control"] = "no-store"
    visitor, token, _is_new = await services.sessions.resolve(request)
    profile = await services.repository.profile(
        visitor["id"], recent_limit=0, ranking_limit=10
    )
    snapshot = services.catalog.snapshot
    services.sessions.set_cookie(response, token)
    return {
        "total_draws": profile["draw_count"],
        "random_draws": profile["random_draw_count"],
        "akito_top": [
            {**item, "avatar_url": snapshot.avatar_for("akito", item["name"])}
            for item in profile["akito_top"]
        ],
        "toya_top": [
            {**item, "avatar_url": snapshot.avatar_for("toya", item["name"])}
            for item in profile["toya_top"]
        ],
        "pair_top": [
            {
                **item,
                "akito_avatar_url": snapshot.avatar_for("akito", item["akito_name"]),
                "toya_avatar_url": snapshot.avatar_for("toya", item["toya_name"]),
            }
            for item in profile["pair_top"]
        ],
        "cooking_pair_top": [
            {
                **item,
                "akito_avatar_url": snapshot.avatar_for("akito", item["akito_name"]),
                "toya_avatar_url": snapshot.avatar_for("toya", item["toya_name"]),
            }
            for item in profile["cooking_pair_top"]
        ],
    }


@router.delete("/me/history")
async def delete_history(request: Request, response: Response) -> dict:
    services = _services(request)
    visitor, token, _is_new = await services.sessions.resolve(request)
    await services.repository.clear_history(visitor["id"])
    services.stats_cache.invalidate()
    services.sessions.set_cookie(response, token)
    return {"cleared": True, "visitor": {"created_at": visitor["created_at"]}}
