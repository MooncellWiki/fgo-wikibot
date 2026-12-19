"""BGO 国服实装后的全站翻译同步批处理脚本（默认只读预演，传 ``--apply`` 落地）。

分五个独立阶段，可按 ``--stage`` 单独预演与执行，也可一次全跑：

- ``catalog``   ：全量同步 ``礼装图鉴/数据``、``微件:CraftsList/data``、
                  ``指令纹章图鉴/数据``、``微件:CodesList/data``（清理残留日文名、
                  链接名与技能描述），并刷新 ``礼装图鉴`` / ``指令纹章图鉴`` 缓存。
- ``ce-legacy`` ：补全历史遗留概念礼装（``<2229`` 的日文活动技能、日文假名画师、
                  ``#1956/#1965`` 官中解说、``#2685`` 分类、``#2038`` 改名联动）。
- ``cc``        ：同步指令纹章国服译名（``#209 万圣节帽``、``#210 火箭拳``、
                  ``#211 火箭拳（Ⅱ号机）`` 改名、移图、更新画师与全站引用）。
- ``servants``  ：全站同步国服已实装的从者强化技能译名（从者页、``/从者任务``、
                  ``迦勒底之门/强化任务``、活动页与关卡配置）。
- ``events``    ：清理活动任务页（``幕末武斗神话`` / ``复刻：昭和奇神计划``）、
                  活动主页面缺失 ``|名称cn=``、``道具一览/活动道具/11`` 已实装道具、
                  ``小野小町古今抄/活动商店`` 与 ``灵衣一览`` 的残留日文。
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wikibot.bgo_sync import (
    align_event_skill_year,
    build_cc_catalog_updates,
    build_ce_catalog_updates,
    load_command_codes,
    load_event_missions,
    parse_data_list_blocks,
    replace_terms_safely,
    rewrite_cc_page,
    sync_activity_items_page,
    sync_data_list_blocks,
    sync_event_missions_page,
    sync_widget_csv,
)
from wikibot.ce_cn import (
    JP_EVENT_MARKER_RE,
    JP_KANA_RE,
    SKIP_REF_NAMESPACES,
    extract_ce_id,
    format_cn_event_skill,
    format_cn_illustrator,
    get_multiline_param,
    get_single_line_param,
    insert_cn_comment,
    rewrite_backlink_page_multi,
    rewrite_redirect_page,
    set_multiline_param,
    set_single_line_param,
)
from wikibot.config import get_settings, load_config, repo_root
from wikibot.gamedata import load_craft_essences
from wikibot.log import logger, set_level
from wikibot.state import MigrationState, Status
from wikibot.wiki import Wiki, WikiError

# 从者国服已实装强化技能的旧暂译 → 官中译名映射
SERVANT_BUFF_SKILL_RENAMES: tuple[tuple[str, str], ...] = (
    ("荣光远扬的雪花之盾", "荣光崇高的雪花之盾"),
    ("森之贤者", "森林贤者"),
    ("根绝汝之命脉", "断绝其命脉"),
    ("赫色死之面具", "赫色的死之面具"),
    ("沉溺的香甜", "耽溺之香甜"),
    ("炽烈雷光", "激昂的雷光"),
    ("神之门未曾闭锁", "神之门并未闭合"),
    ("在清冽祈祷的尽头", "于清冽祈祷的尽头"),
    ("驻神水照影", "驻神之水映阴影"),
)

# 指令纹章待改名清单：(纹章id, 原标题, 新标题)
CC_RENAMES: tuple[tuple[int, str, str], ...] = (
    (209, "万圣节帽子", "万圣节帽"),
    (210, "火箭飞拳", "火箭拳"),
    (211, "火箭飞拳（Ⅱ号机）", "火箭拳（Ⅱ号机）"),
)

# 活动任务页同步清单：(任务页, 对应关卡配置页, 特性中文映射)
EVENT_MISSION_PAGES: tuple[tuple[str, str, dict[int, str]], ...] = (
    (
        "幕末武斗神话 唠唠叨叨新选组 THE END REVENGE OF MAKOTO/活动任务",
        "幕末武斗神话 唠唠叨叨新选组 THE END REVENGE OF MAKOTO/关卡配置",
        {10007: "身披甲胄", 10008: "会爆炸"},
    ),
    (
        "复刻：昭和奇神计划 唠唠叨叨龙马千钧一发！ 消失的信首之谜 轻量版/活动任务",
        "复刻：昭和奇神计划 唠唠叨叨龙马千钧一发！ 消失的信首之谜 轻量版/关卡配置",
        {},
    ),
    (
        "复刻：昭和奇神计划 唠唠叨叨龙马千钧一发！ 消失的信首之谜 轻量版/侦探任务",
        "复刻：昭和奇神计划 唠唠叨龙马千钧一发！ 消失的信首之谜 轻量版/关卡配置",
        {},
    ),
)

# 道具一览/活动道具/11 中已实装但仍标日文优先或空缺中文的章节
RELEASED_ITEM_SECTIONS_11: set[str] = {
    "2025年12月魔力棱镜交换",
    "冠位戴冠战：Caster",
    "「第2部 终章」开幕前夕纪念活动",
}


@dataclass
class EditOp:
    """单页编辑操作。"""

    state_key: str
    title: str
    revid: int
    timestamp: str | None
    before: str
    after: str
    summary: str
    minor: bool = False
    note: str = ""

    def diff(self, context: int = 2) -> str:
        return "".join(
            difflib.unified_diff(
                self.before.splitlines(keepends=True),
                self.after.splitlines(keepends=True),
                fromfile=f"a/{self.title}",
                tofile=f"b/{self.title}",
                n=context,
            )
        )


@dataclass
class MoveOp:
    """单页或单文件移动操作。"""

    state_key: str
    from_title: str
    to_title: str
    reason: str
    movetalk: bool = True
    noredirect: bool = True


@dataclass
class StagePlan:
    """单个阶段的完整预演计划。"""

    stage: str
    edits: list[EditOp] = field(default_factory=list)
    moves: list[MoveOp] = field(default_factory=list)
    purges: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _ts(ts: object) -> str | None:
    if ts is None:
        return None
    iso = getattr(ts, "isoformat", None)
    return iso().replace("+00:00", "Z") if callable(iso) else None


def _resolve(path: Path) -> Path:
    return path if path.is_absolute() else repo_root() / path


def _extract_anchors(content: str) -> set[str]:
    """提取 ``/关卡配置`` 中的全部标题与 ``{{锚点|...}}``。"""
    anchors: set[str] = set()
    for m in re.finditer(r"^=+\s*(.+?)\s*=+\s*$", content, re.M):
        anchors.add(m.group(1).strip())
    for m in re.finditer(r"\{\{锚点\|([^}|]+)", content):
        anchors.add(m.group(1).strip())
    return anchors


# ---------------------------------------------------------------------------
# Stage 1: 图鉴数据页全量同步去日语
# ---------------------------------------------------------------------------


async def plan_stage_catalog(wiki: Wiki) -> StagePlan:
    plan = StagePlan(stage="catalog")

    # 1. 礼装图鉴/数据 + 微件:CraftsList/data
    p_ce_data = await wiki.read("礼装图鉴/数据")
    p_ce_csv = await wiki.read("微件:CraftsList/data")
    data_entries = parse_data_list_blocks(p_ce_data.content)
    max_ce_id = max(data_entries)
    logger.info("抓取全部 {} 张概念礼装页面以对齐礼装图鉴数据", max_ce_id)

    ce_pages: dict[int, tuple[str, str, str]] = {}
    async for page in wiki.fetch_pages(
        [f"礼装{i}" for i in range(1, max_ce_id + 1)], redirects=True
    ):
        if page.missing:
            continue
        cid = extract_ce_id(page.content)
        if cid is not None:
            p_name = get_single_line_param(page.content, "名称") or page.title
            p_skill = get_multiline_param(page.content, "持有技能") or ""
            ce_pages[cid] = (page.title, p_name, p_skill)

    ce_updates = build_ce_catalog_updates(data_entries, ce_pages)
    if ce_updates:
        new_data, n_data = sync_data_list_blocks(p_ce_data.content, ce_updates)
        if new_data != p_ce_data.content:
            plan.edits.append(
                EditOp(
                    state_key=f"bgo:catalog:ce_data:{len(ce_updates)}",
                    title=p_ce_data.title,
                    revid=p_ce_data.revid,
                    timestamp=_ts(p_ce_data.timestamp),
                    before=p_ce_data.content,
                    after=new_data,
                    summary=(
                        f"机器人：全量同步礼装图鉴数据中文名、链接与技能描述"
                        f"（共 {n_data} 条）"
                    ),
                    note=f"同步 {n_data} 条礼装图鉴数据",
                )
            )
        new_csv, n_csv = sync_widget_csv(p_ce_csv.content, ce_updates)
        if new_csv != p_ce_csv.content:
            plan.edits.append(
                EditOp(
                    state_key=f"bgo:catalog:ce_csv:{len(ce_updates)}",
                    title=p_ce_csv.title,
                    revid=p_ce_csv.revid,
                    timestamp=_ts(p_ce_csv.timestamp),
                    before=p_ce_csv.content,
                    after=new_csv,
                    summary=(
                        f"机器人：全量同步礼装图鉴微件数据中文名、链接与技能描述"
                        f"（共 {n_csv} 条）"
                    ),
                    note=f"同步 {n_csv} 条 CraftsList CSV 数据",
                )
            )
        plan.notes.append(
            f"礼装图鉴同步明细：共 {len(ce_updates)} 条（"
            f"改名 {sum(1 for u in ce_updates.values() if u.name is not None)}、"
            f"改链接 {sum(1 for u in ce_updates.values() if u.name_link is not None)}、"
            f"改技能描述 {sum(1 for u in ce_updates.values() if u.des is not None)}）"
        )

    # 2. 指令纹章图鉴/数据 + 微件:CodesList/data
    p_cc_data = await wiki.read("指令纹章图鉴/数据")
    p_cc_csv = await wiki.read("微件:CodesList/data")
    cc_entries = parse_data_list_blocks(p_cc_data.content)
    cc_titles_set = {
        ref.title
        async for ref in wiki.iter_categorymembers("分类:指令纹章图鉴", namespace=0)
    }
    for _, kv in cc_entries.items():
        if kv.get("name_link"):
            cc_titles_set.add(kv["name_link"])
    for _, _, new_title in CC_RENAMES:
        cc_titles_set.add(new_title)
    cc_pages: dict[int, tuple[str, str, str]] = {}
    async for page in wiki.fetch_pages(sorted(cc_titles_set), redirects=True):
        if page.missing:
            continue
        m_id = re.search(r"^\|纹章id\s*=\s*(\d+)", page.content, re.M)
        if not m_id:
            continue
        cid = int(m_id.group(1))
        p_name = get_single_line_param(page.content, "名称") or page.title
        p_skill = get_multiline_param(page.content, "持有技能") or ""
        cc_pages[cid] = (page.title, p_name, p_skill)

    cc_updates = build_cc_catalog_updates(cc_entries, cc_pages)
    if cc_updates:
        new_cc_data, n_cc_data = sync_data_list_blocks(p_cc_data.content, cc_updates)
        if new_cc_data != p_cc_data.content:
            plan.edits.append(
                EditOp(
                    state_key=f"bgo:catalog:cc_data:{len(cc_updates)}",
                    title=p_cc_data.title,
                    revid=p_cc_data.revid,
                    timestamp=_ts(p_cc_data.timestamp),
                    before=p_cc_data.content,
                    after=new_cc_data,
                    summary=(
                        f"机器人：全量同步指令纹章图鉴数据中文名与技能描述"
                        f"（共 {n_cc_data} 条）"
                    ),
                    note=f"同步 {n_cc_data} 条指令纹章图鉴数据",
                )
            )
        new_cc_csv, n_cc_csv = sync_widget_csv(p_cc_csv.content, cc_updates)
        if new_cc_csv != p_cc_csv.content:
            plan.edits.append(
                EditOp(
                    state_key=f"bgo:catalog:cc_csv:{len(cc_updates)}",
                    title=p_cc_csv.title,
                    revid=p_cc_csv.revid,
                    timestamp=_ts(p_cc_csv.timestamp),
                    before=p_cc_csv.content,
                    after=new_cc_csv,
                    summary=(
                        f"机器人：全量同步指令纹章图鉴微件数据中文名与技能描述"
                        f"（共 {n_cc_csv} 条）"
                    ),
                    note=f"同步 {n_cc_csv} 条 CodesList CSV 数据",
                )
            )
        plan.notes.append(
            f"指令纹章图鉴同步明细：共 {len(cc_updates)} 条（"
            f"改名 {sum(1 for u in cc_updates.values() if u.name is not None)}、"
            f"改链接 {sum(1 for u in cc_updates.values() if u.name_link is not None)}、"
            f"改技能描述 {sum(1 for u in cc_updates.values() if u.des is not None)}）"
        )

    plan.purges.extend(["礼装图鉴", "指令纹章图鉴", "画师一览", "特攻一览"])
    return plan


# ---------------------------------------------------------------------------
# Stage 2: 历史遗留概念礼装补漏（<2229 活动技能/画师/官中解说 + #2038/#2685）
# ---------------------------------------------------------------------------


async def plan_stage_ce_legacy(wiki: Wiki, game_dir: Path) -> StagePlan:
    plan = StagePlan(stage="ce-legacy")
    ce_map = await asyncio.to_thread(load_craft_essences, game_dir)

    # 扫描 1..2228 以及 2685
    scan_ids = [cid for cid in sorted(ce_map) if cid <= 2228 or cid == 2685]
    logger.info("抓取 {} 张历史概念礼装页排查遗留日文活动技能/画师/解说", len(scan_ids))

    pages_by_id: dict[int, object] = {}
    async for page in wiki.fetch_pages([f"礼装{i}" for i in scan_ids], redirects=True):
        if page.missing:
            continue
        cid = extract_ce_id(page.content)
        if cid is not None:
            pages_by_id[cid] = page

    for cid in scan_ids:
        page = pages_by_id.get(cid)
        if page is None:
            continue
        ce = ce_map[cid]
        text = page.content
        actions: list[str] = []

        # 1. 残留日文的 |活动技能=（保留 Mooncell 惯用日服年份）
        if ce.event_skills:
            cur_ev = get_multiline_param(text, "活动技能")
            if cur_ev and JP_EVENT_MARKER_RE.search(cur_ev):
                cn_ev = "\n".join(format_cn_event_skill(s) for s in ce.event_skills)
                cn_ev = align_event_skill_year(cur_ev, cn_ev)
                if cn_ev and not JP_KANA_RE.search(cn_ev) and cn_ev != cur_ev:
                    text = set_multiline_param(text, "活动技能", cn_ev)
                    actions.append("活动技能")

        # 2. 残留日文假名的 |画师=（多位画师仅替换含假名段落，保留站内惯用字）
        if ce.illustrator and ce.illustrator != "---":
            cur_ill = get_single_line_param(text, "画师")
            if cur_ill and JP_KANA_RE.search(cur_ill):
                cn_ill = format_cn_illustrator(ce.illustrator)
                if cur_ill != cn_ill and not JP_KANA_RE.search(cn_ill):
                    cur_parts = [p.strip() for p in cur_ill.split(";;")]
                    cn_parts = [p.strip() for p in cn_ill.split(";;")]
                    if len(cur_parts) == len(cn_parts):
                        merged = [
                            cn_p if JP_KANA_RE.search(cur_p) else cur_p
                            for cur_p, cn_p in zip(cur_parts, cn_parts, strict=True)
                        ]
                        new_ill = ";;".join(merged)
                    else:
                        new_ill = cn_ill
                    if new_ill != cur_ill:
                        text = set_single_line_param(text, "画师", new_ill)
                        actions.append("画师")

        # 3. 补漏 #1956 / #1965 缺失的 |官中解说=
        if cid in (1956, 1965) and ce.comment:
            if get_multiline_param(text, "官中解说") is None:
                text = insert_cn_comment(text, ce.formatted_comment())
                actions.append("官中解说")

        # 4. #2685 仍标记为 未分类概念礼装 → 纪念概念礼装
        if cid == 2685 and "|礼装分类=未分类概念礼装" in text:
            text = text.replace("|礼装分类=未分类概念礼装", "|礼装分类=纪念概念礼装", 1)
            actions.append("礼装分类")

        # 5. #2038 王妃的项链（|名称=王后的项链 已改，补完页面改名与移图）
        if cid == 2038 and page.title == "王妃的项链":
            text = set_single_line_param(text, "链接名", "王后的项链")
            text = set_single_line_param(text, "图片名", "王后的项链")
            actions.append("改名对齐")

        if text != page.content:
            plan.edits.append(
                EditOp(
                    state_key=f"bgo:ce_legacy:{cid}:edit",
                    title=page.title,
                    revid=page.revid,
                    timestamp=_ts(page.timestamp),
                    before=page.content,
                    after=text,
                    summary=(
                        f"机器人：补全概念礼装国服翻译（#{cid} {'、'.join(actions)}）"
                    ),
                    note=f"#{cid} {page.title}: {', '.join(actions)}",
                )
            )

    # 处理 #2038 王妃的项链 → 王后的项链 移动与关联重定向更新
    p2038 = pages_by_id.get(2038)
    if p2038 is not None and p2038.title == "王妃的项链":
        exists = await wiki.check_pages(
            ["王后的项链", "文件:王妃的项链.png", "文件:王后的项链.png"]
        )
        if not exists.get("王后的项链"):
            reason_2038 = (
                "机器人：补完礼装国服译名移动（#2038 “王妃的项链”→“王后的项链”）"
            )
            plan.moves.append(
                MoveOp(
                    state_key="bgo:ce_legacy:2038:move",
                    from_title="王妃的项链",
                    to_title="王后的项链",
                    reason=reason_2038,
                    movetalk=True,
                    noredirect=True,
                )
            )
            if exists.get("文件:王妃的项链.png") and not exists.get(
                "文件:王后的项链.png"
            ):
                plan.moves.append(
                    MoveOp(
                        state_key="bgo:ce_legacy:2038:file",
                        from_title="文件:王妃的项链.png",
                        to_title="文件:王后的项链.png",
                        reason=reason_2038,
                        movetalk=False,
                        noredirect=True,
                    )
                )
            for ref_title in ("礼装2038", "王妃の首飾り"):
                rp = await wiki.read(ref_title)
                if not rp.missing:
                    after_r = rewrite_redirect_page(
                        rp.content, "王妃的项链", "王后的项链"
                    )
                    if after_r != rp.content:
                        plan.edits.append(
                            EditOp(
                                state_key=f"bgo:ce_legacy:2038:ref:{ref_title}",
                                title=rp.title,
                                revid=rp.revid,
                                timestamp=_ts(rp.timestamp),
                                before=rp.content,
                                after=after_r,
                                summary=(
                                    "机器人：同步礼装国服译名重定向"
                                    "（#2038 王妃的项链→王后的项链）"
                                ),
                                minor=True,
                                note=f"重定向 {ref_title}",
                            )
                        )

    plan.purges.extend(["画师一览", "特攻一览", "属性：秩序"])
    return plan


# ---------------------------------------------------------------------------
# Stage 3: 指令纹章国服译名同步（#209/#210/#211 改名、移图、画师、反向链接）
# ---------------------------------------------------------------------------


async def plan_stage_cc(wiki: Wiki, game_dir: Path) -> StagePlan:
    plan = StagePlan(stage="cc")
    cc_map = await asyncio.to_thread(load_command_codes, game_dir)

    active_renames: list[tuple[int, str, str]] = []
    for cno, old_title, new_title in CC_RENAMES:
        page = await wiki.read(old_title)
        if page.missing:
            plan.notes.append(f"CC #{cno} {old_title} 已不存在（可能已完成移动），跳过")
            continue
        cc = cc_map.get(cno)
        cn_ill = cc.illustrator if cc and cc.illustrator else None
        cur_ill = get_single_line_param(page.content, "画师") or ""
        if not cn_ill and "石倉麻衣" in cur_ill:
            cn_ill = cur_ill.replace("石倉麻衣", "石仓麻衣")
        after = rewrite_cc_page(
            page.content,
            new_name=new_title,
            new_link=new_title,
            new_pic=new_title,
            cn_illustrator=cn_ill,
        )
        if after != page.content:
            plan.edits.append(
                EditOp(
                    state_key=f"bgo:cc:{cno}:edit",
                    title=page.title,
                    revid=page.revid,
                    timestamp=_ts(page.timestamp),
                    before=page.content,
                    after=after,
                    summary=(
                        f"机器人：同步指令纹章国服译名"
                        f"（#{cno} {old_title}→{new_title}）"
                    ),
                    note=f"CC #{cno} {old_title} → {new_title}",
                )
            )

        exists = await wiki.check_pages(
            [new_title, f"文件:{old_title}.png", f"文件:{new_title}.png"]
        )
        if not exists.get(new_title):
            plan.moves.append(
                MoveOp(
                    state_key=f"bgo:cc:{cno}:move",
                    from_title=old_title,
                    to_title=new_title,
                    reason=(
                        f"机器人：指令纹章国服译名同步（#{cno} "
                        f"“{old_title}”→“{new_title}”）"
                    ),
                    movetalk=True,
                    noredirect=True,
                )
            )
            if exists.get(f"文件:{old_title}.png") and not exists.get(
                f"文件:{new_title}.png"
            ):
                plan.moves.append(
                    MoveOp(
                        state_key=f"bgo:cc:{cno}:file",
                        from_title=f"文件:{old_title}.png",
                        to_title=f"文件:{new_title}.png",
                        reason=(
                            f"机器人：指令纹章国服译名同步（#{cno} "
                            f"“{old_title}”→“{new_title}”）"
                        ),
                        movetalk=False,
                        noredirect=True,
                    )
                )
            active_renames.append((cno, old_title, new_title))

    # 发现并聚合全部反向链接 / 全文引用（排除图鉴数据页，交由 catalog 阶段或同步处理）
    skip_titles = {
        "指令纹章图鉴/数据",
        "微件:CodesList/data",
        "画师一览",
        *(old for _, old, _ in active_renames),
    }
    ref_to_specs: dict[str, list[tuple[int, str, str]]] = {}
    for cno, old_title, new_title in active_renames:
        cand_titles: set[str] = set()
        async for ref in wiki.iter_backlinks(old_title):
            if ref.ns not in SKIP_REF_NAMESPACES:
                cand_titles.add(ref.title)
        async for ref in wiki.iter_imageusage(f"文件:{old_title}.png"):
            if ref.ns not in SKIP_REF_NAMESPACES:
                cand_titles.add(ref.title)
        res = await wiki.get(
            action="query",
            list="search",
            srsearch=f'"{old_title}"',
            srwhat="text",
            srnamespace="0|10",
            srlimit="50",
        )
        for item in res.get("query", {}).get("search", []):
            cand_titles.add(item["title"])

        for title in cand_titles:
            if title in skip_titles:
                continue
            ref_to_specs.setdefault(title, []).append((cno, old_title, new_title))

    if ref_to_specs:
        async for page in wiki.fetch_pages(sorted(ref_to_specs)):
            if page.missing:
                continue
            specs = ref_to_specs[page.title]
            if re.match(r"^\s*#(?:redirect|重定向)\s*\[\[", page.content, re.I):
                after = page.content
                for _, old_t, new_t in sorted(
                    specs, key=lambda s: len(s[1]), reverse=True
                ):
                    if old_t in after:
                        after = rewrite_redirect_page(after, old_t, new_t)
                        break
                count = 1 if after != page.content else 0
            else:
                multi_specs = [
                    (old_t, new_t, [(old_t, new_t)]) for _, old_t, new_t in specs
                ]
                after, count, residuals = rewrite_backlink_page_multi(
                    page.content, multi_specs
                )
                if residuals:
                    # 再对明显的纯文本提及做安全词条替换（例如 FGO黑话页）
                    after2, extra = replace_terms_safely(
                        after, [(old_t, new_t) for _, old_t, new_t in specs]
                    )
                    if extra:
                        after = after2
                        count += extra
            if after != page.content:
                ids_tag = ",".join(f"#{c}" for c, _, _ in specs)
                plan.edits.append(
                    EditOp(
                        state_key=f"bgo:cc:ref:{page.title}:{ids_tag}",
                        title=page.title,
                        revid=page.revid,
                        timestamp=_ts(page.timestamp),
                        before=page.content,
                        after=after,
                        summary=(
                            f"机器人：同步指令纹章国服译名引用"
                            f"（{ids_tag}，替换 {count} 处）"
                        ),
                        minor=True,
                        note=f"引用页 {page.title}（{count} 处）",
                    )
                )

    # 同步检查其他 <=212 指令纹章的日文假名画师
    p_cc_data = await wiki.read("指令纹章图鉴/数据")
    cc_entries = parse_data_list_blocks(p_cc_data.content)
    cc_links_212 = [
        cc_entries[cid]["name_link"]
        for cid in sorted(cc_map)
        if cid in cc_entries and cid not in {c for c, _, _ in CC_RENAMES}
    ]
    async for page in wiki.fetch_pages(cc_links_212, redirects=True):
        if page.missing:
            continue
        m_id = re.search(r"^\|纹章id\s*=\s*(\d+)", page.content, re.M)
        if not m_id:
            continue
        cid = int(m_id.group(1))
        cc = cc_map.get(cid)
        if not cc or not cc.illustrator or cc.illustrator == "---":
            continue
        cur_ill = get_single_line_param(page.content, "画师")
        cn_ill = format_cn_illustrator(cc.illustrator)
        if cur_ill and (
            JP_KANA_RE.search(cur_ill) or ("石倉" in cur_ill and "石仓" in cn_ill)
        ):
            if cur_ill != cn_ill and not JP_KANA_RE.search(cn_ill):
                after = set_single_line_param(page.content, "画师", cn_ill)
                plan.edits.append(
                    EditOp(
                        state_key=f"bgo:cc:{cid}:ill",
                        title=page.title,
                        revid=page.revid,
                        timestamp=_ts(page.timestamp),
                        before=page.content,
                        after=after,
                        summary=(
                            f"机器人：同步指令纹章国服画师名"
                            f"（#{cid} {cur_ill}→{cn_ill}）"
                        ),
                        note=f"CC #{cid} 画师 {cur_ill} → {cn_ill}",
                    )
                )

    plan.purges.extend(["指令纹章图鉴", "画师一览"])
    return plan


# ---------------------------------------------------------------------------
# Stage 4: 从者强化技能国服官方译名全站同步
# ---------------------------------------------------------------------------


async def plan_stage_servants(wiki: Wiki) -> StagePlan:
    plan = StagePlan(stage="servants")

    page_to_pairs: dict[str, list[tuple[str, str]]] = {}
    for old_sk, new_sk in SERVANT_BUFF_SKILL_RENAMES:
        res = await wiki.get(
            action="query",
            list="search",
            srsearch=f'"{old_sk}"',
            srwhat="text",
            srnamespace="0|10",
            srlimit="50",
        )
        for item in res.get("query", {}).get("search", []):
            title = item["title"]
            page_to_pairs.setdefault(title, []).append((old_sk, new_sk))

    if not page_to_pairs:
        return plan

    async for page in wiki.fetch_pages(sorted(page_to_pairs)):
        if page.missing:
            continue
        pairs = page_to_pairs[page.title]
        after, count = replace_terms_safely(page.content, pairs)
        if after != page.content and count > 0:
            desc = "、".join(f"“{o}”→“{n}”" for o, n in pairs if o in page.content)
            plan.edits.append(
                EditOp(
                    state_key=f"bgo:servants:{page.title}",
                    title=page.title,
                    revid=page.revid,
                    timestamp=_ts(page.timestamp),
                    before=page.content,
                    after=after,
                    summary=f"机器人：同步国服从者强化技能译名（{desc}）",
                    note=f"{page.title}（替换 {count} 处：{desc}）",
                )
            )

    plan.purges.extend(["技能一览/从者技能", "迦勒底之门/强化任务"])
    return plan


# ---------------------------------------------------------------------------
# Stage 5: 活动任务 / 活动信息 / 道具一览 / 活动商店 / 灵衣一览去日语
# ---------------------------------------------------------------------------


async def plan_stage_events(wiki: Wiki, game_dir: Path) -> StagePlan:
    plan = StagePlan(stage="events")
    missions, conds, items, quests = await asyncio.to_thread(
        load_event_missions, game_dir
    )

    # 1. 三个已实装国服活动任务页（填补全部空缺 CN 字段与日文任务信息头）
    for mission_title, quest_title, trait_map in EVENT_MISSION_PAGES:
        mp = await wiki.read(mission_title)
        qp = await wiki.read(quest_title)
        if mp.missing:
            continue
        anchors = _extract_anchors(qp.content) if not qp.missing else set()
        after, count = sync_event_missions_page(
            mp.content,
            missions,
            conds,
            items,
            quests,
            quest_anchors=anchors,
            trait_names=trait_map,
        )
        if after != mp.content:
            plan.edits.append(
                EditOp(
                    state_key=f"bgo:events:missions:{mission_title}",
                    title=mp.title,
                    revid=mp.revid,
                    timestamp=_ts(mp.timestamp),
                    before=mp.content,
                    after=after,
                    summary=(
                        f"机器人：补全活动任务国服翻译与时间数据（更新 {count} 个模块）"
                    ),
                    note=f"{mission_title}（更新 {count} 个模块）",
                )
            )

    # 2. 活动主页面补全缺失 |名称cn=
    for ev_title, cn_name in (
        (
            "幕末武斗神话 唠唠叨叨新选组 THE END REVENGE OF MAKOTO",
            "幕末武斗神话 唠唠叨叨新选组 THE END REVENGE OF MAKOTO",
        ),
        (
            "Final Order Project 『第2部 终章』将近！最终倒计时纪念活动",
            "Final Order Project 『第2部 终章』将近！最终倒计时纪念活动",
        ),
    ):
        ep = await wiki.read(ev_title)
        if ep.missing:
            continue
        cur_cn = get_single_line_param(ep.content, "名称cn")
        if cur_cn == "":
            after = set_single_line_param(ep.content, "名称cn", cn_name)
            plan.edits.append(
                EditOp(
                    state_key=f"bgo:events:namecn:{ev_title}",
                    title=ep.title,
                    revid=ep.revid,
                    timestamp=_ts(ep.timestamp),
                    before=ep.content,
                    after=after,
                    summary=f"机器人：补全活动信息国服名称（{cn_name}）",
                    minor=True,
                    note=f"补全 {ev_title} 的 |名称cn=",
                )
            )

    # 3. 道具一览/活动道具/11：已实装国服道具补全与清除日文优先
    p_items11 = await wiki.read("道具一览/活动道具/11")
    if not p_items11.missing:
        after_i, n_i = sync_activity_items_page(
            p_items11.content, items, RELEASED_ITEM_SECTIONS_11
        )
        if after_i != p_items11.content:
            plan.edits.append(
                EditOp(
                    state_key="bgo:events:items11",
                    title=p_items11.title,
                    revid=p_items11.revid,
                    timestamp=_ts(p_items11.timestamp),
                    before=p_items11.content,
                    after=after_i,
                    summary=(
                        f"机器人：补全已实装国服活动道具中文名与简介"
                        f"（更新 {n_i} 个章节）"
                    ),
                    note=f"道具一览/活动道具/11（更新 {n_i} 个已实装章节）",
                )
            )

    # 4. 小野小町古今抄/活动商店：残留日文简易灵衣名 → 中文灵衣名与锚点
    ono_title = "小野小町古今抄 ～雪消月的闪耀莲华～/活动商店"
    p_ono = await wiki.read(ono_title)
    if not p_ono.missing:
        after_ono, n_ono = replace_terms_safely(
            p_ono.content,
            [
                ("メガネあり（第二再臨）", "戴上眼镜（第二再临）"),
                ("メガネあり（第三再臨）", "戴上眼镜（第三再临）"),
            ],
        )
        if after_ono != p_ono.content:
            plan.edits.append(
                EditOp(
                    state_key="bgo:events:ono_shop",
                    title=p_ono.title,
                    revid=p_ono.revid,
                    timestamp=_ts(p_ono.timestamp),
                    before=p_ono.content,
                    after=after_ono,
                    summary=f"机器人：同步活动商店国服灵衣译名（替换 {n_ono} 处）",
                    minor=True,
                    note=f"{ono_title}（替换 {n_ono} 处灵衣名）",
                )
            )

    # 5. 灵衣一览：修复残留日文标题与已汉化关卡的失效日文锚点
    p_cos = await wiki.read("灵衣一览")
    if not p_cos.missing:
        after_cos, n_cos = replace_terms_safely(
            p_cos.content,
            [
                ("===生徒会長たるアルジュナ===", "===学生会长阿周那==="),
                ("第十二話「カムイの剣」", "第十二话「神威之剑」"),
            ],
        )
        if after_cos != p_cos.content:
            plan.edits.append(
                EditOp(
                    state_key="bgo:events:costume_list",
                    title=p_cos.title,
                    revid=p_cos.revid,
                    timestamp=_ts(p_cos.timestamp),
                    before=p_cos.content,
                    after=after_cos,
                    summary=f"机器人：同步灵衣一览国服标题与关卡名（替换 {n_cos} 处）",
                    minor=True,
                    note=f"灵衣一览（替换 {n_cos} 处）",
                )
            )

    return plan


# ---------------------------------------------------------------------------
# 报告输出与落地执行
# ---------------------------------------------------------------------------


def write_stage_report(plan: StagePlan, report_dir: Path) -> tuple[Path, Path]:
    report_dir.mkdir(parents=True, exist_ok=True)
    md_lines = [
        f"# BGO 国服翻译同步预演报告（阶段：{plan.stage}）",
        "",
        f"- 待编辑页面：**{len(plan.edits)}**",
        f"- 待移动页面/文件：**{len(plan.moves)}**",
        f"- 待刷新缓存页面：**{len(plan.purges)}**",
        "",
    ]
    if plan.notes:
        md_lines += ["## 说明", "", *(f"- {n}" for n in plan.notes), ""]
    if plan.moves:
        md_lines += [
            "## 待移动页面 / 文件",
            "",
            "| 原标题 | 新标题 | 原因 |",
            "| --- | --- | --- |",
            *(
                f"| `{m.from_title}` | `{m.to_title}` | {m.reason} |"
                for m in plan.moves
            ),
            "",
        ]
    if plan.edits:
        md_lines += [
            "## 待编辑页面",
            "",
            "| 页面 | 摘要 | 备注 |",
            "| --- | --- | --- |",
            *(f"| `{e.title}` | {e.summary} | {e.note} |" for e in plan.edits),
            "",
        ]

    md_path = report_dir / f"plan-bgo-{plan.stage}.md"
    diff_path = report_dir / f"plan-bgo-{plan.stage}.diff"
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    diff_chunks = [e.diff() for e in plan.edits]
    diff_path.write_text("".join(diff_chunks) or "（无正文改动）\n", encoding="utf-8")
    return md_path, diff_path


async def apply_stage_plan(
    wiki: Wiki,
    plan: StagePlan,
    state: MigrationState,
    state_path: Path,
    *,
    force: bool = False,
) -> tuple[int, int, int, int]:
    """按安全顺序执行编辑 → 移动 → 清缓存，并落盘 ``state.json``。"""
    edited = moved = skipped = failed = 0
    dry_run = wiki.dry_run

    # 先执行主页面正文编辑（非重定向/引用页）→ 再移动 → 再执行引用/重定向页编辑
    # 避免引用页在移动前被改写或主页面移动后标题变更
    move_sources = {m.from_title for m in plan.moves}
    pre_edits = [e for e in plan.edits if e.title in move_sources]
    post_edits = [e for e in plan.edits if e.title not in move_sources]

    async def _run_edit(op: EditOp) -> None:
        nonlocal edited, skipped, failed
        if not force and state.is_done(op.state_key):
            skipped += 1
            return
        try:
            data = await wiki.edit(
                title=op.title,
                text=op.after,
                summary=op.summary,
                baserevid=op.revid,
                basetimestamp=op.timestamp,
                minor=op.minor,
            )
        except Exception as exc:
            failed += 1
            logger.error("编辑 {} 失败：{!r}", op.title, exc)
            if not dry_run:
                state.record(
                    op.state_key, Status.FAILED, op.revid, [plan.stage], str(exc)
                )
                await asyncio.to_thread(state.save, state_path)
        else:
            edited += 1
            new_rev = int(data.get("edit", {}).get("newrevid", op.revid))
            if not dry_run:
                state.record(op.state_key, Status.DONE, new_rev, [plan.stage])
                await asyncio.to_thread(state.save, state_path)
            logger.info("✔ 编辑 {}（{}）", op.title, op.note or op.summary)

    for op in pre_edits:
        await _run_edit(op)

    for mv in plan.moves:
        if not force and state.is_done(mv.state_key):
            skipped += 1
            continue
        try:
            await wiki.move(
                mv.from_title,
                mv.to_title,
                mv.reason,
                movetalk=mv.movetalk,
                noredirect=mv.noredirect,
            )
        except Exception as exc:
            failed += 1
            logger.error("移动 {} → {} 失败：{!r}", mv.from_title, mv.to_title, exc)
            if not dry_run:
                state.record(mv.state_key, Status.FAILED, 0, [plan.stage], str(exc))
                await asyncio.to_thread(state.save, state_path)
        else:
            moved += 1
            if not dry_run:
                state.record(mv.state_key, Status.DONE, 0, [plan.stage])
                await asyncio.to_thread(state.save, state_path)
            logger.info("✔ 移动 {} → {}", mv.from_title, mv.to_title)

    for op in post_edits:
        await _run_edit(op)

    if plan.purges and not dry_run:
        try:
            purged = await wiki.purge(plan.purges)
            logger.info("✔ 已刷新 {} 个页面缓存：{}", purged, ", ".join(plan.purges))
        except WikiError as exc:
            logger.warning("刷新缓存失败：{!r}", exc)

    return edited, moved, skipped, failed


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="BGO 国服全站翻译同步脚本（默认只读预演）")
    ap.add_argument(
        "--stage",
        choices=["ce-legacy", "cc", "catalog", "servants", "events", "all"],
        default="all",
        help="执行阶段（建议顺序：ce-legacy → cc → catalog → servants → events）",
    )
    ap.add_argument("-c", "--config", type=Path, help="配置文件路径")
    ap.add_argument("--data-dir", type=Path, help="国服主数据目录")
    ap.add_argument("--apply", action="store_true", help="真正写回 fgo.wiki")
    ap.add_argument("--dry-run", action="store_true", help="空跑 apply 流程")
    ap.add_argument("--delay", type=float, default=None, help="覆盖 edit_delay（秒）")
    ap.add_argument("--force", action="store_true", help="忽略 state.json 已完成记录")
    ap.add_argument("-v", "--verbose", action="store_true", help="输出 DEBUG 日志")
    return ap.parse_args()


async def main() -> None:
    ns = parse_args()
    set_level("DEBUG" if ns.verbose else "INFO")
    cfg = load_config(ns.config)
    if ns.delay is not None:
        cfg.client.edit_delay = ns.delay
    game_dir = ns.data_dir or _resolve(cfg.paths.game_data_dir)
    report_dir = _resolve(cfg.paths.report_dir)
    state_path = _resolve(cfg.paths.state_path)

    write_mode = ns.apply and not ns.dry_run
    stages = (
        ["ce-legacy", "cc", "catalog", "servants", "events"]
        if ns.stage == "all"
        else [ns.stage]
    )

    async with Wiki(
        cfg.api_url, cfg.user_agent, cfg.client, dry_run=not write_mode
    ) as wiki:
        if write_mode:
            await wiki.login(*get_settings().require_credentials())
        state = MigrationState.load(state_path)

        for st in stages:
            logger.info("========== 开始阶段：{} ==========", st)
            if st == "catalog":
                plan = await plan_stage_catalog(wiki)
            elif st == "ce-legacy":
                plan = await plan_stage_ce_legacy(wiki, game_dir)
            elif st == "cc":
                plan = await plan_stage_cc(wiki, game_dir)
            elif st == "servants":
                plan = await plan_stage_servants(wiki)
            elif st == "events":
                plan = await plan_stage_events(wiki, game_dir)
            else:
                raise ValueError(f"未知阶段：{st}")

            md_path, diff_path = write_stage_report(plan, report_dir)
            print(
                f"[{st}] 预演：编辑 {len(plan.edits)} 页 | 移动 {len(plan.moves)} 项 | "
                f"清缓存 {len(plan.purges)} 页 → {md_path.name} / {diff_path.name}"
            )
            for note in plan.notes:
                print(f"  - {note}")

            if ns.apply:
                ed, mv, sk, fl = await apply_stage_plan(
                    wiki, plan, state, state_path, force=ns.force
                )
                print(f"[{st}] 执行完毕：编辑 {ed}、移动 {mv}、跳过 {sk}、失败 {fl}")


if __name__ == "__main__":
    asyncio.run(main())
