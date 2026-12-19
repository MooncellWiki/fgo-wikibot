"""配置加载、目标匹配与礼装编号范围校验。"""

import pytest
from pydantic import ValidationError

from wikibot.config import CeCnConfig, Config, load_config, repo_root


def test_repo_config_is_valid() -> None:
    """仓库里的 config.toml 必须能过校验。"""
    config = load_config(repo_root() / "config.toml")
    assert config.api_url == "https://fgo.wiki/api.php"
    assert "ce" in config.targets
    assert config.targets["ce"].category == "分类:概念礼装"
    assert config.ce_cn.start_id == 2229
    assert config.ce_cn.end_id == 2511
    assert 2283 in config.ce_cn.skip_ids


def _config(targets: dict) -> Config:
    return Config.model_validate(
        {"api_url": "https://x.invalid/api.php", "user_agent": "t", "targets": targets}
    )


def test_target_include_exclude() -> None:
    config = _config(
        {"t": {"namespaces": [10], "include": [r"^模板:"], "exclude": [r"/doc$"]}}
    )
    target = config.target("t")
    assert target.matches("模板:概念礼装")
    assert not target.matches("模板:概念礼装/doc")
    assert not target.matches("微件:X")


def test_unknown_target_lists_available_ones() -> None:
    config = _config({"t": {"namespaces": [10]}})
    with pytest.raises(KeyError, match="未知的目标"):
        config.target("nope")


def test_extra_keys_are_rejected() -> None:
    with pytest.raises(ValidationError):
        _config({"t": {"namespaces": [10], "typo": 1}})


def test_bad_regex_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _config({"t": {"namespaces": [10], "include": ["("]}})


def test_full_title_uses_namespace_names() -> None:
    config = Config.model_validate(
        {
            "api_url": "https://x.invalid/api.php",
            "user_agent": "t",
            "namespace_names": {6: "文件", 10: "模板", 274: "微件"},
            "targets": {"t": {"namespaces": [10]}},
        }
    )
    assert config.full_title(10, "概念礼装") == "模板:概念礼装"
    assert config.full_title(274, "CraftsList/data") == "微件:CraftsList/data"
    assert config.full_title(0, "侍神者") == "侍神者"


def test_ce_cn_target_ids_merges_extra_and_excludes_skip() -> None:
    ce_cfg = CeCnConfig(
        start_id=2229,
        end_id=2232,
        extra_ids=[2220, 2541],
        skip_ids=[2230],
    )
    assert ce_cfg.target_ids() == [2220, 2229, 2231, 2232, 2541]
    assert ce_cfg.target_ids(include_extra=False) == [2229, 2231, 2232]
    assert ce_cfg.target_ids(start_id=2231, end_id=2232, include_extra=False) == [
        2231,
        2232,
    ]
    with pytest.raises(ValueError, match="起始编号"):
        ce_cfg.target_ids(start_id=2300, end_id=2200)
