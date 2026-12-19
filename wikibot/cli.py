"""命令行入口。

典型流程::

    wikibot check                        # 连通性自检（fgo.wiki API + 1004 游戏数据）
    wikibot ce-cn plan                   # 礼装国服翻译预演：出清单与全量 diff，不写
    wikibot --dry-run ce-cn apply        # 空跑一遍确认无误
    wikibot ce-cn apply                  # 真写（防冲突，进度记在 state.json）
    wikibot scan -t template             # 通用规则扫描
    wikibot plan -t template             # 通用规则预演
    wikibot apply -t template --dry-run  # 通用规则空跑
"""

import asyncio
import functools
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click
import httpx

from wikibot import __version__
from wikibot.cache import PageCache
from wikibot.ce_cn import write_ce_cn_report
from wikibot.ce_cn_runner import CeCnOptions, apply_ce_cn_plan, build_ce_cn_plan
from wikibot.config import Config, get_settings, load_config, repo_root
from wikibot.gamedata import load_craft_essences
from wikibot.log import logger, set_level
from wikibot.models import Page, PageChange, ScanHit
from wikibot.pipeline import (
    apply_rules,
    scan_page,
    summarize_hits,
    write_plan_report,
    write_scan_report,
)
from wikibot.rules import Rule, build_registry
from wikibot.source import ApiSource, CacheSource, PageSource
from wikibot.state import MigrationState, Status
from wikibot.wiki import Wiki, WikiError


def coro[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, R]:
    """让 click 能挂异步命令。"""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@dataclass
class App:
    """各命令共享的上下文。"""

    config: Config
    dry_run: bool

    def path(self, value: Path) -> Path:
        """相对路径按仓库根目录解析，免得在哪跑就把产物拉到哪。"""
        return value if value.is_absolute() else repo_root() / value

    def rules(self, ids: Sequence[str]) -> list[Rule]:
        return build_registry(self.config).select(ids)

    def make_wiki(self, *, dry_run: bool | None = None) -> Wiki:
        return Wiki(
            self.config.api_url,
            self.config.user_agent,
            self.config.client,
            dry_run=self.dry_run if dry_run is None else dry_run,
        )

    async def open_source(self, source: str, login: bool = False) -> PageSource:
        if source == "cache":
            return CacheSource(PageCache(self.path(self.config.paths.cache_dir)))
        wiki = self.make_wiki()
        if login:
            username, password = get_settings().require_credentials()
            await wiki.login(username, password)
        return ApiSource(wiki, self.config)


pass_app = click.make_pass_decorator(App)

TARGET_OPTION = click.option(
    "-t",
    "--target",
    default="ce",
    show_default=True,
    help="config.toml 里的目标集合",
)
SOURCE_OPTION = click.option(
    "--source",
    type=click.Choice(["api", "cache"]),
    default="api",
    show_default=True,
    help="读哪儿：api=线上，cache=本地 cache/ 快照",
)
RULE_OPTION = click.option(
    "-r", "--rule", "rule_ids", multiple=True, help="只跑指定规则，可重复；默认全跑"
)
LIMIT_OPTION = click.option(
    "-n", "--limit", type=int, default=0, help="最多处理几个页面"
)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "-V", "--version")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="配置文件路径，默认 config.toml",
)
@click.option("-v", "--verbose", is_flag=True, help="打印 DEBUG 日志")
@click.option("--dry-run", is_flag=True, help="所有写操作只打日志不落地")
@click.pass_context
def cli(
    ctx: click.Context, config_path: Path | None, verbose: bool, dry_run: bool
) -> None:
    """fgo.wiki（Mooncell）维护机器人。"""
    set_level("DEBUG" if verbose else "INFO")
    ctx.obj = App(config=load_config(config_path), dry_run=dry_run)


# --------------------------------------------------------------------------
# 只读与通用命令
# --------------------------------------------------------------------------


@cli.command("rules")
@pass_app
def list_rules(app: App) -> None:
    """列出全部规则。"""
    registry = build_registry(app.config)
    click.echo(f"共 {len(registry)} 条规则（detect = 只报告，rewrite = 会改写）\n")
    for rule in registry:
        kind = "detect " if rule.detect_only else "rewrite"
        click.echo(f"  {kind}  {rule.id:<24}{rule.description}")


