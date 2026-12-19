"""概念礼装国服翻译同步引擎单测（纯函数 + 端到端 MockTransport 编排）。"""

import json
from pathlib import Path

import httpx

from wikibot.ce_cn import (
    format_cn_event_skill,
    format_cn_illustrator,
    normalize_ce_display_name,
    normalize_ce_title,
    plan_ce_page,
    rewrite_backlink_page,
    rewrite_backlink_page_multi,
    rewrite_crafts_csv_page,
    rewrite_data_list_page,
    rewrite_redirect_page,
)
from wikibot.ce_cn_runner import CeCnOptions, apply_ce_cn_plan, build_ce_cn_plan
from wikibot.config import CeCnConfig, ClientConfig, Config
from wikibot.gamedata import CraftEssenceData
from wikibot.models import Page
from wikibot.state import MigrationState
from wikibot.wiki import Wiki

SAMPLE_CE_PAGE = """{{pathnav2|礼装图鉴}}
<onlyinclude>{{概念礼装
|稀有度=5
|礼装id=2235
|礼装内部id=9408560
|名称=龙的山地徒步
|链接名=龙的登山远足
|图片名=龙的登山远足
|日文名称=ドラゴン・トレッキング
|画师=椎花びび
|画师日服名=椎花びび
|cost=12
|HP=0
|ATK=500/2000
|图标=特攻
|持有技能=
自身的Quick指令卡性能提升3%
自身のQuick指令卡性能提升5%[最大解放]
|活动图标=宝箱
|活动技能=
ウルトラ浮き輪的掉落获得数增加1个【『カルデア・Ｕ－サマーアイランド』活动期间限定】
ウルトラ浮き輪的掉落获得数增加2个[最大解放]【『カルデア・Ｕ－サマーアイランド』活动期间限定】
|解说=
本站原有翻译。

|日文解说=
日文原文。
<noinclude>|礼装分类=普通概念礼装
|出场角色=</noinclude>}}</onlyinclude>"""


def test_title_and_display_name_normalization() -> None:
    assert normalize_ce_title("英灵星行：ＵＤＫ－巴格斯特") == "英灵星行：UDK－巴格斯特"
    assert normalize_ce_title("咦？\u3000难道说") == "咦？ 难道说"
    assert normalize_ce_display_name("咦？\u3000难道说") == "咦？\u3000难道说"
    assert (
        normalize_ce_title("概念礼装经验卡：大口吃饭的彦斋")
        == "概念礼装EXP卡：大口吃饭的彦斋"
    )
    assert (
        normalize_ce_title("概念礼装经验卡：大口吃饭的彦斋", keep_exp_prefix=False)
        == "概念礼装经验卡：大口吃饭的彦斋"
    )


def test_format_illustrator_and_event_skill() -> None:
    assert format_cn_illustrator("曾我诚＆米山舞") == "曾我诚;;米山舞"
    assert format_cn_illustrator("铃平裕") == "铃平裕"
    assert format_cn_event_skill(
        "在『迦勒底·Ｕ－夏日岛』中,自身的攻击威力提升100%【『迦勒底·Ｕ－夏日岛』活动限定】"
    ) == (
        "在『迦勒底·U－夏日岛』中，自身的攻击威力提升100%"
        "【『迦勒底·U－夏日岛』活动期间限定】"
    )
    assert (
        format_cn_event_skill("攻击提升80%＋牵绊点数增加30%【『测试』活动限定】")
        == "攻击提升80% ＋ 牵绊值增加30%【『测试』活动期间限定】"
    )


