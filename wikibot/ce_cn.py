"""概念礼装国服翻译同步核心逻辑（纯函数，无网络副作用，便于单测）。

覆盖四项改动：

1. ``|官中解说=``（当 ``|解说=`` 为空时直接填入 ``|解说=``，避免页面滞留未翻译分类）；
2. 礼装改名（自动跳过和谐名与全角差异、EXP 卡保留 ``概念礼装EXP卡：`` 前缀），
   同步更新 ``|名称=`` / ``|链接名=`` / ``|图片名=``（含多卡面 ``图片名2..9``）、
   产出页面移动、文件移动及聚合后的站内反向引用/数据页改写计划；
3. 更新仍残留日文假名或日文活动名的 ``|活动技能=``，修复 ``|持有技能=`` 中的日文残字；
4. 更新仍使用日文名/旧写法的 ``|画师=``。
"""

from __future__ import annotations

import csv
import difflib
import io
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from wikibot.config import CeCnConfig
    from wikibot.gamedata import CraftEssenceData
    from wikibot.models import Page

# 日文假名检测（平假名 + 片假名）
JP_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")
# 活动技能里即便没假名也明显未翻译的日文汉字活动名
JP_EVENT_MARKER_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]|落涙の翼")
# 模板单行参数尾部 HTML 注释
_LINE_COMMENT_RE = re.compile(r"(<!--.*?-->)\s*$")
# 保护区：注释 / nowiki / pre / syntaxhighlight
_PROTECTED_RE = re.compile(
    r"<!--.*?-->|<(nowiki|pre|syntaxhighlight|source)\b[^>]*>.*?</\1\s*>",
    re.DOTALL | re.IGNORECASE,
)
# 绝不可改写值的日文/原文标题参数名
_ORIGINAL_NAME_PARAM_RE = re.compile(
    r"(?:日文名称|原文名称|显示日文名称)[ \t]*=[ \t]*$"
)

# 跳过自动改写站内引用的名字空间（讨论页、用户页等）
SKIP_REF_NAMESPACES = frozenset({1, 2, 3, 5, 7, 9, 11, 13, 15, 2600})

EXP_CARD_CN_PREFIX = "概念礼装经验卡："
EXP_CARD_WIKI_PREFIX = "概念礼装EXP卡："


class FileMovePlan(BaseModel):
    """伴随礼装改名的单张卡面文件移动计划。"""

    param_name: str
    old_pic: str
    new_pic: str
    from_file: str
    to_file: str
    old_exists: bool | None = None
    target_exists: bool | None = None


class RefEditPlan(BaseModel):
    """改名引起的站内引用页、重定向页或数据汇总页改动计划（同一页面聚合为一次编辑）。"""

    title: str
    ns: int = 0
    revid: int = 0
    timestamp: datetime | None = None
    kind: str
    """``redirect`` / ``data_list`` / ``crafts_csv`` / ``backlink``。"""
    ce_ids: list[int] = Field(default_factory=list)
    """触发本次修改的礼装编号列表。"""
    before: str = ""
    after: str = ""
    replacements: int = 0
    residual_lines: list[str] = Field(default_factory=list)
    """未能安全替换、需人工复核的疑似纯文本提及。"""

    @property
    def changed(self) -> bool:
        return self.before != self.after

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


class CeUpdatePlan(BaseModel):
    """单张礼装的同步计划。"""

    collection_no: int
    svt_id: int
    old_title: str
    new_title: str
    raw_cn_name: str
    revid: int = 0
    timestamp: datetime | None = None
    before: str = ""
    after: str = ""
    actions: list[str] = Field(default_factory=list)
    """本页改动类别：rename / illustrator / skill_typo / event_skill / cn_comment。"""
    skip_rename_reason: str | None = None
    target_exists: bool = False
    file_moves: list[FileMovePlan] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @property
    def needs_rename(self) -> bool:
        return self.old_title != self.new_title

    @property
    def page_changed(self) -> bool:
        return self.before != self.after

    @property
    def has_any_work(self) -> bool:
        return self.page_changed or self.needs_rename or bool(self.file_moves)

    def diff(self, context: int = 3) -> str:
        return "".join(
            difflib.unified_diff(
                self.before.splitlines(keepends=True),
                self.after.splitlines(keepends=True),
                fromfile=f"a/{self.old_title}",
                tofile=f"b/{self.new_title}",
                n=context,
            )
        )


