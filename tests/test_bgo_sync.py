"""BGO 国服全站翻译同步引擎的离线单测。"""

from wikibot.bgo_sync import (
    CatalogUpdate,
    EventMissionCondData,
    EventMissionData,
    align_event_skill_year,
    build_cc_catalog_updates,
    build_ce_catalog_updates,
    extract_cc_des,
    extract_ce_des_pair,
    parse_data_list_blocks,
    replace_terms_safely,
    rewrite_cc_page,
    sync_activity_items_page,
    sync_data_list_blocks,
    sync_event_missions_page,
    sync_widget_csv,
    wikitext_skill_to_plain,
)


def test_wikitext_skill_to_plain_templates_and_refs() -> None:
    assert (
        wikitext_skill_to_plain(
            "付与自身对{{特攻|灼伤|礼装=1|link=状态一览#灼伤}}20%的特攻状态"
        )
        == "付与自身对〔灼伤〕20%的特攻状态"
    )
    assert (
        wikitext_skill_to_plain(
            "对{{特攻|人|〔拥有人之力的敌人〕|前缀=副属性|礼装=1}}15%的特攻"
        )
        == "对〔拥有人之力的敌人〕15%的特攻"
    )
    assert (
        wikitext_skill_to_plain(
            "全体{{特攻|动物|类型=强化}}<{{特攻|猛兽|猛兽|类型=强化|礼装=1|分类=0}}"
            "·{{特攻|兽科从者|兽科从者|类型=强化|礼装=1|分类=0}}>"
        )
        == "全体〔动物〕<猛兽·兽科从者>"
    )
    assert (
        wikitext_skill_to_plain(
            "付与25%{{特攻|无法行动|link=状态一览}}"
            '<ref group="注">包括：{{特性|魅惑}}</ref>特攻<!--注释-->'
        )
        == "付与25%〔无法行动〕特攻"
    )
    assert (
        wikitext_skill_to_plain("{{Ruby|魔术|Magic}}与{{修正|阿一|原文=小一|原因=3}}")
        == "魔术与阿一"
    )


def test_extract_ce_and_cc_des() -> None:
    des, des_max = extract_ce_des_pair(
        "自身的Quick指令卡性能提升8%\n自身的Quick指令卡性能提升10%[最大解放]"
    )
    assert des == "自身的Quick指令卡性能提升8%"
    assert des_max == "自身的Quick指令卡性能提升10%[最大解放]"

    des1, des1_max = extract_ce_des_pair("无效果<!--効果なし-->")
    assert des1 == "无效果"
    assert des1_max == ""

    assert (
        extract_cc_des("付与被刻印的指令卡15%{{特攻|魔性}}特攻效果")
        == "付与被刻印的指令卡15%〔魔性〕特攻效果"
    )


def test_build_and_sync_ce_catalog() -> None:
    data_txt = """id=2463
name=概念礼装EXP卡：大口吃饭的彦斋
name_link=概念礼装EXP卡：大口吃饭的彦斋
name_other=
des=効果なし
des_max=
tag=
type=EXP卡
event=0

id=2462
name=デュアル・バーニング
name_link=デュアル・バーニング
name_other=
des=自身に〔やけど〕特攻状態を20%付与
des_max=自身に〔やけど〕特攻状態を25%付与[最大解放]
tag=
type=活动奖励
event=1

id=2637
name=英霊学装：巌窟王\u3000モンテ・クリスト
name_link=英霊学装：巌窟王\u3000モンテ・クリスト
name_other=
des=サポートで得られるフレンドポイントが＋10される(重複可能)
des_max=
tag=
type=纪念
event=0
"""
    entries = parse_data_list_blocks(data_txt)
    ce_pages = {
        2463: (
            "概念礼装EXP卡：大口吃饭的彦斋",
            "概念礼装EXP卡：大口吃饭的彦斋",
            "无效果",
        ),
        2462: (
            "双重燃烧",
            "双重燃烧",
            "付与自身对{{特攻|灼伤|礼装=1}}20%的特攻状态\n"
            "付与自身对{{特攻|灼伤|礼装=1}}25%的特攻状态[最大解放]",
        ),
        2637: (
            "英霊学装：巌窟王 モンテ・クリスト",
            "英灵学装：岩窟王\u3000基督山",
            "助战中获得的友情点＋10(可以重复)",
        ),
    }
    updates = build_ce_catalog_updates(entries, ce_pages)
    assert set(updates) == {2463, 2462, 2637}
    assert updates[2463].des == "无效果"
    assert updates[2463].name is None
    assert updates[2462].name == "双重燃烧"
    assert updates[2462].name_link == "双重燃烧"
    assert updates[2462].des == "付与自身对〔灼伤〕20%的特攻状态"
    assert updates[2462].des_max == "付与自身对〔灼伤〕25%的特攻状态[最大解放]"
    assert updates[2637].name == "英灵学装：岩窟王 基督山"
    assert updates[2637].name_link is None  # 与全角空格规整后一致，保留页面原链接

    synced_data, n = sync_data_list_blocks(data_txt, updates)
    assert n == 3
    assert "name=双重燃烧\nname_link=双重燃烧" in synced_data
    assert "des=无效果\ndes_max=" in synced_data
    assert "name=英灵学装：岩窟王 基督山\n" in synced_data

    csv_txt = (
        "id,star,star_str,name,name_link,name_other,cost,hp1,hpmax,atk1,atkmax,des,des_max\n"
        "2462,5,★★★★★,デュアル・バーニング,デュアル・バーニング,,12,0,0,500,2000,自身に〔やけど〕特攻状態を20%付与,自身に〔やけど〕特攻状態を25%付与[最大解放]\n"
        "2463,4,★★★★,概念礼装EXP卡：大口吃饭的彦斋,概念礼装EXP卡：大口吃饭的彦斋,,9,0,0,0,0,効果なし,\n"
    )
    synced_csv, cn = sync_widget_csv(csv_txt, updates)
    assert cn == 2
    expected_row = (
        "2462,5,★★★★★,双重燃烧,双重燃烧,,12,0,0,500,2000,"
        "付与自身对〔灼伤〕20%的特攻状态,付与自身对〔灼伤〕25%的特攻状态[最大解放]"
    )
    assert expected_row in synced_csv
    assert ",无效果," in synced_csv


