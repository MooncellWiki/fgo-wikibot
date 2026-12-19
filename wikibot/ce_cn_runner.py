"""礼装国服翻译同步的异步编排层：抓取 → 预演规划 → 落地执行。

供 ``wikibot ce-cn`` CLI 子命令与 ``scripts/ce_cn_translate_apply.py`` 共用。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from wikibot.ce_cn import (
    SKIP_REF_NAMESPACES,
    CeCnPlanBundle,
    CeUpdatePlan,
    RefEditPlan,
    extract_ce_id,
    plan_ce_page,
    rewrite_backlink_page_multi,
    rewrite_crafts_csv_page,
    rewrite_data_list_page,
    rewrite_redirect_page,
)
from wikibot.gamedata import load_craft_essences
from wikibot.log import logger
from wikibot.state import MigrationState, Status
from wikibot.wiki import Wiki, WikiError, gather_limited

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from wikibot.config import Config
    from wikibot.models import Page

_ACTION_LABELS = {
    "rename": "改名",
    "sync_name_param": "同步名称",
    "illustrator": "画师",
    "skill_typo": "持有技能修正",
    "event_skill": "活动技能",
    "cn_comment": "官中解说",
    "fill_comment": "补充解说",
}


@dataclass(frozen=True)
class CeCnOptions:
    """单次 ``plan`` / ``apply`` 运行的开关选项。"""

    ids: tuple[int, ...] = ()
    start_id: int | None = None
    end_id: int | None = None
    include_extra: bool = True
    limit: int = 0
    do_comment: bool = True
    do_rename: bool = True
    do_event_skill: bool = True
    do_illustrator: bool = True
    overwrite_cn_comment: bool = False
    include_refs: bool = True
    include_data_pages: bool = True


@dataclass
class ApplyResult:
    """落地执行统计。"""

    pages_edited: int = 0
    pages_moved: int = 0
    files_moved: int = 0
    refs_edited: int = 0
    data_edited: int = 0
    skipped: int = 0
    failed: int = 0


def resolve_target_ids(cfg: "Config", opts: CeCnOptions) -> list[int]:
    """决定本次处理的礼装编号列表。"""
    if opts.ids:
        target = sorted(set(opts.ids))
    else:
        target = cfg.ce_cn.target_ids(
            start_id=opts.start_id,
            end_id=opts.end_id,
            include_extra=opts.include_extra,
        )
    if opts.limit > 0:
        target = target[: opts.limit]
    return target


async def build_ce_cn_plan(
    wiki: Wiki,
    cfg: "Config",
    game_data_dir: Path,
    opts: CeCnOptions,
) -> CeCnPlanBundle:
    """只读预演：结合本地 ``1004/`` 主数据与线上 Wiki 页面生成完整同步计划。"""
    ce_map = await asyncio.to_thread(load_craft_essences, game_data_dir)
    target_ids = resolve_target_ids(cfg, opts)
    logger.info(
        "准备检查 {} 张概念礼装（主数据共 {} 张）", len(target_ids), len(ce_map)
    )

    missing_in_data = [cid for cid in target_ids if cid not in ce_map]
    query_ids = [cid for cid in target_ids if cid in ce_map]
    redirect_titles = [f"礼装{cid}" for cid in query_ids]

    pages_by_id: dict[int, Page] = {}
    async for page in wiki.fetch_pages(redirect_titles, redirects=True):
        if page.missing:
            continue
        cid = extract_ce_id(page.content)
        if cid is not None:
            pages_by_id[cid] = page

    missing_ids = sorted(
        set(missing_in_data) | {cid for cid in query_ids if cid not in pages_by_id}
    )

    ce_plans: list[CeUpdatePlan] = []
    for cid in query_ids:
        page = pages_by_id.get(cid)
        if page is None:
            continue
        plan = plan_ce_page(
            page,
            ce_map[cid],
            cfg.ce_cn,
            do_comment=opts.do_comment,
            do_rename=opts.do_rename,
            do_event_skill=opts.do_event_skill,
            do_illustrator=opts.do_illustrator,
            overwrite_cn_comment=opts.overwrite_cn_comment,
        )
        ce_plans.append(plan)

    renamed = [p for p in ce_plans if p.needs_rename]
    if renamed:
        await _check_rename_collisions(wiki, renamed)

    ref_edits: list[RefEditPlan] = []
    skipped_refs: list[tuple[int, str, str]] = []
    if renamed and opts.include_refs:
        ref_edits, skipped_refs = await _plan_reference_edits(
            wiki, cfg, ce_plans, renamed
        )

    data_edits: list[RefEditPlan] = []
    if renamed and opts.include_data_pages and cfg.ce_cn.data_pages:
        data_edits = await _plan_data_page_edits(wiki, cfg, renamed)

    return CeCnPlanBundle(
        ce_plans=ce_plans,
        ref_edits=ref_edits,
        data_edits=data_edits,
        skipped_refs=skipped_refs,
        missing_ids=missing_ids,
    )


async def _check_rename_collisions(wiki: Wiki, renamed: Sequence[CeUpdatePlan]) -> None:
    """批量校验改名目标页是否已存在，以及卡面原图/目标图的存在状态。"""
    to_check: list[str] = []
    for plan in renamed:
        to_check.append(plan.new_title)
        for fm in plan.file_moves:
            to_check.append(fm.from_file)
            to_check.append(fm.to_file)

    exists_map = await wiki.check_pages(to_check)
    for plan in renamed:
        if exists_map.get(plan.new_title, False):
            plan.target_exists = True
            plan.warnings.append(f"目标页面已存在：{plan.new_title}")
        for fm in plan.file_moves:
            fm.old_exists = exists_map.get(fm.from_file, False)
            fm.target_exists = exists_map.get(fm.to_file, False)
            if not fm.old_exists:
                plan.warnings.append(f"原卡面文件不存在：{fm.from_file}")
            if fm.target_exists:
                plan.warnings.append(f"目标卡面文件已存在：{fm.to_file}")


async def _plan_reference_edits(
    wiki: Wiki,
    cfg: "Config",
    all_ce_plans: Sequence[CeUpdatePlan],
    renamed: Sequence[CeUpdatePlan],
) -> tuple[list[RefEditPlan], list[tuple[int, str, str]]]:
    """发现并聚合全部改名礼装的站内反向链接、嵌入与 ``礼装XXXX`` 重定向改动。"""
    data_page_set = set(cfg.ce_cn.data_pages)
    ce_title_set = {p.old_title for p in all_ce_plans}

    async def discover_one(
        plan: CeUpdatePlan,
    ) -> tuple[CeUpdatePlan, list[tuple[str, int]]]:
        refs: dict[str, int] = {f"礼装{plan.collection_no}": 0}
        async for ref in wiki.iter_backlinks(plan.old_title):
            refs.setdefault(ref.title, ref.ns)
        async for ref in wiki.iter_embeddedin(plan.old_title):
            refs.setdefault(ref.title, ref.ns)
        for fm in plan.file_moves:
            async for ref in wiki.iter_imageusage(fm.from_file):
                refs.setdefault(ref.title, ref.ns)
        # 推荐召唤页经 SMW 属性 [[推荐召唤礼装::...]] 关联，不会出现在 backlinks 中
        for title in await wiki.smw_ask(
            f"[[推荐召唤礼装::{plan.old_title}]]|limit=500"
        ):
            refs.setdefault(title, 0)
        return plan, list(refs.items())

    discovered = await gather_limited(
        cfg.client.concurrency,
        [lambda p=p: discover_one(p) for p in renamed],
    )

    ref_to_plans: dict[str, list[CeUpdatePlan]] = {}
    ref_ns: dict[str, int] = {}
    skipped_refs: list[tuple[int, str, str]] = []

    for plan, items in discovered:
        for title, ns in items:
            if title == plan.old_title or title in data_page_set:
                continue
            if ns in SKIP_REF_NAMESPACES:
                skipped_refs.append((plan.collection_no, plan.old_title, title))
                continue
            ref_to_plans.setdefault(title, []).append(plan)
            ref_ns[title] = ns

    if not ref_to_plans:
        return [], skipped_refs

    logger.info("抓取 {} 个关联引用页以检查改名联动", len(ref_to_plans))
    ref_pages: dict[str, Page] = {}
    async for page in wiki.fetch_pages(sorted(ref_to_plans)):
        if not page.missing:
            ref_pages[page.title] = page

    redirect_by_title = {f"礼装{p.collection_no}": p for p in renamed}
    ref_edits: list[RefEditPlan] = []

    for title in sorted(ref_to_plans):
        page = ref_pages.get(title)
        if page is None:
            continue
        plans_for_ref = ref_to_plans[title]

        if title in redirect_by_title:
            owner = redirect_by_title[title]
            after = rewrite_redirect_page(
                page.content, owner.old_title, owner.new_title
            )
            if after != page.content:
                ref_edits.append(
                    RefEditPlan(
                        title=title,
                        ns=page.ns,
                        revid=page.revid,
                        timestamp=page.timestamp,
                        kind="redirect",
                        ce_ids=[owner.collection_no],
                        before=page.content,
                        after=after,
                        replacements=1,
                    )
                )
            continue

        # 避免和礼装页自身编辑发生二次提交冲突；仅当确实存在正文引用时另行告警
        rename_specs = [
            (
                p.old_title,
                p.new_title,
                [(fm.old_pic, fm.new_pic) for fm in p.file_moves],
            )
            for p in plans_for_ref
        ]
        after, count, residuals = rewrite_backlink_page_multi(
            page.content, rename_specs
        )
        if title in ce_title_set and after == page.content and not residuals:
            continue
        if after != page.content or residuals:
            ref_edits.append(
                RefEditPlan(
                    title=title,
                    ns=page.ns,
                    revid=page.revid,
                    timestamp=page.timestamp,
                    kind="backlink",
                    ce_ids=sorted({p.collection_no for p in plans_for_ref}),
                    before=page.content,
                    after=after,
                    replacements=count,
                    residual_lines=residuals,
                )
            )

    return ref_edits, skipped_refs


async def _plan_data_page_edits(
    wiki: Wiki, cfg: "Config", renamed: Sequence[CeUpdatePlan]
) -> list[RefEditPlan]:
    """把全部改名聚合成 ``礼装图鉴/数据`` 与 ``微件:CraftsList/data`` 各一次编辑。"""
    renames_by_id = {p.collection_no: (p.old_title, p.new_title) for p in renamed}
    ce_ids = sorted(renames_by_id)
    out: list[RefEditPlan] = []

    async for page in wiki.fetch_pages(cfg.ce_cn.data_pages):
        if page.missing:
            continue
        if page.title == "礼装图鉴/数据":
            after, count = rewrite_data_list_page(page.content, renames_by_id)
            kind = "data_list"
        elif page.title == "微件:CraftsList/data":
            after, count = rewrite_crafts_csv_page(page.content, renames_by_id)
            kind = "crafts_csv"
        else:
            continue
        if after != page.content:
            out.append(
                RefEditPlan(
                    title=page.title,
                    ns=page.ns,
                    revid=page.revid,
                    timestamp=page.timestamp,
                    kind=kind,
                    ce_ids=ce_ids,
                    before=page.content,
                    after=after,
                    replacements=count,
                )
            )
    return out


# ---------------------------------------------------------------------------
# 落地执行
# ---------------------------------------------------------------------------


def _ce_edit_summary(plan: CeUpdatePlan) -> str:
    labels = [_ACTION_LABELS.get(a, a) for a in plan.actions]
    detail = "、".join(labels) if labels else "国服翻译"
    return f"机器人：同步礼装国服翻译（#{plan.collection_no} {detail}）"


def _ts_str(ts: object) -> str | None:
    if ts is None:
        return None
    iso = getattr(ts, "isoformat", None)
    return iso().replace("+00:00", "Z") if callable(iso) else None


async def apply_ce_cn_plan(
    wiki: Wiki,
    bundle: CeCnPlanBundle,
    cfg: "Config",
    state: MigrationState,
    state_path: Path,
    *,
    force: bool = False,
) -> ApplyResult:
    """按安全顺序执行计划：编辑礼装页 → 移动页面/卡面 → 更新引用页 → 更新数据页。"""
    res = ApplyResult()
    dry_run = wiki.dry_run
    suppress = cfg.ce_cn.suppress_redirect

    # 1. 礼装页正文编辑、改名移动与卡面文件移动
    for plan in bundle.ce_plans:
        # 1a. 编辑礼装页正文
        if plan.page_changed:
            key = f"ce:{plan.collection_no}:edit"
            if not force and state.is_done(key):
                res.skipped += 1
            else:
                try:
                    data = await wiki.edit(
                        title=plan.old_title,
                        text=plan.after,
                        summary=_ce_edit_summary(plan),
                        baserevid=plan.revid,
                        basetimestamp=_ts_str(plan.timestamp),
                    )
                except (WikiError, OSError, httpx.HTTPError) as exc:
                    res.failed += 1
                    logger.error(
                        "#{} {} 编辑失败：{!r}", plan.collection_no, plan.old_title, exc
                    )
                    if not dry_run:
                        state.record(
                            key, Status.FAILED, plan.revid, plan.actions, str(exc)
                        )
                        await asyncio.to_thread(state.save, state_path)
                    continue
                res.pages_edited += 1
                new_revid = int(data.get("edit", {}).get("newrevid", plan.revid))
                if not dry_run:
                    state.record(key, Status.DONE, new_revid, plan.actions)
                    await asyncio.to_thread(state.save, state_path)
                logger.info(
                    "✔ 编辑 #{} {}（{}）",
                    plan.collection_no,
                    plan.old_title,
                    "、".join(plan.actions),
                )

        # 1b. 移动礼装页
        if plan.needs_rename:
            key = f"ce:{plan.collection_no}:move"
            if plan.target_exists:
                res.failed += 1
                logger.error(
                    "跳过移动 #{} {} → {}：目标页面已存在",
                    plan.collection_no,
                    plan.old_title,
                    plan.new_title,
                )
            elif not force and state.is_done(key):
                res.skipped += 1
            else:
                reason = (
                    f"机器人：礼装国服译名同步（#{plan.collection_no} "
                    f"“{plan.old_title}”→“{plan.new_title}”）"
                )
                try:
                    await wiki.move(
                        plan.old_title,
                        plan.new_title,
                        reason,
                        movetalk=True,
                        noredirect=suppress,
                    )
                except (WikiError, OSError, httpx.HTTPError) as exc:
                    res.failed += 1
                    logger.error(
                        "#{} 移动 {} → {} 失败：{!r}",
                        plan.collection_no,
                        plan.old_title,
                        plan.new_title,
                        exc,
                    )
                    if not dry_run:
                        state.record(key, Status.FAILED, plan.revid, ["move"], str(exc))
                        await asyncio.to_thread(state.save, state_path)
                else:
                    res.pages_moved += 1
                    if not dry_run:
                        state.record(key, Status.DONE, plan.revid, ["move"])
                        await asyncio.to_thread(state.save, state_path)
                    logger.info(
                        "✔ 移动页面 #{} {} → {}",
                        plan.collection_no,
                        plan.old_title,
                        plan.new_title,
                    )

        # 1c. 移动卡面文件
        for fm in plan.file_moves:
            key = f"file:{fm.from_file}"
            if fm.old_exists is False or fm.target_exists:
                res.failed += 1
                logger.error(
                    "跳过移动文件 {} → {}（原图存在={}，目标存在={}）",
                    fm.from_file,
                    fm.to_file,
                    fm.old_exists,
                    fm.target_exists,
                )
                continue
            if not force and state.is_done(key):
                res.skipped += 1
                continue
            reason = (
                f"机器人：礼装国服译名同步（#{plan.collection_no} "
                f"“{plan.old_title}”→“{plan.new_title}”）"
            )
            try:
                await wiki.move(
                    fm.from_file,
                    fm.to_file,
                    reason,
                    movetalk=False,
                    noredirect=suppress,
                )
            except (WikiError, OSError, httpx.HTTPError) as exc:
                res.failed += 1
                logger.error(
                    "移动文件 {} → {} 失败：{!r}", fm.from_file, fm.to_file, exc
                )
                if not dry_run:
                    state.record(key, Status.FAILED, 0, ["file_move"], str(exc))
                    await asyncio.to_thread(state.save, state_path)
            else:
                res.files_moved += 1
                if not dry_run:
                    state.record(key, Status.DONE, 0, ["file_move"])
                    await asyncio.to_thread(state.save, state_path)
                logger.info("✔ 移动文件 {} → {}", fm.from_file, fm.to_file)

    # 2. 更新站内引用页与礼装重定向页
    for ref in bundle.ref_edits:
        if not ref.changed:
            continue
        ids_tag = ",".join(f"#{i}" for i in ref.ce_ids)
        key = f"ref:{ref.title}:{ids_tag}"
        if not force and state.is_done(key):
            res.skipped += 1
            continue
        summary = (
            f"机器人：同步礼装国服译名引用（{ids_tag}，替换 {ref.replacements} 处）"
        )
        try:
            data = await wiki.edit(
                title=ref.title,
                text=ref.after,
                summary=summary,
                baserevid=ref.revid,
                basetimestamp=_ts_str(ref.timestamp),
                minor=True,
            )
        except (WikiError, OSError, httpx.HTTPError) as exc:
            res.failed += 1
            logger.error("引用页 {} 更新失败：{!r}", ref.title, exc)
            if not dry_run:
                state.record(key, Status.FAILED, ref.revid, [ref.kind], str(exc))
                await asyncio.to_thread(state.save, state_path)
        else:
            res.refs_edited += 1
            new_revid = int(data.get("edit", {}).get("newrevid", ref.revid))
            if not dry_run:
                state.record(key, Status.DONE, new_revid, [ref.kind])
                await asyncio.to_thread(state.save, state_path)
            logger.info("✔ 更新引用页 {}（{} 处）", ref.title, ref.replacements)

    # 3. 批量更新数据汇总页（礼装图鉴/数据、微件:CraftsList/data）
    for data_edit in bundle.data_edits:
        if not data_edit.changed:
            continue
        ids_tag = (
            f"{data_edit.ce_ids[0]}-{data_edit.ce_ids[-1]}x{len(data_edit.ce_ids)}"
            if data_edit.ce_ids
            else "0"
        )
        key = f"data:{data_edit.title}:{ids_tag}"
        if not force and state.is_done(key):
            res.skipped += 1
            continue
        summary = f"机器人：同步礼装国服译名数据（共 {data_edit.replacements} 条）"
        try:
            data = await wiki.edit(
                title=data_edit.title,
                text=data_edit.after,
                summary=summary,
                baserevid=data_edit.revid,
                basetimestamp=_ts_str(data_edit.timestamp),
            )
        except (WikiError, OSError, httpx.HTTPError) as exc:
            res.failed += 1
            logger.error("数据页 {} 更新失败：{!r}", data_edit.title, exc)
            if not dry_run:
                state.record(
                    key, Status.FAILED, data_edit.revid, [data_edit.kind], str(exc)
                )
                await asyncio.to_thread(state.save, state_path)
        else:
            res.data_edited += 1
            new_revid = int(data.get("edit", {}).get("newrevid", data_edit.revid))
            if not dry_run:
                state.record(key, Status.DONE, new_revid, [data_edit.kind])
                await asyncio.to_thread(state.save, state_path)
            logger.info(
                "✔ 更新数据页 {}（{} 条）", data_edit.title, data_edit.replacements
            )

    return res
