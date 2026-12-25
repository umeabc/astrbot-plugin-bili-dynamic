import urllib.parse


import pytest

from bili_client import (
    BiliDynamicClient,
    RiskControlError,
    extract_uid,
    parse_cookie_string,
    wbi_sign,
)


class _FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.content = b"img-bytes"

    def json(self):
        return self._payload


class _FakeCookies:
    def __init__(self):
        self.data = {}

    def set(self, k, v, domain="", path="/"):
        self.data[k] = v


class _FakeSession:
    def __init__(self, script):
        self.script = script
        self.cookies = _FakeCookies()
        self.urls = []

    async def get(self, url, **kwargs):
        self.urls.append(url)
        if "/x/web-interface/nav" in url:
            return _FakeResp(
                {
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                        }
                    },
                }
            )
        if "www.bilibili.com/" == url or url.startswith("https://www.bilibili.com"):
            return _FakeResp({"code": 0})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self):
        pass


def test_extract_uid_and_cookie():
    assert extract_uid("12345") == "12345"
    assert extract_uid("https://space.bilibili.com/546195?spm_id_from=1") == "546195"
    assert extract_uid("UID: 9988") == "9988"
    assert extract_uid("abc") == ""
    assert parse_cookie_string(" SESSDATA=abc; bili_jct=xyz ; broken ") == {
        "SESSDATA": "abc",
        "bili_jct": "xyz",
    }


def test_wbi_sign():
    q = wbi_sign({"b": "a!b'c(d)e", "a": "2", "host_mid": "2"}, "7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45")
    params = urllib.parse.parse_qs(q)
    assert params["a"] == ["2"]
    assert params["b"] == ["abcde"]
    assert "wts" in params
    assert len(params["w_rid"][0]) == 32


async def test_fetch_retries_risk_control_then_success(monkeypatch):
    import asyncio

    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    ok_payload = {"code": 0, "data": {"items": [{"id_str": "1"}], "has_more": False}}
    script = [
        _FakeResp({"code": -352, "message": "-352"}),
        _FakeResp({"code": 0, "data": {"items": [], "has_more": False}}),
        _FakeResp(ok_payload),
    ]
    fake = _FakeSession(script)
    client = BiliDynamicClient()

    async def fake_get_session():
        return fake, {"User-Agent": "test"}

    monkeypatch.setattr(client, "_get_session", fake_get_session)
    monkeypatch.setattr(client, "_reset_session", lambda: _noop())
    data = await client.fetch_user_dynamics("2")
    assert len(data["items"]) == 1
    await client.close()


async def _noop():
    return None


async def test_persistent_empty_raises_risk_control(monkeypatch):
    import asyncio

    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    empty = _FakeResp({"code": 0, "data": {"items": [], "has_more": False}})
    script = [empty, empty, empty]
    fake = _FakeSession(script)
    client = BiliDynamicClient()

    async def fake_get_session():
        return fake, {"User-Agent": "test"}

    monkeypatch.setattr(client, "_get_session", fake_get_session)
    monkeypatch.setattr(client, "_reset_session", lambda: _noop())
    with pytest.raises(RiskControlError):
        await client.fetch_user_dynamics("3")
    await client.close()