class CeCnPlanBundle(BaseModel):
    """一次礼装国服翻译同步任务的完整预演计划。"""

    ce_plans: list[CeUpdatePlan] = Field(default_factory=list)
    ref_edits: list[RefEditPlan] = Field(default_factory=list)
    data_edits: list[RefEditPlan] = Field(default_factory=list)
    skipped_refs: list[tuple[int, str, str]] = Field(default_factory=list)
    """跳过的非内容名字空间引用：``(collection_no, old_title, ref_title)``。"""
    missing_ids: list[int] = Field(default_factory=list)
    """未在主数据或 Wiki 上找到的礼装编号。"""


# ---------------------------------------------------------------------------
# 名称与文本规范化
# ---------------------------------------------------------------------------


def normalize_fullwidth_ascii(text: str) -> str:
    """将全角英文字母与数字（``Ａ-Ｚ`` / ``ａ-ｚ`` / ``０-９``）转为半角。"""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if (
            0xFF10 <= code <= 0xFF19
            or 0xFF21 <= code <= 0xFF3A
            or 0xFF41 <= code <= 0xFF5A
        ):
            out.append(chr(code - 0xFEE0))
        else:
            out.append(ch)
    return "".join(out)


def normalize_ce_title(cn_name: str, *, keep_exp_prefix: bool = True) -> str:
    """将国服原始礼装名规整为 Mooncell 页面标题。"""
    text = normalize_fullwidth_ascii(cn_name).replace("\u3000", " ").strip()
    if keep_exp_prefix and text.startswith(EXP_CARD_CN_PREFIX):
        text = EXP_CARD_WIKI_PREFIX + text[len(EXP_CARD_CN_PREFIX) :]
    return text


def normalize_ce_display_name(cn_name: str, *, keep_exp_prefix: bool = True) -> str:
    """将国服原始礼装名规整为模板 ``|名称=`` 显示值（保留全角空格 ``\\u3000``）。"""
    text = normalize_fullwidth_ascii(cn_name).strip()
    if keep_exp_prefix and text.startswith(EXP_CARD_CN_PREFIX):
        text = EXP_CARD_WIKI_PREFIX + text[len(EXP_CARD_CN_PREFIX) :]
    return text


def should_skip_rename(
    collection_no: int, current_title: str, cn_name: str, cfg: "CeCnConfig"
) -> str | None:
    """判断该礼装是否因国服和谐名等原因应跳过改名；跳过时返回原因。"""
    if collection_no in cfg.no_rename_ids:
        return "no_rename_ids（国服和谐名，保留站内非和谐标题）"
    for term in cfg.censored_terms:
        if term in cn_name and term not in current_title:
            return f"国服名含和谐词 {term!r}，保留站内标题"
    return None


def format_cn_illustrator(raw_illustrator: str) -> str:
    """将主数据画师名转换为 Mooncell 模板 ``|画师=`` 格式（多位画师用 ``;;`` 分隔）。"""
    parts = [part.strip() for part in raw_illustrator.split("＆") if part.strip()]
    return ";;".join(parts)


def format_cn_event_skill(detail: str) -> str:
    """将国服主数据里的活动技能说明规整为 Mooncell 风格。"""
    text = normalize_fullwidth_ascii(detail.strip())
    text = re.sub(r"(?<=[\u4e00-\u9fff）\)】>]),", "，", text)
    text = text.replace("活动限定】", "活动期间限定】")
    text = text.replace("牵绊点数", "牵绊值")
    text = re.sub(r"\s*＋\s*", " ＋ ", text)
    return text


# ---------------------------------------------------------------------------
# 模板字段读写辅助
# ---------------------------------------------------------------------------