@cli.command("targets")
@pass_app
def list_targets(app: App) -> None:
    """列出配置里的目标集合。"""
    for name, target in app.config.targets.items():
        ns = ", ".join(str(n) for n in target.namespaces)
        cat = f" cat={target.category}" if target.category else ""
        click.echo(f"  {name:<12}ns=[{ns}]{cat}  {target.description}")


@cli.command()
@pass_app
@coro
async def check(app: App) -> None:
    """连通性自检：线上 API 登录、权限检查与本地游戏数据。"""
    click.echo(f"api_url  {app.config.api_url}")
    settings = get_settings()

    async with app.make_wiki() as wiki:
        try:
            general = (await wiki.siteinfo())["general"]
            click.echo(f"  站点     {general['sitename']}（{general['generator']}）")
            if settings.username and settings.password.get_secret_value():
                await wiki.login(
                    settings.username, settings.password.get_secret_value()
                )
                info = await wiki.userinfo()
                groups = ", ".join(info.get("groups", []))
                rights = set(info.get("rights", []))
                click.echo(f"  登录     {info['name']}（{groups}）")
                needed = ("bot", "edit", "move", "movefile", "suppressredirect")
                missing_rights = [r for r in needed if r not in rights]
                if missing_rights:
                    click.secho(
                        f"  权限提醒 缺少：{', '.join(missing_rights)}", fg="yellow"
                    )
                else:
                    click.echo(
                        "  权限     bot/edit/move/movefile/suppressredirect 齐全"
                    )
            else:
                click.echo("  登录     跳过：未配置 WIKI_USERNAME / WIKI_PASSWORD")
        except (WikiError, OSError, httpx.HTTPError) as exc:
            click.secho(f"  API 不可用：{exc}", fg="red")

    game_dir = app.path(app.config.paths.game_data_dir)
    click.echo(f"\ngamedata {game_dir}")
    try:
        ce_map = await asyncio.to_thread(load_craft_essences, game_dir)
        target_ids = app.config.ce_cn.target_ids()
        in_data = sum(1 for cid in target_ids if cid in ce_map)
        click.echo(f"  概念礼装 共 {len(ce_map)} 条主数据（最大编号 {max(ce_map)}）")
        click.echo(
            f"  同步范围 {app.config.ce_cn.start_id}..{app.config.ce_cn.end_id}"
            f" + extra({len(app.config.ce_cn.extra_ids)})"
            f" - skip({len(app.config.ce_cn.skip_ids)})"
            f" = {len(target_ids)} 张（主数据命中 {in_data}）"
        )
    except Exception as exc:
        click.secho(f"  主数据不可用：{exc}", fg="red")


@cli.command()
@TARGET_OPTION
@SOURCE_OPTION
@LIMIT_OPTION
@pass_app
@coro
async def pages(app: App, target: str, source: str, limit: int) -> None:
    """列出目标集合里的页面标题。"""
    target_config = app.config.target(target)
    async with await app.open_source(source) as src:
        count = 0
        async for ref in src.iter_refs(target_config):
            click.echo(ref.title)
            count += 1
            if limit and count >= limit:
                break
    click.echo(f"\n共 {count} 个页面", err=True)


@cli.command()
@TARGET_OPTION
@LIMIT_OPTION
@pass_app
@coro
async def fetch(app: App, target: str, limit: int) -> None:
    """把页面正文抓到本地 cache/，之后可离线跑 scan / plan。"""
    cache = PageCache(app.path(app.config.paths.cache_dir))
    target_config = app.config.target(target)
    count = 0
    async with await app.open_source("api") as src:
        async for page in src.iter_pages(target_config):
            if page.missing:
                continue
            await asyncio.to_thread(cache.store, page)
            count += 1
            if count % 200 == 0:
                logger.info("已抓取 {} 个页面", count)
            if limit and count >= limit:
                break
    await asyncio.to_thread(cache.save_index)
    click.echo(f"已缓存 {count} 个页面到 {cache.root}")