def test_build_cc_catalog_and_rewrite_cc_page() -> None:
    cc_data = """id=209
name=万圣节帽子
name_link=万圣节帽子
name_other=
des=当使用被刻印的指令卡进行攻击时，付与敌方单体灼伤状态
tag=
type=活动奖励
"""
    entries = parse_data_list_blocks(cc_data)
    updates = build_cc_catalog_updates(
        entries,
        {
            209: (
                "万圣节帽",
                "万圣节帽",
                "当使用被刻印的指令卡进行攻击时，付与敌方单体灼伤状态",
            )
        },
    )
    assert updates[209] == CatalogUpdate(
        item_id=209, name="万圣节帽", name_link="万圣节帽"
    )

    cc_page = (
        "{{指令纹章\n"
        "|名称=万圣节帽子\n"
        "|链接名=万圣节帽子\n"
        "|图片名=万圣节帽子\n"
        "|日文名称=ハロウィンハット\n"
        "|画师=石倉麻衣(LASENGLE)\n"
        "}}"
    )
    after = rewrite_cc_page(
        cc_page,
        new_name="万圣节帽",
        new_link="万圣节帽",
        new_pic="万圣节帽",
        cn_illustrator="石仓麻衣(LASENGLE)",
    )
    assert "|名称=万圣节帽\n" in after
    assert "|链接名=万圣节帽\n" in after
    assert "|图片名=万圣节帽\n" in after
    assert "|画师=石仓麻衣(LASENGLE)\n" in after
    assert "|日文名称=ハロウィンハット\n" in after


def test_replace_terms_safely() -> None:
    src = (
        "{{持有技能|充能|森之贤者 D|森の賢者 D|8}}\n"
        "|原文=森之贤者\n"
        "<!-- 森之贤者 注释 -->\n"
        "|「森之贤者」\n"
    )
    out, n = replace_terms_safely(src, [("森之贤者", "森林贤者")])
    assert n == 2
    assert "{{持有技能|充能|森林贤者 D|森の賢者 D|8}}" in out
    assert "|原文=森之贤者" in out
    assert "<!-- 森之贤者 注释 -->" in out
    assert "|「森林贤者」" in out