def extract_ce_id(content: str) -> int | None:
    """从 ``{{概念礼装}}`` 正文中提取 ``|礼装id=``。"""
    match = re.search(r"^\|礼装id\s*=\s*(\d+)", content, re.M)
    return int(match.group(1)) if match else None


def get_single_line_param(content: str, key: str) -> str | None:
    """读取单行模板参数的值（剥离末尾 HTML 注释）。"""
    match = re.search(rf"^\|{re.escape(key)}=(.*)$", content, re.M)
    if not match:
        return None
    raw = _LINE_COMMENT_RE.sub("", match.group(1))
    return raw.strip()


def set_single_line_param(content: str, key: str, value: str) -> str:
    """替换单行模板参数的值，保留原有末尾 HTML 注释。"""
    pattern = re.compile(rf"^(\|{re.escape(key)}=)(.*)$", re.M)

    def repl(match: re.Match[str]) -> str:
        tail = ""
        if comment := _LINE_COMMENT_RE.search(match.group(2)):
            tail = comment.group(1)
        return f"{match.group(1)}{value}{tail}"

    new_content, count = pattern.subn(repl, content, count=1)
    if count == 0:
        raise ValueError(f"页面缺少参数 |{key}=")
    return new_content


def get_multiline_param(content: str, key: str) -> str | None:
    """读取多行模板参数的值（如 ``|解说=``、``|官中解说=``、``|活动技能=``）。"""
    span = _multiline_param_span(content, key)
    if span is None:
        return None
    return content[span[0] : span[1]].strip()


def _multiline_param_span(content: str, key: str) -> tuple[int, int] | None:
    """返回多行参数值部分（``|key=`` 之后到下一字段/结尾之前）的切片区间。"""
    header = re.search(rf"^\|{re.escape(key)}=[ \t]*", content, re.M)
    if not header:
        return None
    val_start = header.end()
    boundary = re.search(r"\n(?=\||<noinclude>|\}\})", content[val_start:])
    if boundary:
        return val_start, val_start + boundary.start()
    return val_start, len(content)


def set_multiline_param(content: str, key: str, value: str) -> str:
    """替换已有 ``|key=`` 多行参数的正文（规范为 ``|key=\\n{value}``）。"""
    span = _multiline_param_span(content, key)
    if span is None:
        raise ValueError(f"页面缺少参数 |{key}=")
    return f"{content[: span[0]]}\n{value}{content[span[1] :]}"


def insert_cn_comment(content: str, cn_comment: str) -> str:
    """在 ``<noinclude>|礼装分类=``（或模板结尾）前插入 ``|官中解说=``。"""
    block = f"\n|官中解说=\n{cn_comment}\n"
    anchor = re.search(r"\n*(?=<noinclude>\|礼装分类=)", content)
    if anchor:
        return f"{content[: anchor.start()]}\n{block}{content[anchor.end() :]}"
    fallback = re.search(r"\n*(?=\}\}</onlyinclude>|\}\}\s*$)", content)
    if fallback:
        return f"{content[: fallback.start()]}\n{block}{content[fallback.end() :]}"
    raise ValueError("无法定位插入 |官中解说= 的模板末尾位置")


def extract_image_params(content: str) -> list[tuple[str, str]]:
    """提取 ``|图片名=`` 及 ``|图片名2=``..``|图片名9=``。"""
    keys = ["图片名", *(f"图片名{i}" for i in range(2, 10))]
    out: list[tuple[str, str]] = []
    for key in keys:
        val = get_single_line_param(content, key)
        if val:
            out.append((key, val))
    return out


# ---------------------------------------------------------------------------
# 单页礼装改写计划
# ---------------------------------------------------------------------------


def _same_comment(a: str, b: str) -> bool:
    """比较两段官中解说是否一致（忽略 ``{{ruby|`` / ``{{Ruby|`` 大小写与尾随空格）。"""
    norm_a = re.sub(r"\{\{ruby\|", "{{Ruby|", a.strip(), flags=re.I)
    norm_b = re.sub(r"\{\{ruby\|", "{{Ruby|", b.strip(), flags=re.I)
    return norm_a == norm_b


