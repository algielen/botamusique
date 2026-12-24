"""Bounded, network-free regression tests for radio metadata handling."""

import io

from botamusique.media import radio

URL = "http://example.com/stream"


class FakeResponse:
    def __init__(self, *, headers=None, raw=None, content=None):
        self.headers = headers or {}
        self.raw = raw
        if content is not None:
            self.content = content
        self.closed = False

    def close(self):
        self.closed = True


class ICYRaw:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.calls = []

    def read(self, size=-1):
        self.calls.append(size)
        return self.chunks.pop(0) if self.chunks else b""


class HugeRaw:
    def __init__(self):
        self.calls = []

    def read(self, size=-1):
        self.calls.append(size)
        if size < 0:
            raise AssertionError("unbounded read requested")
        return b"x" * size


def test_negative_and_malformed_icy_headers_are_contained(monkeypatch):
    for header in ("-1", "not-a-number"):
        raw = ICYRaw([b"", b""])
        response = FakeResponse(headers={"icy-metaint": header}, raw=raw)
        monkeypatch.setattr(radio, "_radio_request", lambda *args, _response=response, **kwargs: _response)

        assert radio.get_radio_title(URL) == URL
        assert response.closed
        if header == "-1":
            assert raw.calls[0] == 0
        else:
            assert raw.calls == []


def test_non_utf8_and_truncated_icy_metadata_do_not_escape(monkeypatch):
    raw = ICYRaw([b"", b"\x01", b"StreamTitle='\xff';"])
    response = FakeResponse(headers={"icy-metaint": "0"}, raw=raw)
    monkeypatch.setattr(radio, "_radio_request", lambda *args, **kwargs: response)

    assert radio.get_radio_title(URL) == URL
    assert response.closed

    truncated = FakeResponse(
        headers={"icy-metaint": "0"}, raw=ICYRaw([b"", b""])
    )
    monkeypatch.setattr(radio, "_radio_request", lambda *args, **kwargs: truncated)
    assert radio.get_radio_title(URL) == URL
    assert truncated.closed


def test_description_gets_are_streamed_and_size_bounded(monkeypatch):
    calls = []

    def fake_request(method, url, config, settings_db, **kwargs):
        calls.append((method, url, kwargs))
        if method == "head":
            return FakeResponse(headers={"content-type": "application/json"})
        return FakeResponse(raw=HugeRaw())

    monkeypatch.setattr(radio, "_radio_request", fake_request)

    assert radio.get_radio_server_description(URL) == URL
    gets = [call for call in calls if call[0] == "get"]
    assert len(gets) == 2
    assert all(call[2].get("stream") is True for call in gets)


def test_malformed_description_json_is_a_failed_optional_probe(monkeypatch):
    def fake_request(method, url, config, settings_db, **kwargs):
        if method == "head":
            return FakeResponse(headers={"content-type": "application/json"})
        return FakeResponse(raw=io.BytesIO(b"{}"))

    monkeypatch.setattr(radio, "_radio_request", fake_request)

    assert radio.get_radio_server_description(URL) == URL


def test_standalone_radio_request_still_uses_url_policy(monkeypatch):
    sentinel = object()
    calls = []

    def fake_policy(method, url, config, settings_db, **kwargs):
        calls.append((method, url, config, settings_db, kwargs))
        return sentinel

    monkeypatch.setattr(radio, "request_with_policy", fake_policy)
    monkeypatch.setattr(
        radio.requests,
        "get",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("direct request bypassed policy")
        ),
    )

    assert radio._radio_request("get", URL, None, None) is sentinel
    assert calls[0][2] is not None
