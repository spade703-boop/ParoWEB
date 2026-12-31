"""国服与日服更新图。使用 AkitoBot 的深色徽标与橙蓝配色，所有素材只读本地缓存。"""

from __future__ import annotations

import base64
import io
import math
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps


# Disjoint sections. Furniture shares the world list.
OTHER_TOPICS = {
    "costume": ("costume",),
    "shop": ("shop",),
    "stamp": ("stamp",),
    "honor": ("honor",),
    "avatar": ("avatar", "player_frame", "penlight"),
    "profile": ("profile", "profile_background"),
    "world": ("mysekai",),
}

TOPICS = {
    "card": ("卡面图鉴", "张", "看卡"),
    "new_card": ("新增卡面", "张", "看新卡"),
    "gacha": ("卡池", "个", "看卡池"),
    "music": ("歌曲", "首", "看歌"),
    "pack": ("礼包与付费商品", "件", "看礼包"),
    "event": ("活动与奖励", "项", "看活动"),
    "other": ("其他变更", "项", "看其他"),
    "costume": ("角色服装", "组", "看服装"),
    "shop": ("商店上新", "项", "看商店"),
    "stamp": ("表情贴纸", "张", "看表情"),
    "honor": ("称号与羁绊", "组", "看称号"),
    "avatar": ("虚拟装扮与应援", "项", "看装扮"),
    "profile": ("个人资料与档案", "项", "看资料"),
    "world": ("我的「世界」更新", "项", "看世界更新"),
    "correction": ("内容修正", "项", "看修正"),
}
INK, SUB, DIM = "#FFF8EF", "#D0D3DF", "#A6ADBF"
WARM, COOL = "#FF9958", "#84BAFF"
LINE, SURFACE = "#42434E", "#232733"
LEVELS = {
    "EASY": "#69DCA5",
    "NORMAL": "#82BBFF",
    "HARD": "#FFCB6C",
    "EXPERT": "#FF8699",
    "MASTER": "#C59AFF",
    "APPEND": "#A2E3EA",
}
HEADER, FOOTER, PAD, GAP, MAX_HEIGHT = 142, 82, 40, 14, 4700


@lru_cache(maxsize=48)
def _font(directory: Path, size: int, bold: bool):
    face = "Bold" if bold else "Regular"
    return ImageFont.truetype(str(directory / f"NotoSansSC-{face}.otf"), size)


@lru_cache(maxsize=1)
def _brand():
    path = Path(__file__).with_name("akito_brand.png")
    if path.is_file():
        with Image.open(path) as image:
            return ImageOps.contain(image.convert("RGBA"), (176, 70), Image.Resampling.LANCZOS)
    return None


def _mix(a, b, fraction):
    return tuple(round(x + (y - x) * fraction) for x, y in zip(a, b))


@lru_cache(maxsize=1)
def _gradient():
    # 小尺寸颜色网格，仅在最终绘图时按版面比例放大。
    pattern = Image.new("RGB", (80, 200))
    for x in range(80):
        for y in range(200):
            u, v = x / 79, y / 199
            base = _mix((25, 22, 30), (16, 23, 32), v)
            warm = max(0, 1 - math.hypot(u, v * 3.7)) ** 2
            cool = max(0, 1 - math.hypot(1 - u, (1 - v) * 3.7)) ** 2
            pattern.putpixel((x, y), _mix(_mix(base, (91, 54, 42), warm), (32, 61, 94), cool))
    return pattern