@cli.command()
@TARGET_OPTION
@SOURCE_OPTION
@RULE_OPTION
@LIMIT_OPTION
@click.option("--report/--no-report", default=True, help="是否写报告文件")
@click.option("--show", type=int, default=0, help="额外打印前 N 条命中明细")
@pass_app
@coro
async def scan(
    app: App,
    target: str,
    source: str,
    rule_ids: tuple[str, ...],
    limit: int,
    report: bool,
    show: int,
) -> None:
    """摸底：统计目标集合里有多少命中，出报告。"""
    rules = app.rules(rule_ids)
    target_config = app.config.target(target)
    hits: list[ScanHit] = []
    scanned = 0

    async with await app.open_source(source) as src:
        async for page in src.iter_pages(target_config):
            if page.missing:
                continue
            hits.extend(scan_page(page, rules))
            scanned += 1
            if limit and scanned >= limit:
                break

    stats = summarize_hits(hits)
    click.echo(f"扫描 {scanned} 个页面，命中 {len(hits)} 处\n")
    click.echo(f"  {'规则':<26}{'次数':>8}{'页面':>8}")
    for rule_id, count in stats["hits"].most_common():
        click.echo(f"  {rule_id:<26}{count:>8}{stats['pages'][rule_id]:>8}")

    for hit in hits[:show]:
        click.echo(f"\n  {hit.title}:{hit.line_no}  [{hit.rule_id}]\n    {hit.line}")

    if report and hits:
        md, jsonl = await asyncio.to_thread(
            write_scan_report, hits, app.path(app.config.paths.report_dir), target
        )
        click.echo(f"\n报告：{md}\n明细：{jsonl}")


@cli.command()
@TARGET_OPTION
@SOURCE_OPTION
@RULE_OPTION
@LIMIT_OPTION
@click.option("--report/--no-report", default=True, help="是否写报告文件")
@click.option("--show", type=int, default=0, help="打印前 N 个页面的 diff")
@pass_app
@coro
async def plan(
    app: App,
    target: str,
    source: str,
    rule_ids: tuple[str, ...],
    limit: int,
    report: bool,
    show: int,
) -> None:
    """预演：规则会把页面改成什么样，只算不写。"""
    rules = app.rules(rule_ids)
    _warn_if_all_detect(rules)
    target_config = app.config.target(target)
    changes: list[PageChange] = []

    async with await app.open_source(source) as src:
        async for page in src.iter_pages(target_config):
            if page.missing:
                continue
            changes.append(apply_rules(page, rules))
            if limit and len(changes) >= limit:
                break

    changed = [c for c in changes if c.changed]
    click.echo(f"检查 {len(changes)} 个页面，{len(changed)} 个会被改动")
    for change in changed[:show]:
        click.echo(f"\n=== {change.title}  [{change.summary_line()}]")
        click.echo(change.diff())

    if report:
        md, diff = await asyncio.to_thread(
            write_plan_report, changes, app.path(app.config.paths.report_dir), target
        )
        click.echo(f"\n报告：{md}\ndiff：{diff}")


