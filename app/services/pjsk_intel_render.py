"""国服情报图。使用 AkitoBot 的深色徽标与橙蓝配色，所有素材只读本地缓存。"""

from __future__ import annotations

import base64
import io
import math
import re
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps


TOPICS = {
    "card": ("卡面图鉴", "CARDS", "看卡"),
    "new_card": ("新增卡面", "NEW CARDS", "看新卡"),
    "gacha": ("卡池情报", "GACHA", "看卡池"),
    "music": ("歌曲情报", "MUSIC", "看歌"),
    "pack": ("礼包与付费商品", "SHOP", "看礼包"),
    "event": ("活动与奖励", "EVENTS", "看活动"),
    "other": ("其他变更", "UPDATES", "看其他"),
    "correction": ("内容修正", "REVISIONS", "看修正"),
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
HEADER, FOOTER, PAD, GAP, MAX_HEIGHT = 242, 116, 48, 18, 4700


@lru_cache(maxsize=48)
def _font(directory: Path, size: int, bold: bool):
    face = "Bold" if bold else "Regular"
    return ImageFont.truetype(str(directory / f"NotoSansSC-{face}.otf"), size)


@lru_cache(maxsize=1)
def _brand():
    path = Path(__file__).with_name("akito_brand.png")
    if path.is_file():
        with Image.open(path) as image:
            return ImageOps.contain(image.convert("RGBA"), (255, 102), Image.Resampling.LANCZOS)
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
        draw.rounded_rectangle((left, top, left + self.w - 1, top + height - 1), 24, SURFACE, LINE, 2)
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


def _card(p, item, number, grid):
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
            # 生日卡没有特训图，利用空余位置标出关联卡池和首次开放时间。
            y += 9
            p.box(20, y, p.w - 40, 1, LINE)
            y += 9
            for line in item.get("details", []):
                if line.startswith("精选于 "):
                    y = p.lines(20, y, line[4:], p.w - 40, 24, DIM, leading=7)
                if line.startswith("开放时间："):
                    y = p.lines(20, y, line[5:15], p.w - 40, 25, COOL, True)
    p.h = y + 19


def _levels(p, y, line, *, left=None):
    levels = re.findall(r"([A-Z]+) (\d+)", line)
    compact = left is not None
    left = left if compact else 30
    step = (p.w - left - (12 if compact else 20)) // len(levels)
    h, gap, pad = (43, 8, 9) if compact else (58, 13, 12)
    for i, (name, lv) in enumerate(levels):
        x = left + i * step
        p.box(x, y, step - gap, h, "#171C26", 10)
        p.label(x + pad, y + h // 2, name, 21 if compact else 23, LEVELS[name], True)
        p.label(x + step - gap - pad, y + h // 2, lv, 27 if compact else 31, INK, True, "rm")
    return y + h + 3


_LEVEL_LINE = re.compile(r"(?:(?:EASY|NORMAL|HARD|EXPERT|MASTER|APPEND) \d+\s*)+")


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
        title = "更新 · " + title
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
        y = p.lines(left, y, "   ·   ".join(meta), width, 26, SUB, leading=9)
    for line in lines:
        if line == date or line in meta:
            continue
        if _LEVEL_LINE.fullmatch(line):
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
    # 两列分别放活动和首发招募。两侧独立换行，下一行从较高一侧下方开始。
    left, right = 150, p.w // 2 + 50
    p.label(left, y + 15, "活动", 24, DIM, True)
    p.label(right, y + 15, "卡池", 24, DIM, True)
    y += 39
    for line in lines:
        tag, _, value = line.partition("：")
        event, _, pool = value.partition("  /  ")
        p.box(30, y + 2, 93, 42, "#303D54", 11)
        p.label(76, y + 22, tag, 26, COOL, True, "mm")
        y = max(
            p.lines(left, y, event, right - left - 26, 31, INK, True),
            p.lines(right, y, pool, p.w - right - 30, 31, INK, True),
        ) + 10
    return y


def _pickups(p, y, line, pictures):
    labels = line.removeprefix("精选：").split("、")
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
        if len(parts) == 3:
            p.label(x, top + 19, parts[1], 30, INK, True)
            p.label(x + width - 3, top + 19, parts[0], 23, WARM, True, "rm")
            top += 42
            label = parts[2]
        bottom = max(bottom, p.lines(x, top, label, width, 27, SUB, leading=9))
    p.box(30, bottom + 16, p.w - 60, 2, LINE)
    return bottom + 33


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


def _entry(p, item, n):
    kind = item["entity_type"]
    lines = [s.replace("（北京时间）", "") for s in item.get("details") or [] if s]
    art = item.get("images") or []
    x, y, bottom = 30, 24, 0
    if art:
        w, h = {"music": (216, 216), "billing_pack": (268, 140), "gacha": (268, 127)}.get(kind, (258, 159))
        p.art(art[0], x, 30, w, h, 16, "white" if kind in ("billing_pack", "gacha") else "#191C26")
        x += w + 30
        bottom = 30 + h
    width = p.w - x - 30
    # 右侧序号始终与第一行标题分区，长名称自动换行。
    p.label(p.w - 30, y + 26, f"{n:02d}", 31, WARM, True, "rm")
    title = item["title"]
    if item.get("change_type") == "updated" and kind != "correction":
        title = "更新 · " + title
    size = 40
    if kind == "gacha":
        while size > 31 and _font(p.fonts, size, True).getlength(title) > width - 85:
            size -= 1
    y = p.lines(x, y, title, width - 85, size, INK, True) + 8
    dates = [s for s in lines if " ～ " in s or s.startswith(("开放时间：", "上架：", "截止：", "限时开放"))]
    if kind == "billing_pack":
        costs = [s for s in lines if s.startswith(("¥", "价格：", "配置价：", "兑换：", "限购", "售价："))]
        if costs:
            y = p.lines(x, y, "   ·   ".join(costs).removeprefix("配置价："), width, 30, WARM, True)
        lines = [s for s in lines if s not in costs and s != "礼包"]
        if len(dates) == 2 and dates[0].startswith("上架：") and dates[1].startswith("截止："):
            lines = [s for s in lines if s not in dates]
            dates = [dates[0][3:] + " ～ " + dates[1][3:]]
    lines = [s for s in lines if s not in dates]
    for line in dates:
        y = p.lines(x, y, line, width, 30, COOL, True)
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
    y = max(y, bottom)
    if lines:
        y += 20
        if kind != "music":
            p.box(30, y, p.w - 60, 2, LINE)
            y += 17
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
        elif kind == "gacha" and line.startswith("范围："):
            y = p.lines(30, y, line[3:], p.w - 60, 28, SUB) + 8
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
    if not dates and not lines and item.get("summary"):
        y = p.lines(x, y, item["summary"], width, 30, SUB)
    p.h = y + 26


def _sheet(category, payload, fonts, rows, width, sheet, count):
    title, en, cmd = TOPICS[category]
    preview = payload["source"] == "preview:sc"
    page = payload["page"]
    if page and category in ("card", "new_card"):
        title = "卡面详情"
    height = HEADER + sum(h + GAP for _, h in rows) + FOOTER - GAP
    image = _gradient().resize((width, height), Image.Resampling.BILINEAR)
    draw = ImageDraw.Draw(image)

    def text(x, y, value, size, color=INK, anchor="lm"):
        draw.text((x, y), value, color, _font(fonts, size, True), anchor)

    text(PAD, 53, "A K I T O B O T     /     P J S K     •     " + en, 24, WARM)
    text(PAD - 3, 125, title, 62)
    text(PAD + len(title) * 62 + 28, 132, f"{payload['total']} 项", 33, COOL)
    version = "预告" if preview else payload["version"]
    edition = "国服资源预告" if preview else ("国服更新   /   " + version if version else "国服更新")
    if category == "card" and not page and not preview:
        picks = sum(o["change_type"] == "featured" for o in payload["items"])
        added = sum(
            o["change_type"] == "added" and not o["entity_id"].startswith("preview:")
            for o in payload["items"]
        )
        edition += f"   /   新增 {added}  ·  卡池精选 {picks}"
    if page:
        edition += f"   /   第 {page} 页，共 {payload['pages']} 页"
    elif count > 1:
        edition += f"   /   第 {sheet} 张，共 {count} 张"
    text(PAD, 192, edition, 28, SUB)
    logo = _brand()
    if logo:
        image.paste(logo, (width - PAD - logo.width, 54), logo)
    text(width - PAD, 192, "北京时间   UTC+8", 25, DIM, "rm")
    for x in range(PAD, width - PAD):
        c = _mix((247, 146, 75), (101, 165, 255), (x - PAD) / (width - 2 * PAD))
        draw.line((x, 219, x, 221), c)
    top = HEADER
    for panels, height in rows:
        for i, panel in enumerate(panels):
            panel.draw(image, PAD + i * (panel.w + GAP), top, height)
        top += height + GAP
    if page and page < payload["pages"]:
        hint = "下一页   " + " ".join(filter(None, [cmd, version, str(page + 1)]))
    elif not page and category in ("card", "new_card"):
        hint = f"查看大图   {cmd} " + (version + " " if version else "") + "1"
    elif not page and payload["pages"] > 1:
        hint = "分批查看   " + " ".join(filter(None, [cmd, version, "1"]))
    else:
        hint = "查看往期   国服更新记录"
    text(PAD, top + 35, hint, 30, WARM)
    extra = {
        "pack": "配置价格以游戏内为准",
        "card": "同一卡面上方特训前，下方特训后",
        "new_card": "同一卡面上方特训前，下方特训后",
    }.get(category, "AKITOBOT   /   国服情报")
    text(width - PAD, top + 35, extra, 25, DIM, "rm")
    output = io.BytesIO()
    image.save(output, "JPEG", quality=89, subsampling=0)
    if output.tell() > 2500 * 1024:
        output = io.BytesIO()
        image.save(output, "JPEG", quality=85)
    return output.getvalue()


def render_sheets(category, payload, fonts):
    """保持查询顺序。单条也排不下时由上层统一返回完整文字。"""
    items = payload["items"]
    if not items or not (fonts / "NotoSansSC-Regular.otf").is_file():
        return []
    grid = category in ("card", "new_card") and not payload["page"]
    cols = min(4, len(items)) if grid else 1
    width = 1520 if cols == 4 else 1250
    music_list = category == "music" and not payload["page"]
    # 限制歌曲总览的长宽比。即使一首歌有很长的标题，也要允许它独立成图。
    sheet_limit = width * 8 // 5 if music_list else MAX_HEIGHT
    if grid and cols == 1:
        grid = False
    card_width = (width - 2 * PAD - GAP * (cols - 1)) // cols
    groups, rows, height = [], [], HEADER + FOOTER
    offset = ((payload["page"] or 1) - 1) * payload["page_size"]
    for start in range(0, len(items), cols):
        panels = []
        for i, obj in enumerate(items[start : start + cols], offset + start + 1):
            panel = Panel(fonts, card_width)
            if category in ("card", "new_card"):
                _card(panel, obj, i, grid)
            elif music_list:
                _music_overview(panel, obj, i)
            else:
                _entry(panel, obj, i)
            panels.append(panel)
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