def plan_ce_page(
    page: "Page",
    ce: "CraftEssenceData",
    cfg: "CeCnConfig",
    *,
    do_comment: bool = True,
    do_rename: bool = True,
    do_event_skill: bool = True,
    do_illustrator: bool = True,
    overwrite_cn_comment: bool = False,
) -> CeUpdatePlan:
    """为单张礼装页面生成文本改写与改名/移图计划（纯函数）。"""
    old_title = page.title
    normalized_title = normalize_ce_title(
        ce.name, keep_exp_prefix=cfg.keep_exp_card_prefix
    )
    display_name = normalize_ce_display_name(
        ce.name, keep_exp_prefix=cfg.keep_exp_card_prefix
    )

    skip_reason: str | None = None
    new_title = old_title
    if do_rename and normalized_title != old_title:
        skip_reason = should_skip_rename(ce.collection_no, old_title, ce.name, cfg)
        if skip_reason is None:
            new_title = normalized_title

    text = page.content
    actions: list[str] = []
    warnings: list[str] = []
    file_moves: list[FileMovePlan] = []

    # 1. 礼装改名及页内名称/链接名/图片名对齐
    if do_rename and skip_reason is None:
        cur_name = get_single_line_param(text, "名称")
        cur_link = get_single_line_param(text, "链接名")

        if new_title != old_title:
            actions.append("rename")
            if cur_name != display_name:
                text = set_single_line_param(text, "名称", display_name)
            if cur_link is not None and cur_link != new_title:
                text = set_single_line_param(text, "链接名", new_title)

            for key, old_pic in extract_image_params(text):
                old_pic_norm = old_pic.replace("\u3000", " ")
                if old_pic_norm == old_title:
                    new_pic = new_title
                elif old_pic_norm.startswith(old_title + " "):
                    new_pic = new_title + old_pic_norm[len(old_title) :]
                elif old_pic_norm.startswith(old_title + "_"):
                    new_pic = new_title + old_pic_norm[len(old_title) :]
                else:
                    warnings.append(
                        f"无法自动推导图片新名：{key}={old_pic!r}（旧名 {old_title!r}）"
                    )
                    continue
                if old_pic != new_pic:
                    text = set_single_line_param(text, key, new_pic)
                if old_pic_norm != new_pic:
                    file_moves.append(
                        FileMovePlan(
                            param_name=key,
                            old_pic=old_pic_norm,
                            new_pic=new_pic,
                            from_file=f"文件:{old_pic_norm}.png",
                            to_file=f"文件:{new_pic}.png",
                        )
                    )
        else:
            if (
                cur_name is not None
                and cur_name != display_name
                and cur_name.replace("\u3000", " ") != old_title
            ):
                text = set_single_line_param(text, "名称", display_name)
                actions.append("sync_name_param")

    # 2. 画师更新
    if do_illustrator and ce.illustrator and ce.illustrator != "---":
        cur_ill = get_single_line_param(text, "画师")
        cn_ill = format_cn_illustrator(ce.illustrator)
        if cur_ill is not None and cur_ill != cn_ill:
            text = set_single_line_param(text, "画师", cn_ill)
            actions.append("illustrator")

    # 3. 持有技能日文笔误修复（如 #2408 「自身のQuick...」）
    if do_event_skill:
        cur_skill = get_multiline_param(text, "持有技能")
        if cur_skill and "自身の" in cur_skill:
            fixed_skill = cur_skill.replace("自身の", "自身的")
            text = set_multiline_param(text, "持有技能", fixed_skill)
            actions.append("skill_typo")

    # 4. 残留日文的活动技能更新
    if do_event_skill and ce.event_skills:
        cur_ev = get_multiline_param(text, "活动技能")
        if cur_ev and JP_EVENT_MARKER_RE.search(cur_ev):
            cn_ev = "\n".join(format_cn_event_skill(s) for s in ce.event_skills)
            if cn_ev != cur_ev:
                text = set_multiline_param(text, "活动技能", cn_ev)
                actions.append("event_skill")

    # 5. 官中解说（或空解说直接填 |解说=）
    if do_comment and ce.comment:
        cn_comment = ce.formatted_comment()
        cur_gz = get_multiline_param(text, "官中解说")
        cur_js = get_multiline_param(text, "解说")

        if cur_gz is not None:
            if not cur_gz or (
                overwrite_cn_comment and not _same_comment(cur_gz, cn_comment)
            ):
                text = set_multiline_param(text, "官中解说", cn_comment)
                actions.append("cn_comment")
        elif not cur_js:
            if cur_js is not None:
                text = set_multiline_param(text, "解说", cn_comment)
                actions.append("fill_comment")
            else:
                warnings.append("页面既无 |解说= 也无 |官中解说=，跳过解说更新")
        elif not _same_comment(cur_js, cn_comment):
            text = insert_cn_comment(text, cn_comment)
            actions.append("cn_comment")

    return CeUpdatePlan(
        collection_no=ce.collection_no,
        svt_id=ce.svt_id,
        old_title=old_title,
        new_title=new_title,
        raw_cn_name=ce.name,
        revid=page.revid,
        timestamp=page.timestamp,
        before=page.content,
        after=text,
        actions=actions,
        skip_rename_reason=skip_reason,
        file_moves=file_moves,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# 改名引起的站内引用 / 重定向 / 数据页改写
# ---------------------------------------------------------------------------


def rewrite_redirect_page(content: str, old_title: str, new_title: str) -> str:
    """更新 ``礼装XXXX`` 重定向页指向新标题。"""
    escaped = _title_regex(old_title)
    pattern = re.compile(rf"(\[\[:?){escaped}(\]\])")
    new_content, count = pattern.subn(rf"\g<1>{new_title}\g<2>", content)
    if count:
        return new_content
    if re.match(r"^\s*#(?:redirect|重定向)\s*\[\[", content, re.I):
        return f"#redirect [[{new_title}]]"
    return content


def rewrite_data_list_page(
    content: str, renames_by_id: dict[int, tuple[str, str]]
) -> tuple[str, int]:
    """批量更新 ``礼装图鉴/数据`` 中指定 ``id=`` 块的 ``name=`` 与 ``name_link=``。"""
    if not renames_by_id:
        return content, 0
    blocks = content.split("\n\n")
    changed_blocks = 0
    out: list[str] = []
    for block in blocks:
        m = re.match(r"^id=(\d+)\b", block.strip())
        if not m or int(m.group(1)) not in renames_by_id:
            out.append(block)
            continue
        cid = int(m.group(1))
        _, new_title = renames_by_id[cid]
        updated = re.sub(r"^name=.*$", f"name={new_title}", block, count=1, flags=re.M)
        updated = re.sub(
            r"^name_link=.*$", f"name_link={new_title}", updated, count=1, flags=re.M
        )
        if updated != block:
            changed_blocks += 1
        out.append(updated)
    return "\n\n".join(out), changed_blocks


def rewrite_crafts_csv_page(
    content: str, renames_by_id: dict[int, tuple[str, str]]
) -> tuple[str, int]:
    """批量更新 ``微件:CraftsList/data`` 中指定 ``id`` 行的 ``name``/``name_link``。"""
    if not renames_by_id:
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

    changed_rows = 0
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
        if cid not in renames_by_id:
            out_lines.append(line)
            continue
        _, new_title = renames_by_id[cid]
        if row[name_idx] == new_title and row[link_idx] == new_title:
            out_lines.append(line)
            continue
        row[name_idx] = new_title
        row[link_idx] = new_title
        buf = io.StringIO()
        csv.writer(buf, lineterminator="").writerow(row)
        out_lines.append(buf.getvalue() + newline)
        changed_rows += 1
    return "".join(out_lines), changed_rows


def _title_regex(title: str) -> str:
    """构造可同时匹配半角空格、下划线与全角空格的标题正则。"""
    parts = re.split(r"[ _\u3000]+", title)
    return r"[ _\u3000]+".join(re.escape(p) for p in parts)


def rewrite_backlink_page(
    content: str,
    old_title: str,
    new_title: str,
    file_pairs: Sequence[tuple[str, str]] = (),
) -> tuple[str, int, list[str]]:
    """在引用页上安全替换礼装旧标题（跳过注释 / nowiki / 日文名称 / 歧义纯文本）。

    返回 ``(改写后文本, 替换次数, 残留疑似提及行列表)``。
    """
    protected = [m.span() for m in _PROTECTED_RE.finditer(content)]
    pieces: list[str] = []
    total = 0
    cursor = 0

    def rewrite_chunk(chunk: str) -> tuple[str, int]:
        count = 0
        # 1. 文件引用：文件:旧图片名.png / File:旧图片名.png
        for old_pic, new_pic in file_pairs:
            pic_re = re.compile(
                rf"((?:文件|File|Image):[ \t]*){_title_regex(old_pic)}(\.png\b)",
                re.I,
            )
            chunk, n = pic_re.subn(rf"\g<1>{new_pic}\g<2>", chunk)
            count += n

        t_pat = _title_regex(old_title)

        # 2a. 自同名管道链接：[[旧名|旧名]] -> [[新名|新名]]
        self_pipe_re = re.compile(
            rf"(\[\[:?[ \t]*){t_pat}([ \t]*\|[ \t]*){t_pat}([ \t]*\]\])"
        )
        chunk, n = self_pipe_re.subn(rf"\g<1>{new_title}\g<2>{new_title}\g<3>", chunk)
        count += n

        # 2b. 普通 Wikilink：[[旧名]]、[[旧名|显示]]、[[旧名#锚点]]、[[:旧名]]
        link_re = re.compile(rf"(\[\[:?[ \t]*){t_pat}([ \t]*(?:\||#|\]\]))")
        chunk, n = link_re.subn(rf"\g<1>{new_title}\g<2>", chunk)
        count += n

        # 2c. 图片链接目标：[[文件:...|link=旧名]] 或 |link=旧名|
        img_link_re = re.compile(
            rf"(\|[ \t]*link[ \t]*=[ \t]*){t_pat}([ \t]*(?:\||\]\]))"
        )
        chunk, n = img_link_re.subn(rf"\g<1>{new_title}\g<2>", chunk)
        count += n

        # 3. 嵌入：{{:旧名}}、{{:旧名|...}}
        trans_re = re.compile(rf"(\{{\{{:[ \t]*){t_pat}([ \t]*(?:\||\}}\}}))")
        chunk, n = trans_re.subn(rf"\g<1>{new_title}\g<2>", chunk)
        count += n

        # 4. 模板参数值（整项匹配，严格排除 日文名称= / 原文名称= / 显示日文名称=）
        param_re = re.compile(
            rf"((?:\||=|;;|、|,|，)[ \t]*){t_pat}([ \t]*(?=\||\}}\}}|;;|、|,|，|\n|$))"
        )
        param_hits = 0

        def _param_repl(match: re.Match[str]) -> str:
            nonlocal param_hits
            prefix_end = match.start() + len(match.group(1))
            line_start = chunk.rfind("\n", 0, prefix_end) + 1
            line_prefix = chunk[line_start:prefix_end]
            if _ORIGINAL_NAME_PARAM_RE.search(line_prefix):
                return match.group(0)
            param_hits += 1
            return f"{match.group(1)}{new_title}{match.group(2)}"

        chunk = param_re.sub(_param_repl, chunk)
        count += param_hits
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
    new_content = "".join(pieces)

    # 排查替换后是否还有残留的 old_title，供人工复核
    residual: list[str] = []
    check_re = re.compile(_title_regex(old_title))
    for lineno, line in enumerate(new_content.splitlines(), start=1):
        if "日文名称=" in line or "原文名称=" in line or "显示日文名称=" in line:
            continue
        if check_re.search(line):
            residual.append(f"L{lineno}: {line.strip()[:120]}")

    return new_content, total, residual


def rewrite_backlink_page_multi(
    content: str,
    renames: Sequence[tuple[str, str, Sequence[tuple[str, str]]]],
) -> tuple[str, int, list[str]]:
    """在同一引用页上依次应用多条礼装改名，汇总替换次数与残留提醒。"""
    text = content
    total = 0
    residuals: list[str] = []
    for old_title, new_title, file_pairs in renames:
        text, n, res = rewrite_backlink_page(text, old_title, new_title, file_pairs)
        total += n
        residuals.extend(f"[{old_title}→{new_title}] {line}" for line in res)
    return text, total, residuals


# ---------------------------------------------------------------------------
# 报告输出
# ---------------------------------------------------------------------------


def write_ce_cn_report(
    bundle: CeCnPlanBundle,
    report_dir: Path,
    stem: str = "plan-ce-cn",
) -> tuple[Path, Path]:
    """写出礼装国服翻译同步预演报告（Markdown 清单 + 全量 Diff）。"""
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")

    plans = bundle.ce_plans
    changed_pages = [p for p in plans if p.page_changed]
    renamed = [p for p in plans if p.needs_rename]
    skipped_renames = [p for p in plans if p.skip_rename_reason]
    all_file_moves = [fm for p in plans for fm in p.file_moves]
    changed_refs = [r for r in bundle.ref_edits if r.changed]
    changed_data = [d for d in bundle.data_edits if d.changed]
    warnings = [(p.collection_no, p.old_title, w) for p in plans for w in p.warnings]
    residuals = [(r.title, line) for r in bundle.ref_edits for line in r.residual_lines]

    ref_count_by_ce: dict[int, int] = {}
    for ref in changed_refs:
        for cid in ref.ce_ids:
            ref_count_by_ce[cid] = ref_count_by_ce.get(cid, 0) + 1

    lines = [
        "# 概念礼装国服翻译同步预演报告",
        "",
        f"生成于 {stamp}。",
        "",
        "## 汇总",
        "",
        f"- 检查礼装总数：**{len(plans)}**（缺失跳过：{len(bundle.missing_ids)}）",
        f"- 礼装页正文待改动：**{len(changed_pages)}**",
        f"- 礼装页待改名（移动不留重定向）：**{len(renamed)}**",
        f"- 伴随卡面文件待移动：**{len(all_file_moves)}**",
        f"- 站内引用 / 重定向页待改动：**{len(changed_refs)}**",
        f"- 数据汇总页待改动：**{len(changed_data)}**",
        f"- 跳过改名（和谐名等）：**{len(skipped_renames)}**",
        f"- 告警条目：**{len(warnings)}**，残留疑似纯文本提及：**{len(residuals)}**",
        "",
    ]

    if bundle.missing_ids:
        lines += [
            f"> [!WARNING]\n> 以下编号未在主数据或 Wiki 上找到：{bundle.missing_ids}",
            "",
        ]

    if renamed:
        lines += [
            "## 待改名礼装清单",
            "",
            (
                "| No. | 原页面标题 | 新页面标题（国服） | 目标冲突 "
                "| 卡面文件移动 | 关联引用页 |"
            ),
            "| ---: | --- | --- | :---: | --- | ---: |",
        ]
        for p in renamed:
            conflict = "⚠️ 已存在" if p.target_exists else "无"
            files_str = (
                "<br>".join(
                    f"`{fm.from_file}` → `{fm.to_file}`"
                    + (" ⚠️原图缺失" if fm.old_exists is False else "")
                    + (" ⚠️目标已存在" if fm.target_exists else "")
                    for fm in p.file_moves
                )
                or "无"
            )
            lines.append(
                f"| {p.collection_no} "
                f"| [{p.old_title}](https://fgo.wiki/w/{p.old_title}) "
                f"| `{p.new_title}` | {conflict} | {files_str} "
                f"| {ref_count_by_ce.get(p.collection_no, 0)} |"
            )
        lines.append("")

    if skipped_renames:
        lines += [
            "## 已跳过改名（保留站内标题）",
            "",
            "| No. | 站内标题 | 国服主数据名 | 原因 |",
            "| ---: | --- | --- | --- |",
        ]
        for p in skipped_renames:
            lines.append(
                f"| {p.collection_no} | {p.old_title} "
                f"| `{p.raw_cn_name}` | {p.skip_rename_reason} |"
            )
        lines.append("")

    ill_plans = [p for p in plans if "illustrator" in p.actions]
    if ill_plans:
        lines += [
            f"## 画师名更新（{len(ill_plans)} 页）",
            "",
            "| No. | 礼装 | 原画师 | 新画师 |",
            "| ---: | --- | --- | --- |",
        ]
        for p in ill_plans:
            old_ill = get_single_line_param(p.before, "画师") or ""
            new_ill = get_single_line_param(p.after, "画师") or ""
            lines.append(
                f"| {p.collection_no} | {p.new_title} | `{old_ill}` | `{new_ill}` |"
            )
        lines.append("")

    ev_plans = [
        p for p in plans if "event_skill" in p.actions or "skill_typo" in p.actions
    ]
    if ev_plans:
        lines += [
            f"## 活动技能 / 持有技能更新（{len(ev_plans)} 页）",
            "",
            "| No. | 礼装 | 改动 |",
            "| ---: | --- | --- |",
        ]
        for p in ev_plans:
            tags = ", ".join(a for a in p.actions if a in {"event_skill", "skill_typo"})
            lines.append(f"| {p.collection_no} | {p.new_title} | `{tags}` |")
        lines.append("")

    if changed_refs or changed_data:
        lines += [
            "## 站内联动引用与数据页改动",
            "",
            "| 页面 | 类型 | 涉及礼装 | 替换次数 |",
            "| --- | --- | --- | ---: |",
        ]
        for r in [*changed_refs, *changed_data]:
            ids_str = ", ".join(f"#{i}" for i in sorted(set(r.ce_ids)))
            lines.append(f"| {r.title} | `{r.kind}` | {ids_str} | {r.replacements} |")
        lines.append("")

    if bundle.skipped_refs:
        lines += [
            "## 已跳过的非内容名字空间引用（讨论页 / 用户页）",
            "",
            "| No. | 礼装旧名 | 引用页 |",
            "| ---: | --- | --- |",
        ]
        for cid, old_t, ref_t in bundle.skipped_refs:
            lines.append(f"| {cid} | {old_t} | {ref_t} |")
        lines.append("")

    if warnings:
        lines += ["## 告警", ""]
        for cid, title, msg in warnings:
            lines.append(f"- **#{cid} {title}**：{msg}")
        lines.append("")

    if residuals:
        lines += [
            "## 残留疑似提及（需人工复核）",
            "",
            "| 所在页面 | 行内容 |",
            "| --- | --- |",
        ]
        for ref_t, line in residuals:
            escaped = line.replace("|", "\\|")
            lines.append(f"| {ref_t} | `{escaped}` |")
        lines.append("")

    lines += [
        f"## 全部待改动礼装（{len(changed_pages)} 页）",
        "",
        "| No. | 页面 | 改动项 |",
        "| ---: | --- | --- |",
    ]
    for p in changed_pages:
        label = f"{p.old_title} → {p.new_title}" if p.needs_rename else p.old_title
        actions_str = ", ".join(f"`{a}`" for a in p.actions)
        lines.append(f"| {p.collection_no} | {label} | {actions_str} |")

    diff_chunks: list[str] = []
    for p in changed_pages:
        if d := p.diff():
            diff_chunks.append(d)
    for r in [*changed_refs, *changed_data]:
        if d := r.diff():
            diff_chunks.append(d)

    diff_path = report_dir / f"{stem}.diff"
    diff_path.write_text("".join(diff_chunks) or "（无改动）\n", encoding="utf-8")

    lines += ["", f"完整 diff 见 `{diff_path.name}`。"]
    md_path = report_dir / f"{stem}.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return md_path, diff_path
