"""BGO 国服实装后的全站翻译同步纯函数引擎。

覆盖 Mooncell 在国服实装后的完整维护流水线：
1. 图鉴数据页（``礼装图鉴/数据``、``微件:CraftsList/data``、``指令纹章图鉴/数据``、
   ``微件:CodesList/data``）全量对齐站内中文页并清理残留日文名/链接/技能描述；
2. 历史遗留概念礼装（``|活动技能=``、``|画师=``、``|官中解说=``、``|礼装分类=``）；
3. 指令纹章国服译名同步（页内字段、移动页面/文件、反向链接与图鉴联动）；
4. 从者强化技能国服官方译名全站安全替换（跳过注释 / 原文 / 日文参数）；
5. 活动任务页（``{{活动任务}}`` / ``{{活动任务/Condition}}`` / ``{{活动任务/信息}}``）、
   ``道具一览/活动道具/*``、活动信息 ``|名称cn=`` 及活动商店/灵衣一览残留日文清理。
"""

from __future__ import annotations

import csv
import io
import json
import re
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

from wikibot.ce_cn import (
    _PROTECTED_RE,
    JP_KANA_RE,
    format_cn_illustrator,
    get_single_line_param,
    normalize_fullwidth_ascii,
    set_single_line_param,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

# 模板最内层匹配（不含嵌套大括号）
_INNER_TMPL_RE = re.compile(r"\{\{([^{}]+)\}\}")
_WIKILINK_RE = re.compile(r"\[\[([^|\[\]]+)(?:\|([^\[\]]*))?\]\]")
_REF_TAG_RE = re.compile(
    r"<ref\b[^>]*>.*?</ref\s*>|<ref\b[^/>]*/\s*>", re.DOTALL | re.IGNORECASE
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_NOWIKI_TAG_RE = re.compile(r"</?nowiki\s*>", re.IGNORECASE)
_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)

# 替换技能名时绝不可触碰的原文/日文参数行前缀
_SKIP_SKILL_LINE_RE = re.compile(
    r"(?:原文|日文名|日文名称|原文名称|显示日文名称)[ \t]*=[ \t]*$"
)

# 图鉴数据页绝不可写回的国服和谐词（若当前数据页不含则跳过覆写）
_CATALOG_CENSORED_TERMS: tuple[str, ...] = (
    "西行者",
    "萨奇",
    "雏罂",
    "重瞳",
    "吾绰",
    "祖政",
    "晋帝",
    "雾都弃子",
    "方巿",
    "丹驹",
    "周照",
    "暗匿者",
    "歌果",
    "匕见",
    "虎狼",
    "瞑生院",
    "莲偶",
    "忠贞",
    "琰女",
)


def align_event_skill_year(old_skill: str, cn_skill: str) -> str:
    """对齐活动技能中的季节活动年份（保留 Mooncell 惯用的日服年份，不随国服 +1 年）。"""
    old_years = {int(y) for y in re.findall(r"(?<!\d)(20\d{2})(?!\d)", old_skill)}
    if not old_years:
        return cn_skill

    def _fix_year(match: re.Match[str]) -> str:
        yr = int(match.group(1))
        if (yr - 1) in old_years and yr not in old_years:
            return str(yr - 1)
        return match.group(1)

    return re.sub(r"(?<!\d)(20\d{2})(?!\d)", _fix_year, cn_skill)


class CatalogUpdate(BaseModel):
    """单条图鉴数据（礼装或指令纹章）待同步的字段集合。"""

    model_config = ConfigDict(frozen=True)

    item_id: int
    name: str | None = None
    name_link: str | None = None
    des: str | None = None
    des_max: str | None = None


class CommandCodeData(BaseModel):
    """单张指令纹章的国服主数据摘要。"""

    model_config = ConfigDict(frozen=True)

    collection_no: int
    cc_id: int
    name: str
    illustrator: str = ""
    comment: str = ""


class EventMissionData(BaseModel):
    """单条活动任务的国服主数据摘要。"""

    model_config = ConfigDict(frozen=True)

    mission_id: int
    name: str
    detail: str
    started_at: int
    ended_at: int
    closed_at: int


class EventMissionCondData(BaseModel):
    """单条活动任务条件的国服主数据摘要。"""

    model_config = ConfigDict(frozen=True)

    mission_id: int
    progress_type: int
    cond_id: int
    condition_message: str
    closed_message: str = ""


# ---------------------------------------------------------------------------
# 主数据加载辅助
# ---------------------------------------------------------------------------


def _load_json(path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"找不到 FGO 主数据文件：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_command_codes(data_dir: Path) -> dict[int, CommandCodeData]:
    """加载 ``mstCommandCode.json`` 与画师/解说，按 ``collection_no`` 索引。"""
    ills = {
        int(r["id"]): str(r.get("name", ""))
        for r in _load_json(data_dir / "mstIllustrator.json")
    }
    comments: dict[int, str] = {}
    for row in _load_json(data_dir / "mstCommandCodeComment.json"):
        cid = int(row["commandCodeId"])
        text = str(row.get("comment", "")).replace("\r\n", "\n").strip()
        if text and len(text) >= len(comments.get(cid, "")):
            comments[cid] = text

    out: dict[int, CommandCodeData] = {}
    for row in _load_json(data_dir / "mstCommandCode.json"):
        cno = int(row.get("collectionNo") or 0)
        if cno <= 0:
            continue
        cc_id = int(row["id"])
        out[cno] = CommandCodeData(
            collection_no=cno,
            cc_id=cc_id,
            name=str(row.get("name", "")),
            illustrator=ills.get(int(row.get("illustratorId") or 0), ""),
            comment=comments.get(cc_id, ""),
        )
    return out


def load_event_missions(
    data_dir: Path,
) -> tuple[
    dict[int, EventMissionData],
    dict[tuple[int, int, int], EventMissionCondData],
    dict[int, dict[str, Any]],
    dict[int, str],
]:
    """加载活动任务、任务条件、道具与关卡主数据。"""
    missions: dict[int, EventMissionData] = {}
    for row in _load_json(data_dir / "mstEventMission.json"):
        mid = int(row["id"])
        missions[mid] = EventMissionData(
            mission_id=mid,
            name=str(row.get("name", "")),
            detail=str(row.get("detail", "")),
            started_at=int(row.get("startedAt") or 0),
            ended_at=int(row.get("endedAt") or 0),
            closed_at=int(row.get("closedAt") or 0),
        )

    conds: dict[tuple[int, int, int], EventMissionCondData] = {}
    for row in _load_json(data_dir / "mstEventMissionCondition.json"):
        key = (
            int(row["missionId"]),
            int(row["missionProgressType"]),
            int(row["id"]),
        )
        conds[key] = EventMissionCondData(
            mission_id=key[0],
            progress_type=key[1],
            cond_id=key[2],
            condition_message=str(row.get("conditionMessage", "")),
            closed_message=str(row.get("closedMessage", "")),
        )

    items = {int(r["id"]): r for r in _load_json(data_dir / "mstItem.json")}
    quests = {
        int(r["id"]): str(r.get("name", ""))
        for r in _load_json(data_dir / "mstQuest.json")
    }
    return missions, conds, items, quests


# ---------------------------------------------------------------------------
# Wikitext 技能说明 → 图鉴数据纯文本
# ---------------------------------------------------------------------------


def _expand_inner_template(match: re.Match[str]) -> str:
    """展开单层无嵌套的 Mooncell 行内模板为纯展示文本。"""
    raw = match.group(1)
    parts = raw.split("|")
    name = parts[0].strip()
    name_low = name.lower()

    pos: list[str] = []
    named: dict[str, str] = {}
    for part in parts[1:]:
        if "=" in part:
            k, v = part.split("=", 1)
            named[k.strip()] = v.strip()
        else:
            pos.append(part.strip())

    if name in ("特攻", "特性"):
        if named.get("隐藏"):
            return ""
        if len(pos) >= 2 and pos[1]:
            return pos[1]
        if pos and pos[0]:
            return f"〔{pos[0]}〕"
        return ""

    if name == "修正":
        return pos[0] if pos else ""

    if name_low == "ruby":
        return pos[0] if pos else ""

    if name_low in ("color", "颜色"):
        if len(pos) >= 2:
            return pos[1]
        return pos[0] if pos else ""

    if name_low in ("ja", "heimu", "黑幕"):
        return pos[0] if pos else ""

    # 未识别的模板保留原样，方便调用方校验并显式处理
    return match.group(0)


def wikitext_skill_to_plain(text: str) -> str:
    """将礼装 / 指令纹章页面 ``|持有技能=`` 中的 wikitext 转为图鉴数据纯文本。"""
    cleaned = _HTML_COMMENT_RE.sub("", text)
    cleaned = _REF_TAG_RE.sub("", cleaned)
    cleaned = _NOWIKI_TAG_RE.sub("", cleaned)

    for _ in range(5):
        updated = _INNER_TMPL_RE.sub(_expand_inner_template, cleaned)
        if updated == cleaned:
            break
        cleaned = updated

    cleaned = _WIKILINK_RE.sub(
        lambda m: (
            m.group(2).strip()
            if m.group(2) is not None and m.group(2).strip()
            else m.group(1).strip()
        ),
        cleaned,
    )
    cleaned = _BR_TAG_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def extract_ce_des_pair(skill_text: str) -> tuple[str, str]:
    """从礼装 ``|持有技能=`` 拆出 ``(des, des_max)`` 纯文本对。"""
    lines = [
        wikitext_skill_to_plain(line)
        for line in skill_text.splitlines()
        if line.strip()
    ]
    lines = [line for line in lines if line]
    if not lines:
        return "", ""
    if len(lines) == 1:
        return lines[0], ""
    return lines[0], lines[1]


def extract_cc_des(skill_text: str) -> str:
    """从指令纹章 ``|持有技能=`` 提取单行纯文本描述。"""
    lines = [
        wikitext_skill_to_plain(line)
        for line in skill_text.splitlines()
        if line.strip()
    ]
    return " ".join(line for line in lines if line)


# ---------------------------------------------------------------------------
# 图鉴数据页与微件 CSV 同步（礼装图鉴 / 指令纹章图鉴通用）
# ---------------------------------------------------------------------------


def parse_data_list_blocks(content: str) -> dict[int, dict[str, str]]:
    """解析 ``礼装图鉴/数据`` 或 ``指令纹章图鉴/数据`` 为 ``{id: {k: v}}``。"""
    out: dict[int, dict[str, str]] = {}
    for block in content.split("\n\n"):
        kv: dict[str, str] = {}
        for line in block.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        cid = kv.get("id", "")
        if cid.isdigit():
            out[int(cid)] = kv
    return out


def _replace_kv_line(block: str, key: str, value: str) -> str:
    pattern = re.compile(rf"^{re.escape(key)}=.*$", re.M)
    if pattern.search(block):
        return pattern.sub(lambda _: f"{key}={value}", block, count=1)
    return block


def sync_data_list_blocks(
    content: str, updates: Mapping[int, CatalogUpdate]
) -> tuple[str, int]:
    """按 ``CatalogUpdate`` 批量更新 ``礼装图鉴/数据`` 或 ``指令纹章图鉴/数据``。"""
    if not updates:
        return content, 0
    blocks = content.split("\n\n")
    changed = 0
    out: list[str] = []
    for block in blocks:
        m = re.match(r"^id=(\d+)\b", block.strip())
        if not m:
            out.append(block)
            continue
        cid = int(m.group(1))
        upd = updates.get(cid)
        if upd is None:
            out.append(block)
            continue
        updated = block
        if upd.name is not None:
            updated = _replace_kv_line(updated, "name", upd.name)
        if upd.name_link is not None:
            updated = _replace_kv_line(updated, "name_link", upd.name_link)
        if upd.des is not None:
            updated = _replace_kv_line(updated, "des", upd.des)
        if upd.des_max is not None:
            updated = _replace_kv_line(updated, "des_max", upd.des_max)
        if updated != block:
            changed += 1
        out.append(updated)
    return "\n\n".join(out), changed


def sync_widget_csv(
    content: str, updates: Mapping[int, CatalogUpdate]
) -> tuple[str, int]:
    """按 ``CatalogUpdate`` 批量更新 ``CraftsList/data`` 或 ``CodesList/data``。"""
    if not updates:
        return content, 0
    lines = content.splitlines(keepends=True)
    if not lines:
        return content, 0
    header = next(csv.reader([lines[0].rstrip("\r\n")]))
    try:
        id_idx = header.index("id")
        name_idx = header.index("name")
        link_idx = header.index("name_link")
    except ValueError:
        return content, 0
    des_idx = header.index("des") if "des" in header else None
    des_max_idx = header.index("des_max") if "des_max" in header else None

    changed = 0
    out_lines = [lines[0]]
    for line in lines[1:]:
        newline = (
            "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        )
        raw = line[: -len(newline)] if newline else line
        if not raw:
            out_lines.append(line)
            continue
        row = next(csv.reader([raw]))
        if len(row) <= max(id_idx, name_idx, link_idx) or not row[id_idx].isdigit():
            out_lines.append(line)
            continue
        cid = int(row[id_idx])
        upd = updates.get(cid)
        if upd is None:
            out_lines.append(line)
            continue

        new_row = list(row)
        if upd.name is not None:
            new_row[name_idx] = upd.name
        if upd.name_link is not None:
            new_row[link_idx] = upd.name_link
        if upd.des is not None and des_idx is not None and des_idx < len(new_row):
            new_row[des_idx] = upd.des
        if (
            upd.des_max is not None
            and des_max_idx is not None
            and des_max_idx < len(new_row)
        ):
            new_row[des_max_idx] = upd.des_max

        if new_row == row:
            out_lines.append(line)
            continue

        buf = io.StringIO()
        csv.writer(buf, lineterminator="").writerow(new_row)
        out_lines.append(buf.getvalue() + newline)
        changed += 1
    return "".join(out_lines), changed


def build_ce_catalog_updates(
    data_entries: Mapping[int, Mapping[str, str]],
    ce_pages: Mapping[int, tuple[str, str, str]],
) -> dict[int, CatalogUpdate]:
    """对比 ``礼装图鉴/数据`` 与各礼装正文提取结果，生成待同步集合。

    ``ce_pages`` 映射 ``collection_no -> (page_title, param_name, param_skill)``。
    仅在 ``name`` / ``name_link`` 与礼装页不一致，或 ``des`` / ``des_max`` 含日文假名
    且礼装页已有纯中文技能描述时才生成更新，不扰动已校对的中文词条。
    """
    updates: dict[int, CatalogUpdate] = {}
    for cid, kv in sorted(data_entries.items()):
        info = ce_pages.get(cid)
        if info is None:
            continue
        page_title, param_name, param_skill = info
        target_name = (
            normalize_fullwidth_ascii(param_name or page_title)
            .replace("\u3000", " ")
            .strip()
        )
        target_link = page_title

        cur_name = kv.get("name", "")
        cur_link = kv.get("name_link", "")
        cur_des = kv.get("des", "")
        cur_des_max = kv.get("des_max", "")

        new_name: str | None = None
        has_censored = any(
            term in target_name and term not in cur_name
            for term in _CATALOG_CENSORED_TERMS
        )
        if (
            cur_name.replace("\u3000", " ").strip() != target_name
            and "{{" not in target_name
            and not has_censored
        ):
            new_name = target_name

        new_link: str | None = None
        if (
            cur_link.replace("_", " ").replace("\u3000", " ").strip()
            != target_link.replace("_", " ").strip()
        ):
            new_link = target_link

        new_des: str | None = None
        new_des_max: str | None = None
        if JP_KANA_RE.search(cur_des) or JP_KANA_RE.search(cur_des_max):
            plain_des, plain_des_max = extract_ce_des_pair(param_skill)
            if (
                plain_des
                and not JP_KANA_RE.search(plain_des)
                and not JP_KANA_RE.search(plain_des_max)
                and "{{" not in plain_des
                and "{{" not in plain_des_max
            ):
                if plain_des != cur_des:
                    new_des = plain_des
                if plain_des_max != cur_des_max:
                    new_des_max = plain_des_max

        if any(v is not None for v in (new_name, new_link, new_des, new_des_max)):
            updates[cid] = CatalogUpdate(
                item_id=cid,
                name=new_name,
                name_link=new_link,
                des=new_des,
                des_max=new_des_max,
            )
    return updates


def build_cc_catalog_updates(
    data_entries: Mapping[int, Mapping[str, str]],
    cc_pages: Mapping[int, tuple[str, str, str]],
) -> dict[int, CatalogUpdate]:
    """对比 ``指令纹章图鉴/数据`` 与各指令纹章页，生成待同步集合。

    ``cc_pages`` 映射 ``collection_no -> (page_title, param_name, param_skill)``。
    """
    updates: dict[int, CatalogUpdate] = {}
    for cid, kv in sorted(data_entries.items()):
        info = cc_pages.get(cid)
        if info is None:
            continue
        page_title, param_name, param_skill = info
        target_name = (
            normalize_fullwidth_ascii(param_name or page_title)
            .replace("\u3000", " ")
            .strip()
        )
        target_link = page_title

        cur_name = kv.get("name", "")
        cur_link = kv.get("name_link", "")
        cur_des = kv.get("des", "")

        new_name: str | None = None
        has_censored = any(
            term in target_name and term not in cur_name
            for term in _CATALOG_CENSORED_TERMS
        )
        if (
            cur_name.replace("\u3000", " ").strip() != target_name
            and "{{" not in target_name
            and not has_censored
        ):
            new_name = target_name

        new_link: str | None = None
        if (
            cur_link.replace("_", " ").replace("\u3000", " ").strip()
            != target_link.replace("_", " ").strip()
        ):
            new_link = target_link

        new_des: str | None = None
        if JP_KANA_RE.search(cur_des):
            plain_des = extract_cc_des(param_skill)
            if plain_des and not JP_KANA_RE.search(plain_des) and "{{" not in plain_des:
                new_des = plain_des

        if any(v is not None for v in (new_name, new_link, new_des)):
            updates[cid] = CatalogUpdate(
                item_id=cid,
                name=new_name,
                name_link=new_link,
                des=new_des,
            )
    return updates


# ---------------------------------------------------------------------------
# 指令纹章页改写
# ---------------------------------------------------------------------------


def rewrite_cc_page(
    content: str,
    *,
    new_name: str | None = None,
    new_link: str | None = None,
    new_pic: str | None = None,
    cn_illustrator: str | None = None,
) -> str:
    """更新 ``{{指令纹章}}`` 模板页的 ``名称`` / ``链接名`` / ``图片名`` / ``画师``。"""
    text = content
    if new_name is not None and get_single_line_param(text, "名称") != new_name:
        text = set_single_line_param(text, "名称", new_name)
    if new_link is not None and get_single_line_param(text, "链接名") != new_link:
        text = set_single_line_param(text, "链接名", new_link)
    if new_pic is not None and get_single_line_param(text, "图片名") != new_pic:
        text = set_single_line_param(text, "图片名", new_pic)
    if cn_illustrator and cn_illustrator != "---":
        formatted = format_cn_illustrator(cn_illustrator)
        cur_ill = get_single_line_param(text, "画师")
        if cur_ill is not None and cur_ill != formatted:
            text = set_single_line_param(text, "画师", formatted)
    return text


# ---------------------------------------------------------------------------
# 从者技能名等全站安全文本替换
# ---------------------------------------------------------------------------


def replace_terms_safely(
    content: str, replacements: Sequence[tuple[str, str]]
) -> tuple[str, int]:
    """避开注释、``<nowiki>`` 及 ``原文=``/``日文名称=`` 批量替换词条。"""
    if not replacements:
        return content, 0

    protected = [m.span() for m in _PROTECTED_RE.finditer(content)]
    pieces: list[str] = []
    total = 0
    cursor = 0

    def rewrite_chunk(chunk: str) -> tuple[str, int]:
        count = 0
        for old, new in replacements:
            if old not in chunk:
                continue
            pat = re.compile(re.escape(old))

            def _repl(m: re.Match[str], _new: str = new) -> str:
                nonlocal count
                line_start = chunk.rfind("\n", 0, m.start()) + 1
                prefix = chunk[line_start : m.start()]
                if _SKIP_SKILL_LINE_RE.search(prefix):
                    return m.group(0)
                count += 1
                return _new

            chunk = pat.sub(_repl, chunk)
        return chunk, count

    for start, end in protected:
        if start < cursor:
            continue
        rewritten, n = rewrite_chunk(content[cursor:start])
        pieces.extend([rewritten, content[start:end]])
        total += n
        cursor = end
    rewritten, n = rewrite_chunk(content[cursor:])
    pieces.append(rewritten)
    total += n
    return "".join(pieces), total


# ---------------------------------------------------------------------------
# 活动任务页（{{活动任务}} / {{活动任务/Condition}} / {{活动任务/信息}}）国服同步
# ---------------------------------------------------------------------------


def _mw_br(text: str) -> str:
    """将主数据字段里的换行符转为 MediaWiki ``<br>``。"""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>").strip()


def sync_event_missions_page(
    content: str,
    missions: Mapping[int, EventMissionData],
    conds: Mapping[tuple[int, int, int], EventMissionCondData],
    items: Mapping[int, Mapping[str, Any]],
    quests: Mapping[int, str],
    *,
    quest_anchors: set[str] | None = None,
    trait_names: Mapping[int, str] | None = None,
) -> tuple[str, int]:
    """用国服主数据补全 ``/活动任务`` 或 ``/侦探任务`` 的全部 CN 字段与信息头。

    覆盖三类模板块：
    1. ``{{活动任务/信息}}``：道具名、关卡名（含 ``#锚点``，仅当目标锚点存在于
       ``quest_anchors`` 时才改写锚点）、特性名；
    2. ``{{活动任务}}``：填充空的 ``nameCN`` / ``detailCN`` / ``startedAtCN`` /
       ``endedAtCN`` / ``closedAtCN``；
    3. ``{{活动任务/Condition}}``：填充空的 ``conditionMessageCN`` /
       ``closedMessageCN``。
    """
    changes = 0

    def _fill_empty_param(block: str, key: str, value: str) -> tuple[str, bool]:
        if not value:
            return block, False
        pat = re.compile(rf"^(\|{re.escape(key)}=)[ \t]*$", re.M)
        updated, n = pat.subn(lambda m: f"{m.group(1)}{value}", block, count=1)
        return updated, n > 0

    def _replace_param(block: str, key: str, value: str) -> tuple[str, bool]:
        pat = re.compile(rf"^(\|{re.escape(key)}=)(.*)$", re.M)
        m = pat.search(block)
        if not m or m.group(2).strip() == value:
            return block, False
        updated = pat.sub(lambda mm: f"{mm.group(1)}{value}", block, count=1)
        return updated, True

    # 1. {{活动任务/信息 ...}}
    info_re = re.compile(r"\{\{活动任务/信息\n.*?\n\}\}", re.S)

    def _rewrite_info(match: re.Match[str]) -> str:
        nonlocal changes
        blk = match.group(0)
        m_typ = re.search(r"^\|类型=(.+)$", blk, re.M)
        m_id = re.search(r"^\|id=(\d+)$", blk, re.M)
        if not m_typ or not m_id:
            return blk
        typ = m_typ.group(1).strip()
        obj_id = int(m_id.group(1))
        orig = blk

        if typ == "道具" and obj_id in items:
            cn_name = normalize_fullwidth_ascii(
                str(items[obj_id].get("name", ""))
            ).strip()
            if cn_name:
                m_cur = re.search(r"^\|名称=(.*)$", blk, re.M)
                if m_cur and JP_KANA_RE.search(m_cur.group(1)):
                    blk, _ = _replace_param(blk, "名称", cn_name)
        elif typ == "关卡" and obj_id in quests:
            cn_q = quests[obj_id].strip()
            if cn_q:
                m_cur = re.search(r"^\|名称=(.*)$", blk, re.M)
                if m_cur and (
                    JP_KANA_RE.search(m_cur.group(1)) or "話" in m_cur.group(1)
                ):
                    blk, _ = _replace_param(blk, "名称", cn_q)
                    if quest_anchors is not None and cn_q in quest_anchors:
                        blk, _ = _replace_param(
                            blk, "链接", f"{{{{BASEPAGENAME}}}}/关卡配置#{cn_q}"
                        )
        elif typ == "特性" and trait_names and obj_id in trait_names:
            blk, _ = _replace_param(blk, "名称", trait_names[obj_id])

        if blk != orig:
            changes += 1
        return blk

    text = info_re.sub(_rewrite_info, content)

    # 2. {{活动任务\n...}}
    mission_re = re.compile(r"\{\{活动任务\n.*?\n\}\}", re.S)

    def _rewrite_mission(match: re.Match[str]) -> str:
        nonlocal changes
        blk = match.group(0)
        m_id = re.search(r"^\|id=(\d+)$", blk, re.M)
        if not m_id:
            return blk
        mid = int(m_id.group(1))
        mdata = missions.get(mid)
        if mdata is None:
            return blk
        orig = blk
        blk, _ = _fill_empty_param(blk, "nameCN", _mw_br(mdata.name))
        blk, _ = _fill_empty_param(blk, "detailCN", _mw_br(mdata.detail))
        if mdata.started_at:
            blk, _ = _fill_empty_param(blk, "startedAtCN", str(mdata.started_at))
        if mdata.ended_at:
            blk, _ = _fill_empty_param(blk, "endedAtCN", str(mdata.ended_at))
        if mdata.closed_at:
            blk, _ = _fill_empty_param(blk, "closedAtCN", str(mdata.closed_at))
        if blk != orig:
            changes += 1
        return blk

    text = mission_re.sub(_rewrite_mission, text)

    # 3. {{活动任务/Condition\n...}}
    cond_re = re.compile(r"\{\{活动任务/Condition\n.*?\n\}\}", re.S)

    def _rewrite_cond(match: re.Match[str]) -> str:
        nonlocal changes
        blk = match.group(0)
        m_mid = re.search(r"^\|missionId=(\d+)$", blk, re.M)
        m_pt = re.search(r"^\|missionProgressType=(\d+)$", blk, re.M)
        m_cid = re.search(r"^\|id=(\d+)$", blk, re.M)
        if not (m_mid and m_pt and m_cid):
            return blk
        key = (int(m_mid.group(1)), int(m_pt.group(1)), int(m_cid.group(1)))
        cdata = conds.get(key)
        if cdata is None:
            return blk
        orig = blk
        blk, _ = _fill_empty_param(
            blk, "conditionMessageCN", _mw_br(cdata.condition_message)
        )
        blk, _ = _fill_empty_param(blk, "closedMessageCN", _mw_br(cdata.closed_message))
        if blk != orig:
            changes += 1
        return blk

    text = cond_re.sub(_rewrite_cond, text)
    return text, changes


# ---------------------------------------------------------------------------
# 道具一览/活动道具/* 国服同步
# ---------------------------------------------------------------------------


def sync_activity_items_page(
    content: str,
    items: Mapping[int, Mapping[str, Any]],
    released_headings: set[str],
) -> tuple[str, int]:
    """同步 ``道具一览/活动道具/*`` 指定国服已实装章节：清日文优先并填中文名/简介。"""
    sections = re.split(r"(?=^==[^=].*?==\s*$)", content, flags=re.M)
    changes = 0
    out: list[str] = []

    for sec in sections:
        m_head = re.match(r"^==([^=].*?)==\s*$", sec, re.M)
        if not m_head or m_head.group(1).strip() not in released_headings:
            out.append(sec)
            continue

        orig = sec
        sec = re.sub(r"^(\|日文名称优先=)1\s*$", r"\1", sec, flags=re.M)
        sec = re.sub(r"^(\|日文信息优先=)1\s*$", r"\1", sec, flags=re.M)

        item_re = re.compile(r"\{\{活动道具表格\n.*?\n\}\}", re.S)

        def _fill_item(match: re.Match[str]) -> str:
            blk = match.group(0)
            m_id = re.search(r"^\|道具内部ID=(\d+)$", blk, re.M)
            if not m_id:
                return blk
            iid = int(m_id.group(1))
            idata = items.get(iid)
            if not idata:
                return blk
            cn_name = normalize_fullwidth_ascii(str(idata.get("name", ""))).strip()
            cn_detail = _mw_br(str(idata.get("detail", "")))
            if cn_name:
                blk = re.sub(
                    r"^(\|中文名称=)[ \t]*$",
                    lambda mm: f"{mm.group(1)}{cn_name}",
                    blk,
                    count=1,
                    flags=re.M,
                )
            if cn_detail:
                blk = re.sub(
                    r"^(\|中文信息=)[ \t]*$",
                    lambda mm: f"{mm.group(1)}{cn_detail}",
                    blk,
                    count=1,
                    flags=re.M,
                )
            return blk

        sec = item_re.sub(_fill_item, sec)
        if sec != orig:
            changes += 1
        out.append(sec)

    return "".join(out), changes
