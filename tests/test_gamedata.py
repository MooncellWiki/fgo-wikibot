"""FGO 主数据加载器测试（使用临时夹具目录，不依赖本地 1004/）。"""

import json
from pathlib import Path

from wikibot.gamedata import format_game_comment, load_craft_essences


def test_format_game_comment_converts_ruby_and_newlines() -> None:
    raw = "「[#神:我]原本就强到碾压」\r\n[#公司:迦勒底]\r\n"
    assert (
        format_game_comment(raw)
        == "「{{Ruby|神|我}}原本就强到碾压」\n{{Ruby|公司|迦勒底}}"
    )


def test_load_craft_essences_filters_and_picks_unlocked_comment(
    tmp_path: Path,
) -> None:
    (tmp_path / "mstSvt.json").write_text(
        json.dumps(
            [
                # 普通从者（type=1），应忽略
                {"id": 100100, "type": 1, "collectionNo": 1, "name": "阿尔托莉雅"},
                # 无图鉴编号的礼装，应忽略
                {"id": 9999999, "type": 6, "collectionNo": 0, "name": "测试"},
                # 正式礼装
                {
                    "id": 9309030,
                    "type": 6,
                    "collectionNo": 2227,
                    "name": "侍神者",
                    "illustratorId": 192,
                },
                {
                    "id": 9408550,
                    "type": 6,
                    "collectionNo": 2234,
                    "name": "心愿之味",
                    "illustratorId": 515,
                },
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "mstIllustrator.json").write_text(
        json.dumps(
            [
                {"id": 192, "name": "SAKUMA MITSURO"},
                {"id": 515, "name": "SAIPACo."},
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "mstSvtComment.json").write_text(
        json.dumps(
            [
                {
                    "svtId": 9309030,
                    "id": 1,
                    "comment": "[FFff20]奏章Ⅳ通关后开放[-]",
                },
                {
                    "svtId": 9309030,
                    "id": 1,
                    "priority": 1,
                    "comment": "我乃侍神者，梅塔特隆。",
                },
                {
                    "svtId": 9408550,
                    "id": 1,
                    "comment": "吹拂过露台的风令人心旷神怡。",
                },
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "mstSvtSkill.json").write_text(
        json.dumps(
            [
                {"svtId": 9408550, "num": 1, "priority": 1, "skillId": 10},
                {"svtId": 9408550, "num": 2, "priority": 2, "skillId": 21},
                {"svtId": 9408550, "num": 2, "priority": 1, "skillId": 20},
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "mstSkillDetail.json").write_text(
        json.dumps(
            [
                {"id": 10, "detail": "常规技能"},
                {
                    "id": 20,
                    "detail": "电池单元的掉落获得数增加1个【『落泪之翼』活动限定】",
                },
                {
                    "id": 21,
                    "detail": (
                        "电池单元的掉落获得数增加2个[最大解放]【『落泪之翼』活动限定】"
                    ),
                },
            ]
        ),
        encoding="utf-8",
    )

    ces = load_craft_essences(tmp_path)
    assert sorted(ces) == [2227, 2234]
    assert ces[2227].comment == "我乃侍神者，梅塔特隆。"
    assert ces[2227].illustrator == "SAKUMA MITSURO"
    assert ces[2234].normal_skills == ["常规技能"]
    assert ces[2234].event_skills == [
        "电池单元的掉落获得数增加1个【『落泪之翼』活动限定】",
        "电池单元的掉落获得数增加2个[最大解放]【『落泪之翼』活动限定】",
    ]