def test_plan_ce_page_full_update_and_idempotency() -> None:
    cfg = CeCnConfig()
    page = Page(title="龙的登山远足", revid=100, content=SAMPLE_CE_PAGE)
    ce = CraftEssenceData(
        collection_no=2235,
        svt_id=9408560,
        name="龙之山地徒步",
        illustrator="椎花Vivi",
        comment="离开[#公司:迦勒底]去远足。",
        event_skills=[
            "终极游泳圈的掉落获得数增加1个【『迦勒底·Ｕ－夏日岛』活动限定】",
            "终极游泳圈的掉落获得数增加2个[最大解放]【『迦勒底·Ｕ－夏日岛』活动限定】",
        ],
    )

    plan = plan_ce_page(page, ce, cfg)
    assert plan.needs_rename
    assert plan.new_title == "龙之山地徒步"
    assert set(plan.actions) == {
        "rename",
        "illustrator",
        "skill_typo",
        "event_skill",
        "cn_comment",
    }
    assert "|名称=龙之山地徒步\n" in plan.after
    assert "|链接名=龙之山地徒步\n" in plan.after
    assert "|图片名=龙之山地徒步\n" in plan.after
    assert "|画师=椎花Vivi\n" in plan.after
    assert "自身の" not in plan.after
    assert (
        "终极游泳圈的掉落获得数增加1个【『迦勒底·U－夏日岛』活动期间限定】"
        in plan.after
    )
    assert "|官中解说=\n离开{{Ruby|公司|迦勒底}}去远足。\n<noinclude>" in plan.after
    assert len(plan.file_moves) == 1
    assert (plan.file_moves[0].from_file, plan.file_moves[0].to_file) == (
        "文件:龙的登山远足.png",
        "文件:龙之山地徒步.png",
    )

    # 幂等性校验：在改完并移动后的页面上再跑一次，不应再产生任何改动
    after_page = Page(title=plan.new_title, revid=101, content=plan.after)
    second = plan_ce_page(after_page, ce, cfg)
    assert not second.has_any_work
    assert second.actions == []


def test_plan_ce_page_fills_empty_comment_directly() -> None:
    """#2443 情形：|解说= 为空时直接填 |解说=，不插入 |官中解说=。"""
    content = """<onlyinclude>{{概念礼装
|礼装id=2443
|名称=英灵星行：芦屋道满
|链接名=英灵星行：芦屋道满
|图片名=英灵星行：芦屋道满
|画师=古海钟一
|解说=

|日文解说=
古きもの
<noinclude>|礼装分类=普通概念礼装</noinclude>}}</onlyinclude>"""
    page = Page(title="英灵星行：芦屋道满", revid=50, content=content)
    ce = CraftEssenceData(
        collection_no=2443,
        svt_id=9310980,
        name="英灵星行：芦屋道满",
        illustrator="古海钟一",
        comment="官中正式解说文本。",
    )
    plan = plan_ce_page(page, ce, CeCnConfig())
    assert plan.actions == ["fill_comment"]
    assert "|官中解说=" not in plan.after
    assert "|解说=\n官中正式解说文本。\n|日文解说=" in plan.after

    # 幂等性校验：已把官中解说填入 |解说= 后，重跑不应再重复插入 |官中解说=
    second = plan_ce_page(
        Page(title=page.title, revid=51, content=plan.after), ce, CeCnConfig()
    )
    assert not second.has_any_work
    assert second.actions == []


def test_plan_ce_page_skips_censored_rename_but_adds_comment() -> None:
    content = """<onlyinclude>{{概念礼装
|礼装id=2337
|名称=英灵祝装：始皇帝
|链接名=英灵祝装：始皇帝
|图片名=英灵祝装：始皇帝
|画师=黑星红白
|解说=
本站翻译。
|日文解说=
日文。
<noinclude>|礼装分类=纪念概念礼装</noinclude>}}</onlyinclude>"""
    cfg = CeCnConfig(no_rename_ids=[2337], censored_terms=["祖政"])
    page = Page(title="英灵祝装：始皇帝", revid=10, content=content)
    ce = CraftEssenceData(
        collection_no=2337,
        svt_id=9309900,
        name="英灵祝装：祖政",
        illustrator="黑星红白",
        comment="官方中文解说。",
    )
    plan = plan_ce_page(page, ce, cfg)
    assert not plan.needs_rename
    assert plan.skip_rename_reason is not None
    assert plan.actions == ["cn_comment"]
    assert "|名称=英灵祝装：始皇帝" in plan.after
    assert "|官中解说=\n官方中文解说。" in plan.after