def _art(target, data, x, y, w, h, radius, matte):
    with Image.open(io.BytesIO(base64.b64decode(data))) as source:
        pic = ImageOps.contain(source.convert("RGB"), (w, h), Image.Resampling.LANCZOS)
    frame = Image.new("RGB", (w, h), matte)
    frame.paste(pic, ((w - pic.width) // 2, (h - pic.height) // 2))
    mask = Image.new("L", frame.size)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius, fill=255)
    target.paste(frame, (x, y), mask)


class Panel:
    """先测量文字和画面高度，再把完整条目一起排入分图，避免中途切断。"""

    def __init__(self, fonts, width):
        self.fonts, self.w = fonts, width
        self.parts = []
        self.h = 0

    def box(self, x, y, w, h, color, radius=0):
        self.parts.append(("box", x, y, (w, h, color, radius)))

    def art(self, data, x, y, w, h, radius=14, matte="#191C26"):
        self.parts.append(("art", x, y, (data, w, h, radius, matte)))

    def label(self, x, y, text, size=30, color=INK, bold=False, anchor="lm"):
        self.parts.append(("text", x, y, (text, _font(self.fonts, size, bold), color, anchor)))

    def lines(self, x, y, text, width, size=32, color=SUB, bold=False, leading=13):
        font = _font(self.fonts, size, bold)
        step = size + leading
        for paragraph in text.splitlines():
            line, length = "", 0
            for word in re.findall(r"[A-Za-z0-9.:×%¥/\-]+|.", paragraph):
                for token in word if font.getlength(word) > width else (word,):
                    advance = font.getlength(token)
                    if length + advance > width and line:
                        self.label(x, y + step // 2, line, size, color, bold)
                        y += step
                        line, length = "", 0
                    if not line and token.isspace():
                        continue
                    line += token
                    length += advance
            if line:
                self.label(x, y + step // 2, line, size, color, bold)
                y += step
        return y

    def draw(self, target, left, top, height):
        draw = ImageDraw.Draw(target)
        draw.rounded_rectangle((left, top, left + self.w - 1, top + height - 1), 20, SURFACE)
        for op, x, y, args in self.parts:
            x, y = left + x, top + y
            if op == "text":
                text, font, color, anchor = args
                draw.text((x, y), text, fill=color, font=font, anchor=anchor)
            elif op == "box":
                w, h, color, radius = args
                draw.rounded_rectangle((x, y, x + w - 1, y + h - 1), radius, color)
            else:
                try:
                    _art(target, args[0], x, y, *args[1:])
                except (OSError, ValueError):
                    # 单张缓存损坏时仍保留其余卡面与文字。
                    draw.text((x + 12, y + 32), "图片待补", DIM, _font(self.fonts, 27, True), "lm")


def _card(p, item, number, grid, *, wide=False):
    pics = dict(zip(item.get("art_kinds", []), item.get("images", [])))
    keys = list(
        dict.fromkeys(
            a["kind"] for a in item.get("assets") or [] if a.get("kind") in ("card", "card_trained")
        )
    ) or ["card"]
    pad = 12 if grid else 30
    w, y = p.w - 2 * pad, pad
    title = item["title"]
    match = re.match(r"^(\d星|生日限定)\s+(\S+)\s+(.+)$", title)
    if wide and len(keys) == 1:
        art_w = p.w // 3
        art_h = round(art_w * 9 / 16)
        if keys[0] in pics:
            p.art(pics[keys[0]], pad, pad, art_w, art_h)
        else:
            p.box(pad, pad, art_w, art_h, "#181D27", 15)
            p.label(pad + art_w // 2, pad + art_h // 2, "卡面待补", 28, DIM, True, "mm")
        left = art_w + 44
        p.label(left, 61, f"{number:02d}  /  {item.get('summary') or '精选'}", 28, WARM, True)
        y = p.lines(left, 97, title, p.w - left - 20, 36, INK, True)
        for line in item.get("details", []):
            if line.startswith("开放时间："):
                y = p.lines(left, y + 12, "首发 " + line[5:15], p.w - left - 20, 26, DIM)
        p.h = max(art_h + 2 * pad, y + 22)
        return
    if not grid:
        p.label(pad, y + 20, f"{number:02d}   /   {item.get('summary') or '卡面'}", 31, WARM, True)
        y = p.lines(pad, y + 62, title, w, 49, INK, True) + 10
        for line in item.get("details") or []:
            y = p.lines(pad, y, line.replace("（北京时间）", ""), w, 33, SUB)
        y += 12
    for key in keys:
        trained = key == "card_trained"
        if not grid:
            caption = "特训后" if trained else ("特训前" if len(keys) > 1 else "卡面")
            p.label(pad, y + 36, caption, 32, COOL if trained else WARM, True)
            y += 73
        if key in pics:
            height = round(w * 9 / 16) if grid else round(w * 4 / 7)
            p.art(pics[key], pad, y, w, height, 15)
        else:
            height = 105
            p.box(pad, y, w, height, "#181D27", 15)
            p.label(p.w // 2, y + height // 2, "特训图待补" if trained else "卡面待补", 28, DIM, True, "mm")
        y += height + 7
    if grid:
        p.box(21, 21, 62, 43, "#171B26", 11)
        p.label(52, 41, f"{number:02d}", 26, INK, True, "mm")
        if item.get("change_type") == "updated":
            p.box(p.w - 105, 21, 82, 43, COOL, 10)
            p.label(p.w - 64, 41, "补图" if item.get("summary") == "补图" else "更新", 25, SURFACE, True, "mm")
        if item.get("change_type") == "added":
            p.box(p.w - 105, 21, 82, 43, WARM, 10)
            p.label(
                p.w - 64,
                41,
                "预告" if item["entity_id"].startswith("preview:") else "新卡",
                24,
                "#261E21",
                True,
                "mm",
            )
        y += 8
        if match:
            rarity, name, title = match.groups()
            p.label(20, y + 20, name, 32, INK, True)
            p.label(p.w - 18, y + 20, rarity, 25, WARM, True, "rm")
            y += 46
        y = p.lines(20, y, title, p.w - 40, 27, SUB, leading=9)
        if len(keys) == 1:
            # 同一池的生日卡不重复列招募名，来源保留在编号详情。
            for line in item.get("details", []):
                if line.startswith("开放时间："):
                    y = p.lines(20, y + 4, "首发 " + line[5:15], p.w - 40, 24, DIM)
    p.h = y + 19


def _levels(p, y, line, *, left=None):
    levels = re.findall(r"([A-Z]+) (\d+)", line)
    compact = left is not None
    left = left if compact else 30
    step = (p.w - left - (12 if compact else 20)) // len(levels)
    h = 38 if compact else 58
    for i, (name, lv) in enumerate(levels):
        x = left + i * step
        if compact:
            p.label(x, y + h // 2, name, 21, DIM, True)
            label_width = math.ceil(_font(p.fonts, 21, True).getlength(name))
            p.label(x + label_width + 10, y + h // 2, lv, 27, LEVELS[name], True)
        else:
            p.box(x, y, step - 13, h, "#171C26", 10)
            p.label(x + 12, y + h // 2, name, 23, LEVELS[name], True)
            p.label(x + step - 25, y + h // 2, lv, 31, INK, True, "rm")
    return y + h + 3


_LEVEL_LINE = re.compile(r"(?:(?:EASY|NORMAL|HARD|EXPERT|MASTER|APPEND) \d+\s*)+")


def _new_card_row(p, item, number):
    """Pair each card's two illustrations horizontally, keeping the full title."""
    pics = dict(zip(item.get("art_kinds", []), item.get("images", [])))
    trained = any(a.get("kind") == "card_trained" for a in item.get("assets", []))
    width = (p.w - 36) // 2
    height = round(width * 9 / 16)
    for i, key in enumerate(("card", "card_trained") if trained else ("card",)):
        x = 14 + i * (width + 8)
        if pics.get(key):
            p.art(pics[key], x, 14, width, height, 12)
        else:
            p.box(x, 14, width, height, "#191C26", 12)
            p.label(x + width // 2, 14 + height // 2, "卡面待补", 25, DIM, True, "mm")
    name, title = "", item["title"]
    match = re.match(r"^(\d星|生日限定)\s+(\S+)\s+(.+)$", title)
    if match:
        rarity, character, title = match.groups()
        name = character + "   " + rarity
    y = height + 24
    p.label(18, y + 21, f"{number:02d}", 27, WARM, True)
    y = p.lines(72, y, name, p.w - 90, 32, INK, True, leading=10) if name else y + 42
    date = next((line[10:21].replace("-", "/") for line in item.get("details", [])
                 if line.startswith("开放时间：")), "")
    if not trained:
        right = width + 32
        p.label(right, 14 + height // 2 - 21, "单幅卡面", 26, DIM, True)
        p.label(right, 14 + height // 2 + 22, date, 25, COOL)
    elif date and _font(p.fonts, 32, True).getlength(name) + 265 < p.w:
        p.label(p.w - 18, height + 45, date, 25, COOL, True, "rm")
    p.h = p.lines(18, y, title, p.w - 36, 29, SUB, leading=9) + 16


def _scope_strip(p, item, x, y, width, *, max_width=214):
    """Only the boundary and exception cards, never the entire lineup."""
    markers = item["scope"]["cards"]
    gap = 22
    w = min(max_width, (width - gap * (len(markers) - 1)) // len(markers))
    h = round(w * 9 / 16)
    for marker, image in zip(markers, item["scope_images"]):
        role = marker["role"]
        color = "#FF918E" if role == "不含" else COOL
        p.art(image, x, y, w, h, 10)
        p.label(x + w // 2, y + h + 23, role, 25, color, True, "mm")
        x += w + gap
    return y + h + 45


def _scope_caption(item, line):
    # The full text remains available to clients without cached art.
    count = line.split("　", 1)[0] if line.startswith("收录：") else ""
    note = item["scope"].get("note", "").replace("另含 ", "含 ")
    return "　·　".join(filter(None, (count, note)))


def _wrap_scope(text, fonts, size, width):
    """Prefer breaking between the range and exclusions, keeping card titles intact."""
    font = _font(fonts, size, False)
    lines, current = [], ""
    for part in re.split(r"(?<=，)(?=不含|另含|剔除|其中|仅含)|(?<=　)|(?<=、)(?=[^、]+「)", text):
        if current and font.getlength(current + part) > width:
            lines.append(current.rstrip("，　、"))
            current = ""
        current += part
    return "\n".join([*lines, current])


def _gacha_overview(p, item, number):
    """Overview retains the banner, period, lineup and rate. Page queries keep full terms."""
    art = item.get("images") or []
    left = 22
    if art:
        p.art(art[0], 16, 16, 290, 138, 12, "white")
        left = 328
    width = p.w - left - 22
    p.label(left, 35, f"{number:02d}", 27, WARM, True)
    title = ("更新 · " if item.get("change_type") == "updated" else "") + item["title"]
    y = p.lines(left + 53, 12, title, width - 53, 34, INK, True, leading=10)
    lines = [s.replace("（北京时间）", "") for s in item.get("details", [])]
    dates = [_date_range(s) for s in lines if " ～ " in s or s.startswith(("开放时间：", "截止："))]
    rates = [s.removeprefix("通常抽取 ").replace(" 合计 ", " ") for s in lines if s.startswith("通常抽取 ")]
    meta = "   ·   ".join(dates + rates)
    if dates and rates and _font(p.fonts, 27, True).getlength(meta) > width:
        meta = "   ·   ".join(dates) + "\n" + "   ·   ".join(rates)
    y = p.lines(left, y + 2, meta, width, 27, COOL, True, leading=9)
    for line in lines:
        if item.get("scope_images") and line.startswith(("收录：", "范围：")):
            caption = _scope_caption(item, line)
            if caption:
                y = p.lines(left, y + 2, caption, width, 27, SUB, leading=9)
            y = _scope_strip(p, item, left, y + 8, width, max_width=182)
            continue
        if line.startswith("精选："):
            labels = re.split(r"、(?=(?:\d星|生日限定)\s)", line[3:])
            names = [re.match(r"^(?:\d星|生日限定)\s+(\S+)", label) for label in labels]
            if all(names):
                members = list(dict.fromkeys(m[1] for m in names))
                line = "精选 " + "、".join(members)
                if len(members) < len(labels):
                    line += f"（共 {len(labels)} 张）"
        elif not line.startswith(("自选：", "收录：", "范围：")):
            continue
        size = 28
        while size > 25 and _font(p.fonts, size, False).getlength(line) > width:
            size -= 1
        if line.startswith(("范围：", "收录：")):
            line = _wrap_scope(line, p.fonts, size, width)
        if line.startswith("精选 ") and _font(p.fonts, size, False).getlength(line) > width:
            names = line[3:].split("、")
            if len(names) > 1:
                half = (len(names) + 1) // 2
                line = "精选 " + "、".join(names[:half]) + "\n" + "、".join(names[half:])
        y = p.lines(left, y + 3, line, width, size, SUB, leading=9)
    p.h = max(y + 15, 170 if art else 0)


def _music_overview(p, item, number):
    """封面与三行文字并排。长标题或额外说明自然增高，不截断条目。"""
    images = item.get("images") or []
    left = 20
    if images:
        p.art(images[0], 16, 14, 128, 128, 13)
        left = 162
    width = p.w - left - 20
    lines = [s.replace("（北京时间）", "") for s in item.get("details") or [] if s]
    date = next((s for s in lines if re.fullmatch(r"开放时间：\d{4}-\d\d-\d\d \d\d:\d\d", s)), None)
    title = item["title"]
    if item.get("change_type") == "updated":
        title = ("补图 · " if item.get("summary") == "补图" else "更新 · ") + title
    number = f"{number:02d}"
    p.label(left, 34, number, 28, WARM, True)
    indent = math.ceil(_font(p.fonts, 28, True).getlength(number)) + 15
    title_width = width - indent
    if date:
        value = date.removeprefix("开放时间：")
        p.label(p.w - 20, 34, value, 27, COOL, True, "rm")
        title_width -= math.ceil(_font(p.fonts, 27, True).getlength(value)) + 20
    y = p.lines(left + indent, 12, title, title_width, 35, INK, True, leading=9)
    meta = [s for s in lines if s.startswith(("作曲：", "演唱版本："))]
    if meta:
        y = p.lines(left, y, "   ·   ".join(meta), width, 22, SUB, leading=13)
    for line in lines:
        if line == date or line in meta:
            continue
        if line.startswith("限时开放"):
            y = p.lines(left, y, _date_range(line), width, 26, COOL, leading=8)
        elif _LEVEL_LINE.fullmatch(line):
            y = _levels(p, y + 6, line, left=left)
        else:
            y = p.lines(left, y, line, width, 27, SUB, leading=8)
    if not lines and item.get("summary"):
        y = p.lines(left, y, item["summary"], width, 27, SUB, leading=8)
    p.h = max(y + 13, 156 if images else 0)


def _gacha_price(p, y, label, prices):
    """标签紧跟对应的价格，同一行可以同时有付费折扣和普通抽取。"""
    p.label(30, y + 22, label, 28, WARM, True)
    left = max(110, 50 + math.ceil(_font(p.fonts, 28, True).getlength(label)))
    x = left
    for option in prices.split(" / "):
        match = re.fullmatch(r"(.+水晶)（(仅限付费|仅限免费|免费、付费均可)）", option)
        text, badge = match.groups() if match else (option, "")
        paid = badge == "仅限付费"
        amount = math.ceil(_font(p.fonts, 30, paid).getlength(text))
        width = math.ceil(_font(p.fonts, 24, True).getlength(badge)) + 26 if badge else 0
        length = amount + (width + 15 if badge else 0)
        if x > left and x + 49 + length > p.w - 30:
            x, y = left, y + 49
        if x > left:
            p.label(x + 24, y + 22, "/", 27, DIM, False, "mm")
            x += 49
        if length > p.w - left - 30:
            y = p.lines(left, y, option, p.w - left - 30, 30, SUB) - 43
            x = p.w
            continue
        p.label(x, y + 22, text, 30, WARM if paid else SUB, paid)
        if badge:
            p.box(x + amount + 15, y + 3, width, 38, "#50352D" if paid else "#2B3D55", 10)
            p.label(x + amount + 15 + width // 2, y + 22, badge, 24, WARM if paid else COOL, True, "mm")
        x += length
    return y + 49


def _selection(p, y, lines):
    # 列按起止时间固定，缺失的一端不挪到另一列。
    bounds = {}
    for line in lines:
        tag, _, value = line.partition("：")
        event, _, pool = value.partition("  /  ")
        bounds[tag] = (event, pool)
    left, right = 150, p.w // 2 + 50
    p.label(left, y + 15, "起始", 24, DIM, True)
    p.label(right, y + 15, "截至", 24, DIM, True)
    y += 39
    start = bounds.get("起始", ("", ""))
    end = bounds.get("截至", ("", ""))
    for i, tag in enumerate(("活动", "卡池")):
        p.box(30, y + 2, 93, 42, "#303D54", 11)
        p.label(76, y + 22, tag, 26, COOL, True, "mm")
        y = max(
            p.lines(left, y, start[i] or "—", right - left - 26, 31, INK, True),
            p.lines(right, y, end[i] or "—", p.w - right - 30, 31, INK, True),
        ) + 10
    return y


def _pickups(p, y, line, pictures):
    labels = line.removeprefix("精选：").split("、")
    # 同一角色的生日系列共用一个标题，保留每张卡各自的年份或副标题。
    shared = re.match(r"生日限定 \S+ Happy (?:Birthday|Anniversary)！！", labels[0])
    if len(labels) > 1 and shared and all(s.startswith(shared[0]) and s != shared[0] for s in labels):
        y = p.lines(30, y, shared[0], p.w - 60, 29, INK, True) + 8
        labels = [s.removeprefix(shared[0]) for s in labels]
        if len(labels) != len(pictures) or not any(pictures):
            return p.lines(30, y, "  ·  ".join(labels), p.w - 60, 29, SUB) + 8
    if len(labels) != len(pictures) or not any(pictures) or len(labels) > 4:
        for label in labels:
            p.box(34, y + 15, 12, 12, WARM, 6)
            y = p.lines(64, y, label, p.w - 94, 31, INK, True)
        return y + 8
    if len(labels) == 1:
        p.art(pictures[0], 30, y, 210, 120)
        return max(y + 120, p.lines(266, y + 20, labels[0], p.w - 300, 32, INK, True)) + 18
    step = (p.w - 44) // len(labels)
    width = step - 16
    bottom = y
    for i, (label, picture) in enumerate(zip(labels, pictures)):
        x, h = 30 + i * step, min(round(width * 4 / 7), 205)
        if picture:
            p.art(picture, x, y, width, h)
        else:
            p.box(x, y, width, h, "#191C26", 14)
            p.label(x + width // 2, y + h // 2, "卡面待补", 26, DIM, True, "mm")
        parts = label.split(" ", 2)
        top = y + h + 9
        if len(parts) == 3 and re.fullmatch(r"\d星|生日限定", parts[0]):
            p.label(x, top + 19, parts[1], 30, INK, True)
            p.label(x + width - 3, top + 19, parts[0], 23, WARM, True, "rm")
            top += 42
            label = parts[2]
        bottom = max(bottom, p.lines(x, top, label, width, 27, SUB, leading=9))
    return bottom + 15


def _mission(p, y, lines):
    groups = []
    for line in lines:
        if line.startswith("奖励：") and groups:
            groups[-1][1].append(line[3:])
        else:
            groups.append((line, []))
    for i, (rule, prizes) in enumerate(groups):
        if i:
            p.box(30, y + 8, p.w - 60, 1, LINE)
            y += 16
        y = max(
            p.lines(30, y, rule, 595, 30, INK), p.lines(660, y, "、".join(prizes), p.w - 690, 29, WARM, True)
        )
    return y


def _date_range(line):
    """同日省略第二个日期，同年省略第二个年份。"""
    for prefix in ("投稿　", "限时开放　"):
        if line.startswith(prefix):
            return prefix + _date_range(line[len(prefix):])
    match = re.fullmatch(r"(\d{4}-\d\d-\d\d) (\d\d:\d\d) ～ (\d{4}-\d\d-\d\d) (\d\d:\d\d)", line)
    if not match:
        return line
    start, t1, end, t2 = match.groups()
    if start == end:
        return f"{start} {t1}–{t2}"
    if start[:4] == end[:4]:
        return f"{start} {t1} ～ {end[5:]} {t2}"
    return line


_BEIJING = timezone(timedelta(hours=8))


def _period(item):
    def stamp(value):
        if type(value) not in (int, float) or not 0 < value < 253402214400000:
            return ""
        return datetime.fromtimestamp(value / 1000, _BEIJING).strftime("%Y-%m-%d %H:%M")

    start, end = stamp(item.get("starts_at")), stamp(item.get("ends_at"))
    if start and end:
        return _date_range(f"{start} ～ {end}")
    if start or end:
        return ("起 " + start) if start else ("至 " + end)
    return "  ".join(s.replace("（北京时间）", "") for s in item.get("details") or []
                     if " ～ " in s or s.startswith(("上架：", "开放时间：", "截止：")))


def _overview_title(item):
    if item.get("change_type") == "updated":
        return ("补图 · " if item.get("summary") == "补图" else "更新 · ") + item["title"]
    return item["title"]


def _pack_overview(p, item, number):
    art = item.get("images") or item.get("decorations") or []
    lines = item.get("details") or []
    costs = [s.removeprefix("售价：").removeprefix("兑换：") for s in lines
             if s.startswith(("售价：", "兑换：", "商城价 ", "限购", "解锁等级", "价格："))
             or s.endswith(" 日元")]
    x = 18
    if art:
        p.art(art[0], x, 16, 168, 90, 11, "white")
        x += 184
    p.label(x, 34, f"{number:02d}", 26, WARM, True)
    y = p.lines(x + 48, 12, _overview_title(item), p.w - x - 64, 31, INK, True, leading=9)
    if costs:
        y = p.lines(x, y + 3, "  ·  ".join(costs), p.w - x - 16, 27, WARM, True, leading=8)
    y = max(y, 106 if art else 0)
    # Stop before storefront-only extras. Show two core items to distinguish same-price offers.
    contents = []
    for line in lines:
        if line.startswith("■公式ストア"):
            break
        if line.startswith(("・", "•")) or (not line.startswith(("兑换：", "售价：", "※")) and "×" in line):
            contents.append(line.lstrip("・• "))
    if contents:
        sample = " + ".join(contents[:2]) + (" 等" if len(contents) > 2 else "")
        y = p.lines(18, y + 2, sample, p.w - 36, 26, SUB, leading=8)
    p.h = p.lines(18, y + 5, _period(item), p.w - 36, 26, COOL, leading=8) + 12


def _event_overview(p, item, number):
    lines = item.get("details") or []
    kind = item["entity_type"]
    tag = {"login_bonus": "登录", "virtual_live": "Live", "mission": "任务",
           "event": "活动"}.get(kind, "限时")
    info = ""
    if kind == "login_bonus":
        days = sum(bool(re.match(r"第\s*\d+\s*天", s)) for s in lines)
        if days:
            info = f"{days} 天奖励"
    elif kind == "virtual_live":
        if item["title"].startswith("付费回放"):
            tag = "回放"
            info = " / ".join(s for s in lines if "水晶 ×" in s)
        else:
            info = next((s.split(" · ")[0] for s in lines if re.match(r"共 \d+ 场", s)), "")
    elif kind == "event":
        info = next((s.removeprefix("应援队伍：") for s in lines if s.startswith("应援队伍：")), "")
    else:
        info = next((s for s in lines if s.startswith(("最多可选", "个人资料装饰", "高级通行证", "生日　"))
                     or re.fullmatch(r"共 \d+ 项兑换", s)), "")
        if "项兑换" in info:
            tag = "兑换"
        if any(s.startswith("每次求签") for s in lines):
            tag = "求签"
            info = "  ·  ".join(s for s in lines if "种签文" in s or s.startswith("每次求签"))
    p.label(20, 34, f"{number:02d}", 28, WARM, True)
    p.label(20, 77, tag, 26, DIM, True)
    art = item.get("images") or []
    x = 110
    if art:
        p.art(art[0], x, 12, 152, 90, 10)
        x += 171
    y = p.lines(x, 9, _overview_title(item), p.w - x - 18, 34, INK, True, leading=10)
    meta = "   ·   ".join(filter(None, (_period(item), info)))
    if not meta and lines:
        meta = lines[0]
    y = p.lines(x, y + 3, meta, p.w - x - 18, 27, COOL, leading=9)
    p.h = max(y + 12, 114 if art else 102)


_OTHER_TAGS = {
    "costume": "服装", "mysekai": "世界", "shop": "商店", "stamp": "表情",
    "honor": "称号", "profile_background": "背景", "profile": "资料",
    "player_frame": "头像框", "avatar": "装扮", "penlight": "应援棒",
}


def _other_variants(items):
    # Only combine adjacent size variants. Keep the original numbers for detail lookups.
    rows = []
    for number, obj in enumerate(items, 1):
        match = re.fullmatch(r"(.+)/([SML])", obj["title"]) if obj["entity_type"] == "mysekai" else None
        if match:
            base, size = match.groups()
            key = (base, obj.get("change_type"), obj.get("starts_at"), obj.get("ends_at"))
            if rows and rows[-1].get("_size_key") == key and size not in rows[-1]["_sizes"]:
                last = rows[-1]
                last["_sizes"].append(size)
                last["title"] = base + " · " + "/".join(last["_sizes"])
                last["_last"] = number
                continue
            obj = dict(obj, _size_key=key, _sizes=[size])
        rows.append(dict(obj, _first=number))
    return rows


def _other_overview(p, item):
    tag = _OTHER_TAGS.get(item["entity_type"], "其他")
    number = f"{item['_first']:02d}"
    if "_last" in item:
        number += f"–{item['_last']:02d}"
    p.label(14, 35, number, 24, WARM, True)
    title = _overview_title(item).removeprefix("[スタンプ]").removeprefix("个人资料 · ")
    if " · アナザーボーカルver. · " in title:
        title = title.replace(" · アナザーボーカルver. · ", " · ")
        tag = "演唱"
    if "_last" in item:
        title = title.replace("リミテッドスタイル ", "限定 ").replace("のぬいぐるみ", "玩偶")
    tag_x = max(96, 24 + math.ceil(_font(p.fonts, 24, True).getlength(number)))
    p.label(tag_x, 35, tag, 25, COOL, True)
    art = (item.get("images") or [])[:3]
    right = p.w - 14 - 66 * len(art)
    for i, picture in enumerate(art):
        p.art(picture, right + i * 66, 9, 60, 60, 9, "white")
    x = tag_x + 86
    size = 30
    while size > 27 and _font(p.fonts, size, True).getlength(title) > right - x - 6:
        size -= 1
    y = p.lines(x, 14, title, right - x - 6, size, INK, True, leading=10)
    p.h = max(y + 13, 78 if art else 67)


def _illustrated_row(p, item, n):
    """Align the title with the thumbnail, even when the caption wraps."""
    size = 186
    left = 94 + size + 28
    title = _overview_title(item).removeprefix("[スタンプ]")
    width = p.w - left - 28
    end = p.lines(left, 0, title, width, 36, INK, True, leading=12)
    center = max(size // 2 + 16, end // 2 + 16)
    shift = center - end // 2
    p.parts = [(op, x, y + shift, args) for op, x, y, args in p.parts]
    p.label(22, center, f"{n:02d}", 28, WARM, True)
    p.art(item["images"][0], 94, center - size // 2, size, size, 16, "white")
    y = center + end // 2 + 5
    for line in item.get("details") or []:
        if line and line != item["title"]:
            y = p.lines(left, y, line.replace("（北京时间）", ""), width, 27, SUB, leading=10)
    p.h = max(y, center + size // 2) + 16


def _catalog_row(p, item, n):
    """Keep acquisition, prices and dates on distinct lines."""
    kind = item["entity_type"]
    title = _overview_title(item)
    details = [s.replace("（北京时间）", "") for s in item.get("details") or [] if s]
    p.label(22, 39, f"{n:02d}", 28, WARM, True)
    x, width = 86, p.w - 112
    y = p.lines(x, 15, title, width, 34, INK, True, leading=11)
    if kind == "costume":
        fields = []
        for line in details:
            if line.startswith(("部位：", "稀有度：")):
                continue
            if line.startswith("服装："):
                outfits = re.split(r"(?<=）)、", line[3:])
                for outfit in outfits:
                    fit = re.fullmatch(r"(.+)（(男性服装|女性服装|通用服装)）", outfit)
                    if fit:
                        name, label = fit.groups()
                        outfit = label if name == item["title"] else f"{label}　·　{name}"
                    elif outfit.startswith(item["title"] + "（") and outfit.endswith("）"):
                        outfit = "适用：" + outfit[len(item["title"]) + 1:-1]
                    elif "（" in outfit and outfit.endswith("）"):
                        name, characters = outfit[:-1].rsplit("（", 1)
                        fields.append(name)
                        outfit = "适用：" + characters
                    fields.append(outfit)
            else:
                fields.append(line)
    elif kind == "shop":
        fields = []
        for line in details:
            if line.startswith("商店：") and any(s.startswith("售价：") for s in details):
                continue
            fields.extend(re.split(
                r" · (?=开放时间：|上架：|\d{4}-\d\d-\d\d )", line))
        shop = next((s[3:] for s in details if s.startswith("商店：")), "")
        if shop:
            fields = [shop + "　·　" + s if s.startswith("售价：") else s for s in fields]
    else:
        fields = details
    for line in fields:
        if kind == "honor" and " · " in line:
            name, requirement = line.split(" · ", 1)
            if not title.endswith(" · " + name):
                y = p.lines(x, y + 9, name, width, 30, INK, True, leading=10)
            line = requirement
        stamp = line.startswith(("上架：", "截止：", "开放时间：")) or re.match(r"^\d{4}-\d\d-\d\d ", line)
        text = _date_range(line) if stamp else line
        size = 28
        while size > 25 and _font(p.fonts, size, False).getlength(text) > width:
            size -= 1
        if _font(p.fonts, size, False).getlength(text) > width:
            size = 28
            if kind == "costume" and text.startswith("获取：["):
                text = text.replace("]", "]\n", 1)
            if kind == "shop":
                text = text.replace("　·　售价：", "\n售价：")
        y = p.lines(x, y + 3, text, width, size, COOL if stamp else SUB, leading=10)
    p.h = y + 16


def _other_row(p, item, n):
    """无配图的装扮、家具和商店条目用紧凑文字行，长说明自动换行。"""
    title = item["title"]
    details = [s.replace("（北京时间）", "") for s in item.get("details") or [] if s and s != title]
    if item["entity_type"] == "shop":
        details = [s.removeprefix("商店：") for s in details]
    if not details and item.get("summary") not in (None, "", title, "资源预告"):
        details = [item["summary"]]
    if item.get("change_type") == "updated":
        title = ("补图 · " if item.get("summary") == "补图" else "更新 · ") + title
    p.label(24, 37, f"{n:02d}", 27, WARM, True)
    x = 92
    width = p.w - x - 24
    if len(details) == 1 and len(details[0]) <= 6 and "\n" not in details[0]:
        p.label(p.w - 24, 37, details[0], 27, DIM, True, "rm")
        width -= math.ceil(_font(p.fonts, 27, True).getlength(details[0])) + 18
        details = []
    y = p.lines(x, 15, title, width, 33, INK, True, leading=11)
    if details:
        y = p.lines(x, y + 3, "  ·  ".join(details), width, 28, SUB, leading=10)
    p.h = y + 16


def _entry(p, item, n):
    kind = item["entity_type"]
    lines = [s.replace("（北京时间）", "") for s in item.get("details") or [] if s]
    art = item.get("images") or []
    x, y, bottom = 30, 24, 0
    if kind == "profile" and len(art) > 1:
        p.label(p.w - 30, y + 26, f"{n:02d}", 31, WARM, True, "rm")
        y = p.lines(30, y, item["title"], p.w - 145, 40, INK, True) + 10
        cols = 8
        step = (p.w - 60) // cols
        for i, picture in enumerate(art):
            p.art(picture, 30 + i % cols * step, y + i // cols * step, step - 8, step - 8, 10, "white")
        y += math.ceil(len(art) / cols) * step
        p.h = p.lines(30, y + 8, " · ".join(lines), p.w - 60, 26, SUB) + 22
        return
    if art:
        w, h = {"stamp": (180, 180), "music": (216, 216), "billing_pack": (268, 140), "gacha": (268, 127)}.get(kind, (258, 159))
        p.art(art[0], x, 30, w, h, 16, "white" if kind in ("billing_pack", "gacha") else "#191C26")
        x += w + 30
        bottom = 30 + h
    width = p.w - x - 30
    # 右侧序号始终与第一行标题分区，长名称自动换行。
    p.label(p.w - 30, y + 26, f"{n:02d}", 31, WARM, True, "rm")
    title = item["title"]
    if item.get("change_type") == "updated" and kind != "correction":
        title = ("补图 · " if item.get("summary") == "补图" else "更新 · ") + title
    size = 40
    if kind == "gacha":
        while size > 31 and _font(p.fonts, size, True).getlength(title) > width - 85:
            size -= 1
    y = p.lines(x, y, title, width - 85, size, INK, True) + 8
    dates = [s for s in lines if " ～ " in s or s.startswith(("开放时间：", "上架：", "截止：", "限时开放"))]
    if kind == "billing_pack":
        costs = [s for s in lines if s.startswith(("商城价 ¥", "兑换：", "限购", "售价："))]
        if costs:
            y = p.lines(x, y, "   ·   ".join(costs), width, 30, WARM, True)
        lines = [s for s in lines if s not in costs and s != "礼包"]
        if len(dates) == 2 and dates[0].startswith("上架：") and dates[1].startswith("截止："):
            lines = [s for s in lines if s not in dates]
            dates = [dates[0][3:] + " ～ " + dates[1][3:]]
    lines = [s for s in lines if s not in dates]
    for line in dates:
        y = p.lines(x, y, _date_range(line), width, 30, COOL, True)
    if kind == "gacha":
        for line in lines[:]:
            if line.startswith("自选："):
                y = p.lines(x, y, line[3:], width, 31, WARM, True)
                lines.remove(line)
    if kind == "music":
        for line in lines[:]:
            if line.startswith(("作曲：", "演唱版本：")):
                y = p.lines(x, y, line, width, 29, SUB)
                lines.remove(line)
    if kind == "login_bonus" and len(lines) == 1 and lines[0].startswith("奖励："):
        y = p.lines(x, y + 3, lines.pop(), width, 30, SUB)
    y = max(y, bottom)
    if lines and (art or dates):
        y += 15
    if kind == "billing_pack" and len(lines) > 1:
        grouped, current = [], ""
        for name in lines:
            joined = current + "   ·   " + name if current else name
            if current and _font(p.fonts, 31, False).getlength(joined) > p.w - 60:
                grouped.append(current)
                current = name
            else:
                current = joined
        lines = grouped + [current]
    if kind == "mission" and any(s.startswith("奖励：") for s in lines):
        y = _mission(p, y, lines)
        lines = []
    if kind == "gacha":
        ends = [s for s in lines if s.startswith(("起始：", "截至："))]
        if ends:
            y = _selection(p, y, ends)
            lines = [s for s in lines if s not in ends]
    for line in lines:
        if _LEVEL_LINE.fullmatch(line):
            y = _levels(p, y, line)
        elif line.startswith("精选："):
            y = _pickups(p, y, line, item.get("pick_images", []))
        elif kind == "gacha" and item.get("scope_images") and line.startswith(("范围：", "收录：")):
            caption = _scope_caption(item, line)
            if caption:
                y = p.lines(30, y, caption, p.w - 60, 28, SUB)
            y = _scope_strip(p, item, 30, y + 8, p.w - 60, max_width=256) + 8
        elif kind == "gacha" and line.startswith(("范围：", "收录：")):
            text = _wrap_scope(line.removeprefix("范围："), p.fonts, 28, p.w - 60)
            y = p.lines(30, y, text, p.w - 60, 28, SUB) + 8
        elif kind == "gacha" and line.startswith(("不含：", "未入选：")):
            y = p.lines(30, y, line, p.w - 60, 28, WARM) + 8
        elif kind == "gacha" and (cost := re.match(r"^(单抽|十连|\d+ 连)：(.+)$", line)):
            y = _gacha_price(p, y, cost[1], cost[2])
        elif line.startswith(("单抽：", "十连：", "附赠：", "奖励：")):
            p.label(30, y + 21, line[:2], 28, WARM, True)
            y = p.lines(110, y, line[3:], p.w - 140, 30, SUB) + 3
        elif day := re.match(r"^(第 \d+ 天)\s+(.+)", line):
            p.label(30, y + 21, day[1], 27, WARM, True)
            y = p.lines(160, y, day[2], p.w - 190, 30, SUB) + 7
        else:
            y = p.lines(30, y, line, p.w - 60, 31, INK if kind == "mission" else SUB) + 3
    if item.get("decorations") and (kind == "billing_pack" or not art):
        for i, icon in enumerate(item["decorations"][:8]):
            p.art(icon, 30 + 112*i, y + 10, 100, 92, 10, "white")
        y += 105
    if not item.get("details") and item.get("summary") and item["summary"] not in (title, "资源预告", "补图", "配置更新"):
        y = p.lines(x, y, item["summary"], width, 30, SUB)
    p.h = y + 26


def _sheet_heading(category, payload, sheet, count):
    title, unit, _ = TOPICS[category]
    preview = payload["source"] == "preview:sc"
    page = payload["page"]
    total = payload["total"]
    quantity = f"{total} {unit}"
    edition = "国服资源预告 · 待确认" if preview else (("日服 " if payload["source"] == "master:jp" else "国服 ") + payload["version"]).rstrip()
    if page and category in ("card", "new_card"):
        title = "卡面详情"
    if category == "card" and not page and not preview:
        pending = sum(o["entity_id"].startswith("preview:") for o in payload["items"])
        updated = sum(o.get("change_type") == "updated" for o in payload["items"])
        picks = sum(o["change_type"] == "featured" for o in payload["items"])
        amounts = (("新卡", total - picks - pending - updated), ("精选", picks), ("补充", updated), ("预告", pending))
        quantity = "  ·  ".join(f"{name} {n}" for name, n in amounts if n)
    if not preview:
        edition += "   ·   北京时间"
    if page and payload["pages"] > 1:
        edition += f"   ·   第 {page}/{payload['pages']} 页"
    if count > 1:
        edition += f"   ·   第 {sheet}/{count} 张"
    return title, quantity, edition


def other_sections(payload):
    prefix = "日服" if payload["source"] == "master:jp" else ""
    suffix = payload.get("query_version", "")
    sections = []
    for category, kinds in OTHER_TOPICS.items():
        items = [o for o in payload["items"] if o["entity_type"] in kinds]
        if not items:
            continue
        title, _, command = TOPICS[category]
        examples = list(dict.fromkeys(o["title"].removeprefix("[スタンプ]").removeprefix("个人资料 · ")
                                      .replace(" · アナザーボーカルver. · ", " · ") for o in items))
        example = "、".join(examples[:2])
        if len(example) > 32:
            example = examples[0]
        if len(example) > 32:
            example = example[:31] + "…"
        elif len(examples) > 2 or (len(examples) > 1 and example == examples[0]):
            example += " 等"
        section = dict(command=(prefix + command + " " + suffix).strip(), count=len(items),
                       title=title, example=example)
        if category == "world":
            furniture = sum(o["entity_id"].startswith("mysekai_fixture:") for o in items)
            if furniture:
                section["example"] = f"家具 {furniture} 件"
                if len(items) > furniture:
                    section["example"] += f"、其他更新 {len(items) - furniture} 项"
        sections.append(section)
    return sections


def _directory(payload, fonts):
    width = 1160
    rows = []
    for section in payload["sections"]:
        panel = Panel(fonts, width - 2 * PAD)
        y = panel.lines(24, 15, section["command"], panel.w - 190, 38, WARM, True)
        panel.label(panel.w - 26, 42, f"{section['count']} 项", 32, COOL, True, "rm")
        panel.h = panel.lines(24, y + 8, section["title"] + "   ·   " + section["example"],
                              panel.w - 48, 27, SUB, leading=10) + 17
        rows.append(([panel], panel.h))
    return [_sheet("other", payload, fonts, rows, width, 1, 1)]


def _sheet_footer(category, payload):
    cmd = ("日服" if payload["source"] == "master:jp" else "") + TOPICS[category][2]
    version = "预告" if payload["source"] == "preview:sc" else payload.get("query_version", payload["version"])
    if category == "other" and payload.get("sections"):
        return "发送橙色指令查看对应分类", ""
    page, pages = payload["page"], payload["pages"]
    cards = category in ("card", "new_card")
    hint = extra = ""
    if pages > 1 and (page or 0) < pages:
        action = "下一页" if page else ("查看大图" if cards else "查看详情")
        hint = action + "   " + " ".join(filter(None, [cmd, version, str((page or 0) + 1)]))
    if category == "event" and not page:
        for n, obj in enumerate(payload["items"]):
            if obj.get("fortunes"):
                stamp = version if re.fullmatch(r"\d+(?:\.\d+)+", version) else ""
                hint = "查看签文   " + " ".join(filter(None, (cmd, stamp, str(n // payload["page_size"] + 1))))
                break
    if category == "pack" and any(
        s.startswith("商城价 ¥") for o in payload["items"] for s in o.get("details") or []
    ):
        extra = "商城价以官方商城结算为准"
    elif cards and not page and len(payload["items"]) > 1 and any(
        a.get("kind") == "card_trained" for o in payload["items"] for a in o.get("assets") or []
    ):
        side_by_side = category == "new_card" and payload["source"] != "preview:sc"
        extra = "左侧特训前，右侧特训后" if side_by_side else "上方特训前，下方特训后"
    return hint, extra


def _sheet(category, payload, fonts, rows, width, sheet, count):
    title, quantity, edition = _sheet_heading(category, payload, sheet, count)
    hint, extra = _sheet_footer(category, payload)
    footer = FOOTER if hint or extra else 32
    height = HEADER + sum(h + GAP for _, h in rows) + footer - GAP
    image = _gradient().resize((width, height), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(image)

    def text(x, y, value, size, color=INK, anchor="lm"):
        draw.text((x, y), value, color, _font(fonts, size, True), anchor)

    text(PAD - 2, 52, title, 52)
    text(PAD + len(title) * 52 + 24, 58, quantity, 30, WARM)
    text(PAD, 104, edition, 26, DIM)
    logo = _brand()
    if logo:
        image.paste(logo, (width - PAD - logo.width, (HEADER - logo.height) // 2), logo)
    top = HEADER
    for panels, height in rows:
        for i, panel in enumerate(panels):
            panel.draw(image, PAD + i * (panel.w + GAP), top, height)
        top += height + GAP
    if hint:
        text(PAD, top + 24, hint, 28, WARM)
    if extra:
        text(width - PAD, top + 24, extra, 25, DIM, "rm")
    output = io.BytesIO()
    image.save(output, "JPEG", quality=89, subsampling=0)
    if output.tell() > 2500 * 1024:
        output = io.BytesIO()
        image.save(output, "JPEG", quality=85)
    return output.getvalue()


def _fortune_panels(rows, entries, fonts, width):
    # 每个组合一块，正文不混入活动总数及分页。
    units = {}
    for entry in entries:
        units.setdefault(entry["unit"], []).append(entry)
    for unit, draws in units.items():
        p = Panel(fonts, width)
        y = p.lines(30, 20, unit + " · 签文", width-60, 36, INK, True)
        for draw in draws:
            y += 13
            p.label(30, y+20, draw["fortune"], 29, WARM, True)
            for i, line in enumerate(draw["lines"]):
                y = p.lines(155, y, line, width-185, 28 if i == 0 else 25, INK if i == 0 else SUB, leading=10)
        p.h = y + 22
        rows.append(([p], p.h))


def _numbered_rows(items, offset, cols, *, group_picks):
    """分池换行。共用卡保留一个详情编号，在每个来源池下都可找到。"""
    groups = {}
    for number, obj in enumerate(items, offset + 1):
        names = []
        if group_picks and obj.get("change_type") == "featured":
            names = [s.removeprefix("精选于 ") for s in obj.get("details", []) if s.startswith("精选于 ")]
            if not names:
                names = ["精选成员"]
        for name in dict.fromkeys(names or [""]):
            groups.setdefault(name, []).append((number, obj))
    for name, members in groups.items():
        if name and len(members) > 4:
            yield name, len(members), members
            continue
        for start in range(0, len(members), cols):
            yield name, len(members), members[start:start + cols]


def _pool_summary(fonts, width, name, members, pools):
    panel = Panel(fonts, width)
    numbers = [n for n, _ in members]
    refs = (f"{numbers[0]:02d}–{numbers[-1]:02d}" if numbers[-1] - numbers[0] + 1 == len(numbers)
            else "、".join(f"{n:02d}" for n in numbers))
    if len(refs) <= 7:
        panel.label(width - 24, 37, refs, 25, WARM, True, "rm")
        y = panel.lines(24, 14, name, width - 190, 33, INK, True)
    else:
        y = panel.lines(24, 14, name, width - 48, 33, INK, True)
        y = panel.lines(24, y, refs, width - 48, 25, WARM)
    for pool in pools:
        if pool.get("scope_images"):
            right = width // 2
            bottom = _scope_strip(panel, pool, right, y + 3, width - right - 24)
            if period := _period(pool):
                y = panel.lines(24, y, period, right - 48, 28, COOL, True)
            for line in pool.get("details") or []:
                if line.startswith("收录："):
                    y = panel.lines(24, y + 6, _scope_caption(pool, line), right - 48, 28, SUB)
            y = max(y, bottom)
            continue
        if period := _period(pool):
            y = panel.lines(24, y, period, width - 48, 28, COOL, True)
        for line in pool.get("details") or []:
            if line.startswith("收录："):
                text = _wrap_scope(line, fonts, 28, width - 48)
                y = panel.lines(24, y, text, width - 48, 28, SUB)
    panel.h = y + 12
    return panel


class _PoolRow:
    """池名和卡片作为一整行分页，防止标题留在上一张图。"""
    def __init__(self, fonts, width, name, count, cards):
        self.w = width
        self.heading = Panel(fonts, width)
        self.heading.label(width - 24, 37, f"{count} 张", 28, WARM, True, "rm")
        self.heading.h = self.heading.lines(24, 14, name, width - 171, 32, COOL, True) + 12
        self.cards = cards
        self.h = self.heading.h + max(card.h for card in cards)

    def draw(self, target, left, top, height):
        self.heading.draw(target, left, top, height)
        for i, card in enumerate(self.cards):
            card.draw(target, left + i * (card.w + GAP), top + self.heading.h, height - self.heading.h)


def render_sheets(category, payload, fonts):
    """保持查询顺序。单条也排不下时由上层统一返回完整文字。"""
    items = payload["items"]
    if not items or not (fonts / "NotoSansSC-Regular.otf").is_file():
        return []
    if category == "other" and payload.get("sections") and not payload["page"]:
        return _directory(payload, fonts)
    grid = category in ("card", "new_card") and not payload["page"]
    cols = min(4, len(items)) if grid else 1
    compact_cards = grid and category == "new_card" and len(items) > 1 and payload["source"] != "preview:sc"
    if compact_cards:
        cols = 2 if len(items) <= 20 else 3
    compact = (category in ("pack", "event", "world") and not payload["page"]
               and len(items) > 1 and payload["source"] != "preview:sc")
    if compact and category == "pack":
        cols = 2
    if compact and category == "world":
        items = _other_variants(items)
    width = 1520 if compact_cards or cols == 4 or (compact and cols == 2) else 1250
    music_list = category == "music" and not payload["page"]
    # 限制歌曲总览的长宽比。即使一首歌有很长的标题，也要允许它独立成图。
    sheet_limit = width * 8 // 5 if music_list and len(items) > 10 else MAX_HEIGHT
    if grid and cols == 1:
        grid = False
    card_width = (width - 2 * PAD - GAP * (cols - 1)) // cols
    groups, rows, height = [], [], HEADER + FOOTER
    offset = ((payload["page"] or 1) - 1) * payload["page_size"]
    for pool, count, members in _numbered_rows(items, offset, cols, group_picks=grid and category == "card"):
        panels = []
        if pool and count > 4:
            panels.append(_pool_summary(fonts, width - 2 * PAD, pool, members,
                                        payload.get("card_pools", {}).get(pool, [])))
            members = []
        wide = bool(pool and count == 1 and not any(
            a.get("kind") == "card_trained" for a in members[0][1].get("assets") or []
        ))
        for i, obj in members:
            panel = Panel(fonts, width - 2 * PAD if wide else card_width)
            if obj.get("entity_type") in ("stamp", "avatar", "player_frame", "penlight") and obj.get("images"):
                _illustrated_row(panel, obj, i)
            elif obj.get("entity_type") in ("costume", "shop", "honor"):
                _catalog_row(panel, obj, i)
            elif compact and category == "pack":
                _pack_overview(panel, obj, i)
            elif compact and category == "event":
                _event_overview(panel, obj, i)
            elif compact:
                _other_overview(panel, obj)
            elif compact_cards:
                _new_card_row(panel, obj, i)
            elif category == "gacha" and not payload["page"] and len(items) > 1 and payload["source"] != "preview:sc":
                _gacha_overview(panel, obj, i)
            elif category in ("card", "new_card"):
                _card(panel, obj, i, grid, wide=wide)
            elif music_list:
                _music_overview(panel, obj, i)
            elif category == "profile" and not payload["page"] and len(obj.get("images", [])) > 1:
                _entry(panel, dict(obj, details=[]), i)
            elif (category == "other" or category in OTHER_TOPICS) and not obj.get("images"):
                _other_row(panel, obj, i)
            else:
                _entry(panel, obj, i)
            panels.append(panel)
        if pool and members:
            panels = [_PoolRow(fonts, width - 2 * PAD, pool, count, panels)]
        h = max(p.h for p in panels)
        if h + HEADER + FOOTER > MAX_HEIGHT:
            return []
        if rows and height + h > sheet_limit:
            groups.append(rows)
            rows, height = [], HEADER + FOOTER
        rows.append((panels, h))
        height += h + GAP
    if rows:
        groups.append(rows)
    if category == "event" and payload["page"]:
        extra = []
        for obj in items:
            if obj.get("fortunes"):
                _fortune_panels(extra, obj["fortunes"], fonts, card_width)
        for panels, h in extra:
            if h + HEADER + FOOTER > sheet_limit:
                return []
            if not groups or sum(size + GAP for _, size in groups[-1]) + HEADER + FOOTER + h > sheet_limit:
                groups.append([])
            groups[-1].append((panels, h))
    # 尾图如果只剩一两项，向前均衡各图高度，始终保持入库顺序和单图上限。
    for i in range(len(groups) - 1, 0, -1):
        left, right = groups[i - 1], groups[i]
        left_h = sum(h + GAP for _, h in left)
        right_h = sum(h + GAP for _, h in right)
        while len(left) > 1 and left_h > right_h + left[-1][1] + GAP:
            moved = left[-1][1] + GAP
            if right_h + moved + HEADER + FOOTER - GAP > sheet_limit:
                break
            right.insert(0, left.pop())
            left_h -= moved
            right_h += moved
    result, size = [], 0
    for i, batch in enumerate(groups, 1):
        sheet = _sheet(category, payload, fonts, batch, width, i, len(groups))
        size += len(sheet)
        if size > 10 * 1024 * 1024:
            return []
        result.append(sheet)
    return result
