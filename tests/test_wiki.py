"""异步客户端测试：登录、读取、重定向、移动、写入、重试（MockTransport，不联网）。"""

import json

import httpx
import pytest

from wikibot.config import ClientConfig
from wikibot.wiki import RetryableWikiError, Wiki, WikiError

CLIENT = ClientConfig(edit_delay=0, maxlag=0, max_retries=3, read_batch_size=2)


def make_wiki(handler, **kwargs) -> Wiki:
    return Wiki(
        "https://wiki.invalid/api.php",
        "test-agent",
        CLIENT,
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def _params(request: httpx.Request) -> dict[str, str]:
    if request.method == "GET":
        return dict(request.url.params)
    return dict(httpx.QueryParams(request.content.decode()))


async def test_login_success_and_token_refresh() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = _params(request)
        seen.append(params)
        if params.get("meta") == "tokens":
            return httpx.Response(200, json={"query": {"tokens": {"logintoken": "T1"}}})
        return httpx.Response(
            200, json={"login": {"result": "Success", "lgusername": "BotCathPalug"}}
        )

    async with make_wiki(handler) as wiki:
        assert await wiki.login("BotCathPalug", "pw") == "BotCathPalug"
    assert seen[-1]["lgtoken"] == "T1"
    assert seen[-1]["formatversion"] == "2"


async def test_read_with_redirects() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(_params(request))
        return httpx.Response(
            200,
            json={
                "query": {
                    "redirects": [{"from": "礼装2229", "to": "高贵无双的十字之峰"}],
                    "pages": [
                        {
                            "pageid": 42,
                            "ns": 0,
                            "title": "高贵无双的十字之峰",
                            "revisions": [
                                {
                                    "revid": 99,
                                    "timestamp": "2026-04-30T13:35:00Z",
                                    "slots": {"main": {"content": "|礼装id=2229"}},
                                }
                            ],
                        }
                    ],
                }
            },
        )

    async with make_wiki(handler) as wiki:
        page = await wiki.read("礼装2229", redirects=True)
    assert seen[0]["redirects"] == "1"
    assert (page.title, page.revid, page.content) == (
        "高贵无双的十字之峰",
        99,
        "|礼装id=2229",
    )


async def test_check_pages_handles_normalization() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "query": {
                    "normalized": [{"from": "文件:A　B.png", "to": "文件:A B.png"}],
                    "pages": [
                        {"ns": 6, "title": "文件:A B.png", "pageid": 1},
                        {"ns": 0, "title": "不存在页", "missing": True},
                    ],
                }
            },
        )

    async with make_wiki(handler) as wiki:
        result = await wiki.check_pages(["文件:A　B.png", "不存在页"])
    assert result == {"文件:A　B.png": True, "不存在页": False}


async def test_iter_backlinks_follows_continuation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        params = _params(request)
        if "blcontinue" not in params:
            return httpx.Response(
                200,
                json={
                    "query": {
                        "backlinks": [{"pageid": 1, "ns": 0, "title": "礼装2229"}]
                    },
                    "continue": {"blcontinue": "0|2", "continue": "-||"},
                },
            )
        return httpx.Response(
            200,
            json={
                "query": {
                    "backlinks": [{"pageid": 2, "ns": 0, "title": "玛修·基列莱特"}]
                }
            },
        )

    async with make_wiki(handler) as wiki:
        titles = [ref.title async for ref in wiki.iter_backlinks("高贵无双的十字之峰")]
    assert titles == ["礼装2229", "玛修·基列莱特"]


async def test_maxlag_is_retried_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                200, json={"error": {"code": "maxlag", "info": "数据库滞后"}}
            )
        return httpx.Response(
            200, json={"query": {"general": {"sitename": "Mooncell"}}}
        )

    async with make_wiki(handler) as wiki:
        assert (await wiki.siteinfo())["general"]["sitename"] == "Mooncell"
    assert calls["n"] == 2


async def test_permanent_error_is_not_retried() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"error": {"code": "badtoken", "info": "无效"}})

    async with make_wiki(handler) as wiki:
        with pytest.raises(WikiError) as exc:
            await wiki.siteinfo()
    assert not isinstance(exc.value, RetryableWikiError)
    assert calls["n"] == 1


async def test_move_sends_noredirect_and_token() -> None:
    sent: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        params = _params(request)
        if params.get("meta") == "tokens":
            return httpx.Response(200, json={"query": {"tokens": {"csrftoken": "C"}}})
        sent.update(params)
        return httpx.Response(
            200, json={"move": {"from": params["from"], "to": params["to"]}}
        )

    async with make_wiki(handler) as wiki:
        await wiki.move("旧名", "新名", "同步国服译名", noredirect=True)
    assert sent["action"] == "move"
    assert sent["from"] == "旧名"
    assert sent["to"] == "新名"
    assert sent["noredirect"] == "1"
    assert sent["movetalk"] == "1"
    assert sent["assert"] == "bot"
    assert sent["token"] == "C"


async def test_move_dry_run_never_writes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"dry-run 不该发请求：{json.dumps(_params(request))}")

    async with make_wiki(handler, dry_run=True) as wiki:
        res = await wiki.move("旧名", "新名", "理由")
    assert res["move"]["result"] == "DryRun"


async def test_smw_ask_handles_pagination_and_empty_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        q = _params(request)["query"]
        if "空查询" in q:
            return httpx.Response(200, json={"query": {"results": []}})
        if "offset=2" in q:
            return httpx.Response(
                200, json={"query": {"results": {"卡池C": {"fulltext": "卡池C"}}}}
            )
        return httpx.Response(
            200,
            json={
                "query": {
                    "results": {
                        "卡池A": {"fulltext": "卡池A"},
                        "卡池B": {"fulltext": "卡池B"},
                    }
                },
                "query-continue-offset": 2,
            },
        )

    async with make_wiki(handler) as wiki:
        assert await wiki.smw_ask("[[推荐召唤礼装::心意的滋味]]") == [
            "卡池A",
            "卡池B",
            "卡池C",
        ]
        assert await wiki.smw_ask("[[推荐召唤礼装::空查询]]") == []


async def test_edit_sends_baserevid_and_bot_flags() -> None:
    sent: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        params = _params(request)
        if params.get("meta") == "tokens":
            return httpx.Response(200, json={"query": {"tokens": {"csrftoken": "C"}}})
        sent.update(params)
        return httpx.Response(
            200, json={"edit": {"result": "Success", "newrevid": 123}}
        )

    async with make_wiki(handler) as wiki:
        result = await wiki.edit("侍神者", "新内容", "摘要", baserevid=99)
    assert result["edit"]["newrevid"] == 123
    assert sent["baserevid"] == "99"
    assert sent["nocreate"] == "1"
    assert sent["bot"] == "1"
    assert sent["assert"] == "bot"