def test_plan_ce_page_multi_images_and_ideographic_space() -> None:
    content = """<onlyinclude>{{概念礼装
|礼装id=2416
|名称=哎呀？\u3000难道说
|链接名=哎呀？\u3000难道说
|图片名=哎呀？\u3000难道说
|图片名2=哎呀？\u3000难道说 男性御主
|画师=aoki
|解说=
旧翻译
|日文解说=
日文
<noinclude>|礼装分类=牵绊概念礼装</noinclude>}}</onlyinclude>"""
    page = Page(title="哎呀？ 难道说", revid=12, content=content)
    ce = CraftEssenceData(
        collection_no=2416,
        svt_id=9310480,
        name="咦？\u3000难道说",
        illustrator="aoki",
        comment="新官中解说",
    )
    plan = plan_ce_page(page, ce, CeCnConfig())
    assert plan.new_title == "咦？ 难道说"
    assert "|名称=咦？\u3000难道说\n" in plan.after
    assert "|链接名=咦？ 难道说\n" in plan.after
    assert "|图片名=咦？ 难道说\n" in plan.after
    assert "|图片名2=咦？ 难道说 男性御主\n" in plan.after
    assert [(f.from_file, f.to_file) for f in plan.file_moves] == [
        ("文件:哎呀？ 难道说.png", "文件:咦？ 难道说.png"),
        ("文件:哎呀？ 难道说 男性御主.png", "文件:咦？ 难道说 男性御主.png"),
    ]


def test_rewrite_redirect_data_and_csv() -> None:
    assert (
        rewrite_redirect_page(
            "#redirect [[高贵无双的十字之峰]]",
            "高贵无双的十字之峰",
            "获赠的尊贵十字之盾面",
        )
        == "#redirect [[获赠的尊贵十字之盾面]]"
    )

    data_txt = (
        "id=2229\nname=高贵无双的十字之峰\nname_link=高贵无双的十字之峰\n\n"
        "id=2230\nname=死、死、死\nname_link=死、死、死\n"
    )
    new_data, n = rewrite_data_list_page(
        data_txt, {2229: ("高贵无双的十字之峰", "获赠的尊贵十字之盾面")}
    )
    assert n == 1
    assert "name=获赠的尊贵十字之盾面\nname_link=获赠的尊贵十字之盾面" in new_data
    assert "name=死、死、死" in new_data

    csv_txt = (
        "id,star,name,name_link,des\n"
        "2229,4,高贵无双的十字之峰,高贵无双的十字之峰,效果A\n"
        "2230,4,死、死、死,死、死、死,效果B\n"
    )
    new_csv, rows = rewrite_crafts_csv_page(
        csv_txt, {2229: ("高贵无双的十字之峰", "获赠的尊贵十字之盾面")}
    )
    assert rows == 1
    assert "2229,4,获赠的尊贵十字之盾面,获赠的尊贵十字之盾面,效果A\n" in new_csv
    assert "2230,4,死、死、死,死、死、死,效果B\n" in new_csv


def test_rewrite_backlink_page_safe_context_and_no_prose_corruption() -> None:
    text = """{{:如父}}
[[如父]] [[如父|如父]] [[如父|自定义显示]]
[[文件:如父.png|60px]]
[[文件:礼装 2408.png|50px|link=如父]]
|推荐召唤礼装=风暴之夜,如父,女帝的探索
|日文名称=如父
<!-- [[如父]] -->
<nowiki>[[如父]]</nowiki>
他待人如父如母，深受爱戴。
"""
    after, count, residual = rewrite_backlink_page(
        text, "如父", "犹如爸爸", [("如父", "犹如爸爸")]
    )
    assert count == 7
    assert "{{:犹如爸爸}}" in after
    assert "[[犹如爸爸]] [[犹如爸爸|犹如爸爸]] [[犹如爸爸|自定义显示]]" in after
    assert "[[文件:犹如爸爸.png|60px]]" in after
    assert "[[文件:礼装 2408.png|50px|link=犹如爸爸]]" in after
    assert "|推荐召唤礼装=风暴之夜,犹如爸爸,女帝的探索" in after
    # 绝不破坏日文名称、注释、nowiki 与普通正文
    assert "|日文名称=如父" in after
    assert "<!-- [[如父]] -->" in after
    assert "<nowiki>[[如父]]</nowiki>" in after
    assert "他待人如父如母，深受爱戴。" in after
    # 残留正文会被记录供人工复核
    assert any("如父如母" in line for line in residual)