def test_sync_event_missions_page() -> None:
    src = """{{活动任务/信息
|类型=特性
|id=10007
|名称=甲冑をまとう
}}{{活动任务/信息
|类型=道具
|id=94149301
|名称=なまなま八ツ橋
|链接=道具一览/活动道具/11#{{BASEPAGENAME}}
|图标=なまなま八ツ橋.png
}}{{活动任务/信息
|类型=关卡
|id=94149301
|名称=第一話「彼女はヒトキリ」
|链接={{BASEPAGENAME}}/关卡配置#第一話「彼女はヒトキリ」
}}{{活动任务
|id=80576001
|dispNo=1
|name=『メインクエスト 第一話』をクリアせよ
|nameCN=
|detail=『メインクエスト 第一話』をクリアせよ
|detailCN=
|startedAt=1758711600
|startedAtCN=
|endedAt=1760500799
|endedAtCN=
|closedAt=1761105599
|closedAtCN=
|giftId=12000
}}{{活动任务/Condition
|missionId=80576001
|missionProgressType=4
|id=80576001
|condType=1
|targetIds=94149301
|targetNum=1
|conditionMessage=『メインクエスト 第一話』をクリアせよ
|conditionMessageCN=
|closedMessage=
|closedMessageCN=
}}"""
    missions = {
        80576001: EventMissionData(
            mission_id=80576001,
            name="通关『主线关卡 第一话』",
            detail="通关『主线关卡 第一话』",
            started_at=1790229600,
            ended_at=1792043999,
            closed_at=1792648799,
        )
    }
    conds = {
        (80576001, 4, 80576001): EventMissionCondData(
            mission_id=80576001,
            progress_type=4,
            cond_id=80576001,
            condition_message="通关『主线关卡\n第一话』",
        )
    }
    items = {94149301: {"name": "软嫩嫩生八桥"}}
    quests = {94149301: "第一话「她是人斩」"}
    out, n = sync_event_missions_page(
        src,
        missions,
        conds,
        items,
        quests,
        quest_anchors={"第一话「她是人斩」"},
        trait_names={10007: "身披甲胄"},
    )
    assert n == 5
    assert "|名称=身披甲胄\n" in out
    assert "|名称=软嫩嫩生八桥\n" in out
    assert "|图标=なまなま八ツ橋.png\n" in out
    assert "|名称=第一话「她是人斩」\n" in out
    assert "|链接={{BASEPAGENAME}}/关卡配置#第一话「她是人斩」\n" in out
    assert "|nameCN=通关『主线关卡 第一话』\n" in out
    assert "|startedAtCN=1790229600\n" in out
    assert "|conditionMessageCN=通关『主线关卡<br>第一话』\n" in out


def test_sync_activity_items_page() -> None:
    src = """==冠位戴冠战：Caster==
{{活动道具表格/head
|活动=冠位戴冠战：Caster
|日文名称优先=1
|日文信息优先=1
}}
{{活动道具表格
|道具内部ID=94151101
|稀有度=3
|图标=
|中文名称=
|日文名称=魔芒石
|中文信息=
|日文信息=日文说明
}}
==迦勒底·花神节 你的鲜花盛放之时==
{{活动道具表格/head
|活动=迦勒底·花神节 你的鲜花盛放之时
|日文名称优先=1
|日文信息优先=1
}}
{{活动道具表格
|道具内部ID=94152801
|中文名称=
|日文名称=すくすく肥料
|中文信息=
|日文信息=日文
}}"""
    items = {
        94151101: {"name": "魔芒石", "detail": "【活动兑换道具】\n说明文本"},
        94152801: {"name": "すくすく肥料", "detail": "日文"},
    }
    out, n = sync_activity_items_page(src, items, {"冠位戴冠战：Caster"})
    assert n == 1
    assert "|活动=冠位戴冠战：Caster\n|日文名称优先=\n|日文信息优先=\n" in out
    assert "|中文名称=魔芒石\n" in out
    assert "|中文信息=【活动兑换道具】<br>说明文本\n" in out
    # 未实装章节不受影响
    assert "|活动=迦勒底·花神节 你的鲜花盛放之时\n|日文名称优先=1\n" in out


def test_catalog_skips_censored_and_template_names() -> None:
    entries = {
        807: {
            "name": "概念礼装EXP卡：唠唠叨叨魔神(人)小姐",
            "name_link": "概念礼装EXP卡：唠唠叨叨魔神(人)小姐",
            "des": "无效果",
            "des_max": "",
        },
        836: {
            "name": "英灵旅装：玄奘三藏",
            "name_link": "英灵旅装：玄奘三藏",
            "des": "无效果",
            "des_max": "",
        },
    }
    ce_pages = {
        807: (
            "概念礼装EXP卡：唠唠叨叨魔神(人)小姐",
            "概念礼装EXP卡：唠唠叨叨魔{{jin}}小姐",
            "无效果",
        ),
        836: ("英灵旅装：玄奘三藏", "英灵旅装：西行者", "无效果"),
    }
    assert build_ce_catalog_updates(entries, ce_pages) == {}


def test_align_event_skill_year() -> None:
    old = (
        "クラシックタオル的掉落获得数增加1个【『CBC2025 彼の名はダンテ』活动期间限定】"
    )
    cn = "经典毛巾的掉落获得数增加1个【『CBC2026 其名为但丁』活动期间限定】"
    assert (
        align_event_skill_year(old, cn)
        == "经典毛巾的掉落获得数增加1个【『CBC2025 其名为但丁』活动期间限定】"
    )