@cli.command()
@TARGET_OPTION
@RULE_OPTION
@LIMIT_OPTION
@click.option("--summary", default="", help="编辑摘要，默认按命中的规则自动生成")
@click.option("--yes", is_flag=True, help="跳过确认")
@click.option("--force", is_flag=True, help="重新处理 state.json 里已标记完成的页面")
@pass_app
@coro
async def apply(
    app: App,
    target: str,
    rule_ids: tuple[str, ...],
    limit: int,
    summary: str,
    yes: bool,
    force: bool,
) -> None:
    """把通用规则改动写回 Wiki（带 baserevid 防冲突）。"""
    rules = app.rules(rule_ids)
    _warn_if_all_detect(rules)
    target_config = app.config.target(target)
    state_path = app.path(app.config.paths.state_path)
    state = await asyncio.to_thread(MigrationState.load, state_path)

    source = await app.open_source("api", login=not app.dry_run)
    assert isinstance(source, ApiSource)
    wiki = source.wiki

    async with source:
        titles = [
            ref.title
            async for ref in source.iter_refs(target_config)
            if force or not state.is_done(ref.title)
        ]
        click.echo(f"目标 {target}：{len(titles)} 个待检查页面")

        pending: list[tuple[Page, PageChange]] = []
        async for page in source.fetch_pages(titles):
            if page.missing:
                continue
            change = apply_rules(page, rules)
            if change.changed:
                pending.append((page, change))
            if limit and len(pending) >= limit:
                break

        if not pending:
            click.echo("没有页面需要改动。")
            return

        click.echo(f"{len(pending)} 个页面会被改动：")
        for _, change in pending[:20]:
            click.echo(f"  {change.title}  [{change.summary_line()}]")
        if len(pending) > 20:
            click.echo(f"  …… 其余 {len(pending) - 20} 个见 plan 报告")

        if not yes and not app.dry_run:
            click.confirm(f"确认提交到 {app.config.api_url}？", abort=True)

        done = failed = 0
        for page, change in pending:
            text = summary or _default_summary(change)
            try:
                result = await wiki.edit(
                    title=page.title,
                    text=change.after,
                    summary=text,
                    baserevid=page.revid,
                    basetimestamp=(
                        page.timestamp.isoformat().replace("+00:00", "Z")
                        if page.timestamp
                        else None
                    ),
                )
            except (WikiError, OSError, httpx.HTTPError) as exc:
                failed += 1
                logger.error("{} 提交失败：{!r}", page.title, exc)
                state.record(
                    page.title, Status.FAILED, page.revid, change.rule_ids, str(exc)
                )
                continue
            done += 1
            new_revid = result.get("edit", {}).get("newrevid", page.revid)
            state.record(page.title, Status.DONE, int(new_revid), change.rule_ids)
            logger.info("[{}/{}] {}", done + failed, len(pending), page.title)
            await asyncio.to_thread(state.save, state_path)

    await asyncio.to_thread(state.save, state_path)
    click.echo(f"\n完成 {done}，失败 {failed}，进度记在 {state_path}")


@cli.command()
@pass_app
def status(app: App) -> None:
    """看迁移进度。"""
    state_path = app.path(app.config.paths.state_path)
    state = MigrationState.load(state_path)
    if not state.pages:
        click.echo(f"还没有进度记录（{state_path}）")
        return
    counts = state.counts()
    click.echo(f"{state_path}：共 {len(state.pages)} 条记录")
    for name, count in counts.items():
        click.echo(f"  {name:<10}{count}")
    failures = [(t, s) for t, s in state.pages.items() if s.status is Status.FAILED]
    if failures:
        click.echo("\n失败项：")
        for title, entry in failures[:20]:
            click.echo(f"  {title}  {entry.error}")


# --------------------------------------------------------------------------
# 礼装国服翻译同步（ce-cn）
# --------------------------------------------------------------------------


def _ce_cn_common_options(fn: Callable[..., Any]) -> Callable[..., Any]:
    options = [
        click.option(
            "--data-dir",
            type=click.Path(exists=True, file_okay=False, path_type=Path),
            default=None,
            help="FGO 国服主数据目录，默认读 config.toml 的 paths.game_data_dir",
        ),
        click.option(
            "--start", "start_id", type=int, default=None, help="起始礼装编号"
        ),
        click.option("--end", "end_id", type=int, default=None, help="结束礼装编号"),
        click.option(
            "--id",
            "ids",
            type=int,
            multiple=True,
            help="仅处理指定礼装编号，可重复（覆盖 --start/--end）",
        ),
        click.option(
            "--extra/--no-extra",
            "include_extra",
            default=True,
            show_default=True,
            help="是否包含 config.toml 中的 extra_ids（2220~2222 与提前实装礼装）",
        ),
        click.option("-n", "--limit", type=int, default=0, help="最多处理几张礼装"),
        click.option(
            "--comment/--no-comment",
            "do_comment",
            default=True,
            show_default=True,
            help="补充/更新 |官中解说=（空解说填 |解说=）",
        ),
        click.option(
            "--rename/--no-rename",
            "do_rename",
            default=True,
            show_default=True,
            help="改名与移动页面/卡面文件",
        ),
        click.option(
            "--event-skill/--no-event-skill",
            "do_event_skill",
            default=True,
            show_default=True,
            help="更新残留日文的 |活动技能= 与持有技能笔误",
        ),
        click.option(
            "--illustrator/--no-illustrator",
            "do_illustrator",
            default=True,
            show_default=True,
            help="更新日文名 |画师=",
        ),
        click.option(
            "--overwrite-cn-comment",
            is_flag=True,
            help="覆盖已存在的非空 |官中解说=（默认保留人工校对/修正版）",
        ),
        click.option(
            "--refs/--no-refs",
            "include_refs",
            default=True,
            show_default=True,
            help="改名时同步更新站内引用页与 礼装XXXX 重定向",
        ),
        click.option(
            "--data-pages/--no-data-pages",
            "include_data_pages",
            default=True,
            show_default=True,
            help="改名时同步更新 礼装图鉴/数据 与 微件:CraftsList/data",
        ),
    ]
    for opt in reversed(options):
        fn = opt(fn)
    return fn


