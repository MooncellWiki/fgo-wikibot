"""FGO 国服解包主数据（``1004/``）读取器。

从 ``mstSvt.json``、``mstSvtComment.json``、``mstIllustrator.json``、
``mstSvtSkill.json`` 与 ``mstSkillDetail.json`` 组装概念礼装（``type == 6``）数据。
"""

import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# 游戏内注音标记：[#正文:注音] -> {{Ruby|正文|注音}}
_GAME_RUBY_RE = re.compile(r"\[#([^:\]]+):([^\]]+)\]")
# 剧情未通关前的锁定提示，例如：[FFff20]奏章Ⅳ通关后开放[-]
_LOCK_PLACEHOLDER_RE = re.compile(r"^\[[0-9A-Fa-f]{6}\].*\[-\]$", re.DOTALL)


class CraftEssenceData(BaseModel):
    """单张概念礼装的国服主数据摘要。"""

    model_config = ConfigDict(frozen=True)

    collection_no: int
    """礼装图鉴编号（礼装id），例如 2229。"""
    svt_id: int
    """礼装内部 ID（mstSvt.id），例如 9309050。"""
    name: str
    """国服原始礼装名（可能含全角字符、全角空格、和谐名或经验卡前缀）。"""
    illustrator: str = ""
    """国服画师名（多位画师在主数据中以全角 ``＆`` 连接）。"""
    comment: str = ""
    """国服原始礼装解说（已挑选最高 priority 的解锁后正文，未转 wikitext）。"""
    normal_skills: list[str] = Field(default_factory=list)
    """常规持有技能说明（``num == 1``，按 priority 排序）。"""
    event_skills: list[str] = Field(default_factory=list)
    """活动限定技能说明（``num >= 2``，按 (num, priority) 排序）。"""

    def formatted_comment(self) -> str:
        """转换为适用于 Mooncell 页面的解说文本。"""
        return format_game_comment(self.comment)


def format_game_comment(text: str) -> str:
    """将游戏内解说文本整理为 Mooncell wikitext。

    * 统一换行符为 ``\\n``，去掉首尾多余空行；
    * 将 ``[#正文:注音]`` 转换为 ``{{Ruby|正文|注音}}``。
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return _GAME_RUBY_RE.sub(r"{{Ruby|\1|\2}}", normalized)


def _load_json(path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"找不到 FGO 主数据文件：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _pick_comment(entries: list[dict[str, Any]]) -> str:
    """从同一礼装的多条 ``mstSvtComment`` 记录中挑选正式解说。"""
    if not entries:
        return ""
    unlocked = [
        item
        for item in entries
        if not _LOCK_PLACEHOLDER_RE.match(str(item.get("comment", "")).strip())
    ]
    pool = unlocked or entries
    chosen = max(
        pool,
        key=lambda item: (
            int(item.get("priority") or 0),
            len(str(item.get("comment", ""))),
        ),
    )
    return str(chosen.get("comment", "")).replace("\r\n", "\n").strip()


def load_craft_essences(data_dir: Path) -> dict[int, CraftEssenceData]:
    """加载 ``data_dir``（如 ``1004/``）的概念礼装主数据，按 ``collection_no`` 索引。"""
    svt_rows: list[dict[str, Any]] = _load_json(data_dir / "mstSvt.json")
    ce_rows = [
        row
        for row in svt_rows
        if row.get("type") == 6 and int(row.get("collectionNo") or 0) > 0
    ]
    ce_svt_ids = {int(row["id"]) for row in ce_rows}

    illustrators: dict[int, str] = {
        int(row["id"]): str(row.get("name", ""))
        for row in _load_json(data_dir / "mstIllustrator.json")
    }

    comments_by_svt: dict[int, list[dict[str, Any]]] = {}
    for row in _load_json(data_dir / "mstSvtComment.json"):
        svt_id = int(row["svtId"])
        if svt_id in ce_svt_ids:
            comments_by_svt.setdefault(svt_id, []).append(row)

    skills_by_svt: dict[int, list[dict[str, Any]]] = {}
    for row in _load_json(data_dir / "mstSvtSkill.json"):
        svt_id = int(row["svtId"])
        if svt_id in ce_svt_ids:
            skills_by_svt.setdefault(svt_id, []).append(row)

    needed_skill_ids = {
        int(row["skillId"])
        for rows in skills_by_svt.values()
        for row in rows
        if "skillId" in row
    }
    skill_details: dict[int, str] = {
        int(row["id"]): str(row.get("detail", ""))
        for row in _load_json(data_dir / "mstSkillDetail.json")
        if int(row["id"]) in needed_skill_ids
    }

    result: dict[int, CraftEssenceData] = {}
    for row in ce_rows:
        collection_no = int(row["collectionNo"])
        svt_id = int(row["id"])
        raw_skills = sorted(
            skills_by_svt.get(svt_id, []),
            key=lambda item: (
                int(item.get("num") or 0),
                int(item.get("priority") or 0),
            ),
        )
        normal_skills = [
            skill_details[int(item["skillId"])]
            for item in raw_skills
            if int(item.get("num") or 0) == 1 and int(item["skillId"]) in skill_details
        ]
        event_skills = [
            skill_details[int(item["skillId"])]
            for item in raw_skills
            if int(item.get("num") or 0) >= 2 and int(item["skillId"]) in skill_details
        ]
        result[collection_no] = CraftEssenceData(
            collection_no=collection_no,
            svt_id=svt_id,
            name=str(row.get("name", "")),
            illustrator=illustrators.get(int(row.get("illustratorId") or 0), ""),
            comment=_pick_comment(comments_by_svt.get(svt_id, [])),
            normal_skills=normal_skills,
            event_skills=event_skills,
        )
    return result
