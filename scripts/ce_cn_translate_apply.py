"""概念礼装 2229~2511（含补漏 2220~2222、提前实装礼装）切换国服翻译脚本。

参照 ``prts-wikibot/scripts/*_apply.py`` 惯例：默认仅只读预演（输出 Markdown 报告与
全量 diff），显式传入 ``--apply`` 才会登录并写回 ``fgo.wiki``。

用法::

    uv run python scripts/ce_cn_translate_apply.py                   # 默认预演
    uv run python scripts/ce_cn_translate_apply.py --id 2229 --show  # 单页 diff
    uv run python scripts/ce_cn_translate_apply.py --apply --dry-run # 空跑编排
    uv run python scripts/ce_cn_translate_apply.py --apply           # 真写
    uv run python scripts/ce_cn_translate_apply.py --apply --yes     # 免确认真写
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wikibot.ce_cn import write_ce_cn_report
from wikibot.ce_cn_runner import CeCnOptions, apply_ce_cn_plan, build_ce_cn_plan
from wikibot.config import get_settings, load_config, repo_root
from wikibot.log import set_level
from wikibot.state import MigrationState
from wikibot.wiki import Wiki


def _resolve(path: Path) -> Path:
    return path if path.is_absolute() else repo_root() / path


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="概念礼装国服翻译同步脚本（默认只读预演）")
    ap.add_argument("-c", "--config", type=Path, help="配置文件路径，默认 config.toml")
    ap.add_argument("--data-dir", type=Path, help="国服主数据目录，默认读 config.toml")
    ap.add_argument("--start", type=int, default=None, help="起始礼装编号")
    ap.add_argument("--end", type=int, default=None, help="结束礼装编号")
    ap.add_argument(
        "--id",
        dest="ids",
        type=int,
        action="append",
        default=[],
        help="指定单个编号（可重复）",
    )
    ap.add_argument(
        "--no-extra", action="store_true", help="不包含 config.toml 里的 extra_ids"
    )
    ap.add_argument("-n", "--limit", type=int, default=0, help="最多处理几张礼装")
    ap.add_argument("--no-comment", action="store_true", help="跳过 |官中解说= 更新")
    ap.add_argument("--no-rename", action="store_true", help="跳过改名与文件移动")
    ap.add_argument(
        "--no-event-skill", action="store_true", help="跳过活动技能/持有技能更新"
    )
    ap.add_argument("--no-illustrator", action="store_true", help="跳过画师名更新")
    ap.add_argument("--no-refs", action="store_true", help="跳过站内引用/重定向更新")
    ap.add_argument("--no-data-pages", action="store_true", help="跳过数据汇总页更新")
    ap.add_argument(
        "--overwrite-cn-comment", action="store_true", help="覆盖已有非空 |官中解说="
    )
    ap.add_argument("--show", action="store_true", help="终端打印全部改动 diff")
    ap.add_argument(
        "--apply", action="store_true", help="执行写入（未传此参数时只做预演）"
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="与 --apply 联用：空跑不落盘"
    )
    ap.add_argument(
        "--delay", type=float, default=None, help="覆盖配置里的 edit_delay（秒）"
    )
    ap.add_argument("--yes", action="store_true", help="跳过交互确认")
    ap.add_argument(
        "--force", action="store_true", help="忽略 state.json 中的已完成记录"
    )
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

    opts = CeCnOptions(
        ids=tuple(ns.ids),
        start_id=ns.start,
        end_id=ns.end,
        include_extra=not ns.no_extra,
        limit=ns.limit,
        do_comment=not ns.no_comment,
        do_rename=not ns.no_rename,
        do_event_skill=not ns.no_event_skill,
        do_illustrator=not ns.no_illustrator,
        overwrite_cn_comment=ns.overwrite_cn_comment,
        include_refs=not ns.no_refs,
        include_data_pages=not ns.no_data_pages,
    )

    write_mode = ns.apply and not ns.dry_run
    print(
        f"目标站点：{cfg.api_url}（模式：{'写入' if write_mode else '预演/dry-run'}）"
    )
    print(f"主数据目录：{game_dir}")

    async with Wiki(
        cfg.api_url, cfg.user_agent, cfg.client, dry_run=not write_mode
    ) as wiki:
        if write_mode:
            await wiki.login(*get_settings().require_credentials())
        bundle = await build_ce_cn_plan(wiki, cfg, game_dir, opts)
        md_path, diff_path = write_ce_cn_report(bundle, report_dir)

        changed_pages = [p for p in bundle.ce_plans if p.page_changed]
        renamed = [p for p in bundle.ce_plans if p.needs_rename]
        file_moves = [fm for p in bundle.ce_plans for fm in p.file_moves]
        changed_refs = [r for r in bundle.ref_edits if r.changed]
        changed_data = [d for d in bundle.data_edits if d.changed]

        print(
            f"预演汇总：检查 {len(bundle.ce_plans)} 张 | 改正文 {len(changed_pages)} | "
            f"改名 {len(renamed)} | 移图 {len(file_moves)} | "
            f"引用页 {len(changed_refs)} | 数据页 {len(changed_data)}"
        )
        print(f"报告：{md_path}")
        print(f"diff：{diff_path}")

        if ns.show:
            print(diff_path.read_text(encoding="utf-8"))

        if not ns.apply:
            print("\n未传入 --apply，以上仅作只读预演。")
            return

        if write_mode and not ns.yes:
            prompt = f"\n确认提交上述改动到 {cfg.api_url}？[y/N] "
            ans = (await asyncio.to_thread(input, prompt)).strip().lower()
            if ans not in {"y", "yes"}:
                print("已取消。")
                return

        state = MigrationState.load(state_path)
        result = await apply_ce_cn_plan(
            wiki, bundle, cfg, state, state_path, force=ns.force
        )
        print(
            f"\n执行结束：编辑礼装 {result.pages_edited}，"
            f"移动页面 {result.pages_moved}，"
            f"移动文件 {result.files_moved}，引用页 {result.refs_edited}，"
            f"数据页 {result.data_edited}，跳过 {result.skipped}，"
            f"失败 {result.failed}"
        )


if __name__ == "__main__":
    asyncio.run(main())