@cli.group("ce-cn")
def ce_cn_group() -> None:
    """概念礼装国服翻译同步（官中解说 / 改名联动 / 活动技能 / 画师）。"""


@ce_cn_group.command("plan")
@_ce_cn_common_options
@click.option(
    "--report/--no-report", default=True, help="是否写出 Markdown 报告与 diff"
)
@click.option("--show", type=int, default=0, help="在终端打印前 N 页 diff")
@pass_app
@coro
async def ce_cn_plan(
    app: App,
    data_dir: Path | None,
    start_id: int | None,
    end_id: int | None,
    ids: tuple[int, ...],
    include_extra: bool,
    limit: int,
    do_comment: bool,
    do_rename: bool,
    do_event_skill: bool,
    do_illustrator: bool,
    overwrite_cn_comment: bool,
    include_refs: bool,
    include_data_pages: bool,
    report: bool,
    show: int,
) -> None:
    """只读预演：比对 1004 主数据与线上 Wiki，生成改名清单与全量 diff。"""
    opts = CeCnOptions(
        ids=ids,
        start_id=start_id,
        end_id=end_id,
        include_extra=include_extra,
        limit=limit,
        do_comment=do_comment,
        do_rename=do_rename,
        do_event_skill=do_event_skill,
        do_illustrator=do_illustrator,
        overwrite_cn_comment=overwrite_cn_comment,
        include_refs=include_refs,
        include_data_pages=include_data_pages,
    )
    game_dir = data_dir or app.path(app.config.paths.game_data_dir)
    async with app.make_wiki(dry_run=True) as wiki:
        bundle = await build_ce_cn_plan(wiki, app.config, game_dir, opts)

    changed_pages = [p for p in bundle.ce_plans if p.page_changed]
    renamed = [p for p in bundle.ce_plans if p.needs_rename]
    file_moves = [fm for p in bundle.ce_plans for fm in p.file_moves]
    changed_refs = [r for r in bundle.ref_edits if r.changed]
    changed_data = [d for d in bundle.data_edits if d.changed]
    skipped_renames = [p for p in bundle.ce_plans if p.skip_rename_reason]

    click.echo(
        f"检查礼装：{len(bundle.ce_plans)} 张（缺失：{len(bundle.missing_ids)}）"
    )
    click.echo(f"  礼装页正文待改：{len(changed_pages)}")
    click.echo(
        f"  礼装页待改名：  {len(renamed)}（跳过和谐名等 {len(skipped_renames)}）"
    )
    click.echo(f"  卡面文件待移动：{len(file_moves)}")
    click.echo(f"  站内引用待更新：{len(changed_refs)}")
    click.echo(f"  数据汇总待更新：{len(changed_data)}")

    for p in changed_pages[:show]:
        click.echo(f"\n=== #{p.collection_no} {p.old_title} -> {p.new_title}")
        click.echo(p.diff())

    if report:
        md, diff = await asyncio.to_thread(
            write_ce_cn_report, bundle, app.path(app.config.paths.report_dir)
        )
        click.echo(f"\n报告：{md}\ndiff：{diff}")