def test_rewrite_backlink_page_multi() -> None:
    text = "|礼装=心意的滋味;;龙的登山远足\n{{:心意的滋味}}\n{{:龙的登山远足}}\n"
    after, total, residual = rewrite_backlink_page_multi(
        text,
        [
            ("心意的滋味", "心愿之味", [("心意的滋味", "心愿之味")]),
            ("龙的登山远足", "龙之山地徒步", [("龙的登山远足", "龙之山地徒步")]),
        ],
    )
    assert total == 4
    assert residual == []
    assert after == "|礼装=心愿之味;;龙之山地徒步\n{{:心愿之味}}\n{{:龙之山地徒步}}\n"


async def test_build_and_apply_ce_cn_plan_end_to_end(tmp_path: Path) -> None:
    """用 MockTransport 跑通 plan -> apply（编辑、移页、移图、引用、数据页、续跑）。"""
    data_dir = tmp_path / "1004"
    data_dir.mkdir()
    (data_dir / "mstSvt.json").write_text(
        json.dumps(
            [
                {
                    "id": 9309050,
                    "type": 6,
                    "collectionNo": 2229,
                    "name": "获赠的尊贵十字之盾面",
                    "illustratorId": 81,
                }
            ]
        ),
        encoding="utf-8",
    )
    (data_dir / "mstIllustrator.json").write_text(
        json.dumps([{"id": 81, "name": "秋田犬"}]), encoding="utf-8"
    )
    (data_dir / "mstSvtComment.json").write_text(
        json.dumps([{"svtId": 9309050, "id": 1, "comment": "官中解说内容。"}]),
        encoding="utf-8",
    )
    (data_dir / "mstSvtSkill.json").write_text("[]", encoding="utf-8")
    (data_dir / "mstSkillDetail.json").write_text("[]", encoding="utf-8")

    pages_store = {
        "高贵无双的十字之峰": {
            "pageid": 10,
            "ns": 0,
            "revid": 500,
            "content": (
                "<onlyinclude>{{概念礼装\n|礼装id=2229\n|名称=高贵无双的十字之峰\n"
                "|链接名=高贵无双的十字之峰\n|图片名=高贵无双的十字之峰\n|画师=秋田犬\n"
                "|解说=\n旧译\n|日文解说=\n日文\n"
                "<noinclude>|礼装分类=牵绊概念礼装</noinclude>}}</onlyinclude>"
            ),
        },
        "礼装2229": {
            "pageid": 11,
            "ns": 0,
            "revid": 501,
            "content": "#redirect [[高贵无双的十字之峰]]",
        },
        "玛修·基列莱特": {
            "pageid": 12,
            "ns": 0,
            "revid": 502,
            "content": "{{:高贵无双的十字之峰}}\n|牵绊礼装=高贵无双的十字之峰",
        },
        "礼装图鉴/数据": {
            "pageid": 13,
            "ns": 0,
            "revid": 503,
            "content": (
                "id=2229\nname=高贵无双的十字之峰\nname_link=高贵无双的十字之峰\n"
            ),
        },
        "微件:CraftsList/data": {
            "pageid": 14,
            "ns": 274,
            "revid": 504,
            "content": (
                "id,name,name_link\n2229,高贵无双的十字之峰,高贵无双的十字之峰\n"
            ),
        },
    }
    existing_files = {"文件:高贵无双的十字之峰.png"}
    ops: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            params = dict(request.url.params)
        else:
            params = dict(httpx.QueryParams(request.content.decode()))

        if params.get("meta") == "tokens":
            return httpx.Response(200, json={"query": {"tokens": {"csrftoken": "TK"}}})
        if params.get("action") == "edit":
            ops.append(("edit", params["title"], params["summary"]))
            return httpx.Response(
                200, json={"edit": {"result": "Success", "newrevid": 999}}
            )
        if params.get("action") == "move":
            ops.append(("move", params["from"], params["to"]))
            return httpx.Response(
                200, json={"move": {"from": params["from"], "to": params["to"]}}
            )
        if params.get("list") == "backlinks":
            return httpx.Response(
                200,
                json={
                    "query": {
                        "backlinks": [
                            {"pageid": 11, "ns": 0, "title": "礼装2229"},
                            {"pageid": 12, "ns": 0, "title": "玛修·基列莱特"},
                        ]
                    }
                },
            )
        if params.get("list") in {"embeddedin", "imageusage"}:
            return httpx.Response(200, json={"query": {params["list"]: []}})
        if params.get("action") == "ask":
            return httpx.Response(200, json={"query": {"results": []}})
        if params.get("prop") == "info":
            titles = params["titles"].split("|")
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": [
                            (
                                {"title": t, "pageid": 1, "ns": 0}
                                if (t in pages_store or t in existing_files)
                                else {"title": t, "missing": True, "ns": 0}
                            )
                            for t in titles
                        ]
                    }
                },
            )
        if params.get("prop") == "revisions":
            titles = params["titles"].split("|")
            out_pages = []
            for t in titles:
                resolved = (
                    "高贵无双的十字之峰"
                    if t == "礼装2229" and params.get("redirects") == "1"
                    else t
                )
                if resolved in pages_store:
                    p = pages_store[resolved]
                    out_pages.append(
                        {
                            "pageid": p["pageid"],
                            "ns": p["ns"],
                            "title": resolved,
                            "revisions": [
                                {
                                    "revid": p["revid"],
                                    "slots": {"main": {"content": p["content"]}},
                                }
                            ],
                        }
                    )
                else:
                    out_pages.append({"title": resolved, "missing": True, "ns": 0})
            return httpx.Response(200, json={"query": {"pages": out_pages}})
        raise AssertionError(f"未处理的请求：{params}")

    cfg = Config.model_validate(
        {
            "api_url": "https://wiki.invalid/api.php",
            "user_agent": "test",
            "client": ClientConfig(edit_delay=0, maxlag=0).model_dump(),
            "targets": {"ce": {"namespaces": [0]}},
        }
    )
    state_path = tmp_path / "state.json"

    async with Wiki(
        cfg.api_url,
        cfg.user_agent,
        cfg.client,
        transport=httpx.MockTransport(handler),
    ) as wiki:
        bundle = await build_ce_cn_plan(
            wiki, cfg, data_dir, CeCnOptions(ids=(2229,), include_extra=False)
        )
        assert len(bundle.ce_plans) == 1
        assert bundle.ce_plans[0].needs_rename
        assert len(bundle.ref_edits) == 2
        assert len(bundle.data_edits) == 2

        state = MigrationState.load(state_path)
        res = await apply_ce_cn_plan(wiki, bundle, cfg, state, state_path)
        assert (
            res.pages_edited,
            res.pages_moved,
            res.files_moved,
            res.refs_edited,
            res.data_edited,
            res.failed,
        ) == (1, 1, 1, 2, 2, 0)

        # 再次执行（未传 force）应全部按 state.json 跳过
        res2 = await apply_ce_cn_plan(
            wiki, bundle, cfg, MigrationState.load(state_path), state_path
        )
        assert res2.skipped == 7
        assert res2.pages_edited == 0

    assert ops[:3] == [
        (
            "edit",
            "高贵无双的十字之峰",
            "机器人：同步礼装国服翻译（#2229 改名、官中解说）",
        ),
        ("move", "高贵无双的十字之峰", "获赠的尊贵十字之盾面"),
        ("move", "文件:高贵无双的十字之峰.png", "文件:获赠的尊贵十字之盾面.png"),
    ]
