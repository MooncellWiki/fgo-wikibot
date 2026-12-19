# fgo-wikibot

[fgo.wiki](https://fgo.wiki)（Mooncell）的维护机器人与批处理脚本，项目结构参考 `prts-wikibot`：
非敏感配置进 `config.toml` 由 pydantic 校验，凭据走环境变量 / `.env`（pydantic-settings），
日志用 loguru，MediaWiki API 走 httpx + asyncio。

- `wikibot/`：机器人本体（MediaWiki 客户端、FGO 主数据读取器、概念礼装国服翻译同步引擎、通用 `scan` / `plan` / `apply` 流水线）
- `scripts/`：可独立执行的批处理脚本（默认只读预演，传 `--apply` 才落地）
- `tests/`：全离线单测（不联网，客户端测试用 `httpx.MockTransport`）

## 快速开始

```bash
uv sync
cp .env.example .env            # 填 WIKI_USERNAME / WIKI_PASSWORD（Special:BotPasswords）
uv run wikibot check            # 自检：线上 API 登录、账号权限与 1004/ 主数据
```

## 概念礼装国服翻译同步（2229~2511）

游戏主数据放在 `1004/`（可在 `config.toml` 的 `[paths].game_data_dir` 或 `--data-dir` 指定）。
默认范围由 `config.toml` 的 `[ce_cn]` 定义：`2229~2511` 加上前面漏补的 `2220~2222` 以及国服提前实装的 `2541 / 2550 / 2685 / 2709`，自动跳过国服未开放的 `2283`。

涵盖四类同步：

1. **官中解说**：保留本站原有 `|解说=`，在 `<noinclude>|礼装分类=` 前新增 `|官中解说=`（自动将 `[#正文:注音]` 转为 `{{Ruby|正文|注音}}`）；若 `|解说=` 为空（如 `#2443`）则直接填入 `|解说=`，使模板自动移出未翻译分类。
2. **改名与站内联动**：比对主数据礼装名与现网标题，自动跳过 13 个国服和谐名（如西行者、祖政、周照、丹驹、暗匿者等）与纯全角差异，EXP 卡保留 `概念礼装EXP卡：` 前缀。改名时同步更新页内 `|名称=` / `|链接名=` / `|图片名=`（含多卡面 `图片名2..9`），移动礼装页与 `文件:*.png`（不留重定向），并聚合更新 `礼装XXXX` 重定向、站内反向链接/嵌入页以及 `礼装图鉴/数据`、`微件:CraftsList/data`。
3. **活动技能与笔误**：更新仍残留日文假名/日文活动名的 `|活动技能=`，并修正 `|持有技能=` 中的日文笔误（`#2408`）。
4. **画师名**：将仍使用日文名/旧拼写的 `|画师=` 更新为国服画师名（多位画师保持 `;;` 分隔）。

### 预演与执行

```bash
# 1. 只读预演：生成 reports/plan-ce-cn.md 与 reports/plan-ce-cn.diff
uv run wikibot ce-cn plan
# 或直接跑脚本（同样默认只读预演）：
uv run python scripts/ce_cn_translate_apply.py

# 2. 查看单张礼装的预演结果
uv run wikibot ce-cn plan --id 2229 --show 1

# 3. 空跑一遍 apply 流程确认无误
uv run wikibot --dry-run ce-cn apply

# 4. 正式写回 fgo.wiki（带 baserevid 防冲突，每步进度落盘到 state.json，可断点续跑）
uv run wikibot ce-cn apply
```

常用开关：

- `--start` / `--end` / `--id` / `--no-extra` / `-n`：灵活缩小或指定礼装编号范围
- `--no-comment` / `--no-rename` / `--no-event-skill` / `--no-illustrator`：按需开关单类改动
- `--no-refs` / `--no-data-pages`：改名时跳过引用页或数据汇总页
- `--force`：忽略 `state.json` 中已完成的记录重跑

## 通用命令

| 命令 | 作用 |
| --- | --- |
| `wikibot check` | 自检（线上 API 登录、权限检查、`1004/` 主数据） |
| `wikibot targets` / `rules` | 列出目标集合 / 规则 |
| `wikibot pages -t ce` | 列出目标集合里的页面 |
| `wikibot fetch -t ce` | 把正文抓到本地 `cache/`，之后可 `--source cache` 离线扫描 |
| `wikibot scan` / `plan` / `apply` | 通用规则扫描、预演与写入 |
| `wikibot ce-cn plan` / `apply` | 礼装国服翻译同步预演与写入 |
| `wikibot status` | 查看 `state.json` 迁移进度 |

## 配置与凭据

| 环境变量 | 必填 | 说明 |
| --- | --- | --- |
| `WIKI_USERNAME` | 写入时必填 | 主账号名，不带 `@BotName` 后缀 |
| `WIKI_PASSWORD` | 写入时必填 | 用 [Special:BotPasswords](https://fgo.wiki/w/Special:BotPasswords) 生成的机器人密码（需具备 `edit`、`move`、`movefile`、`suppressredirect` 权限） |
| `WIKI_CONFIG_PATH` | 否 | 指定 `config.toml` 路径 |

## 开发

```bash
uv run ruff check . && uv run ruff format .
uv run pytest
uv run pre-commit install
```