@ce_cn_group.command("apply")
@_ce_cn_common_options
@click.option("--dry-run", "local_dry_run", is_flag=True, help="空跑不写入")
@click.option("--delay", type=float, default=None, help="覆盖配置里的 edit_delay（秒）")
@click.option("--yes", is_flag=True, help="跳过交互确认")
@click.option("--force", is_flag=True, help="重新处理 state.json 里已标记完成的项")
@pass_app
@coro
async def ce_cn_apply(
    app: App,
    data_dir: Path | None,
    start_id: int | None,
    end_id: int | None,
    ids: tuple[int, ...],
    include_extra: bool,
    limit: int,
    do_comment: bool,
    do_rename: bool,
    do_event_skill: bool,
    do_illustrator: bool,
    overwrite_cn_comment: bool,
    include_refs: bool,
    include_data_pages: bool,
    local_dry_run: bool,
    delay: float | None,
    yes: bool,
    force: bool,
) -> None:
    """将礼装国服翻译同步计划落盘写入 fgo.wiki。"""
    dry_run = app.dry_run or local_dry_run
    if delay is not None:
        app.config.client.edit_delay = delay
    opts = CeCnOptions(
        ids=ids,
        start_id=start_id,
        end_id=end_id,
        include_extra=include_extra,
        limit=limit,
        do_comment=do_comment,
        do_rename=do_rename,
        do_event_skill=do_event_skill,
        do_illustrator=do_illustrator,
        overwrite_cn_comment=overwrite_cn_comment,
        include_refs=include_refs,
        include_data_pages=include_data_pages,
    )
    game_dir = data_dir or app.path(app.config.paths.game_data_dir)
    state_path = app.path(app.config.paths.state_path)
    state = await asyncio.to_thread(MigrationState.load, state_path)

    async with app.make_wiki(dry_run=dry_run) as wiki:
        if not dry_run:
            await wiki.login(*get_settings().require_credentials())
        bundle = await build_ce_cn_plan(wiki, app.config, game_dir, opts)

        md, diff = await asyncio.to_thread(
            write_ce_cn_report, bundle, app.path(app.config.paths.report_dir)
        )
        click.echo(f"已生成预演报告：{md}（diff：{diff}）")

        changed_pages = sum(1 for p in bundle.ce_plans if p.page_changed)
        renamed = sum(1 for p in bundle.ce_plans if p.needs_rename)
        file_moves = sum(len(p.file_moves) for p in bundle.ce_plans)
        changed_refs = sum(1 for r in bundle.ref_edits if r.changed)
        changed_data = sum(1 for d in bundle.data_edits if d.changed)

        if not any([changed_pages, renamed, file_moves, changed_refs, changed_data]):
            click.echo("没有需要执行的改动。")
            return

        click.echo(
            f"即将执行：编辑礼装页 {changed_pages}、移动礼装页 {renamed}、"
            f"移动卡面 {file_moves}、引用页 {changed_refs}、数据页 {changed_data}"
        )
        if not yes and not dry_run:
            click.confirm(f"确认提交到 {app.config.api_url}？", abort=True)

        result = await apply_ce_cn_plan(
            wiki, bundle, app.config, state, state_path, force=force
        )

    click.echo(
        f"\n完成：编辑礼装 {result.pages_edited}，移动页面 {result.pages_moved}，"
        f"移动文件 {result.files_moved}，引用页 {result.refs_edited}，"
        f"数据页 {result.data_edited}，跳过 {result.skipped}，失败 {result.failed}"
    )


def _default_summary(change: PageChange) -> str:
    return f"机器人：批量维护（{change.summary_line()}）"


def _warn_if_all_detect(rules: Sequence[Rule]) -> None:
    if rules and all(rule.detect_only for rule in rules):
        click.secho(
            "选中的规则全是 detect_only（只报告不改写），不会产生任何改动。"
            "用 wikibot scan 看结果，或用 -r 指定可改写的规则。",
            fg="yellow",
        )


def main(args: Any = None) -> None:
    cli(args)
