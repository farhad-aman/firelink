import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from firelink.rpc import Aria2, Aria2Error, Aria2Unreachable

SECRET = "s3cr3t"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(body)
        if body["method"] == "system.multicall":
            calls = body["params"][0] if body["params"] else []
            ok = all(c.get("params") and c["params"][0] == f"token:{SECRET}" for c in calls)
        else:
            token = body["params"][0] if body["params"] else None
            ok = token == f"token:{SECRET}"
        if not ok:
            payload = {"id": body["id"], "error": {"code": 1, "message": "Unauthorized"}}
        else:
            payload = {"id": body["id"], "result": self.server.replies.get(body["method"], "OK")}
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), Handler)
    srv.calls = []
    srv.replies = {}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


@pytest.fixture
def client(server):
    return Aria2("127.0.0.1", server.server_address[1], SECRET)


def test_get_version(server, client):
    server.replies["aria2.getVersion"] = {"version": "1.37.0"}
    assert client.get_version()["version"] == "1.37.0"


def test_secret_is_sent_as_first_param(server, client):
    server.replies["aria2.getVersion"] = {}
    client.get_version()
    assert server.calls[0]["params"][0] == f"token:{SECRET}"


def test_jsonrpc_envelope_is_well_formed(server, client):
    server.replies["aria2.getVersion"] = {}
    client.get_version()
    call = server.calls[0]
    assert call["jsonrpc"] == "2.0"
    assert call["method"] == "aria2.getVersion"
    assert call["id"]


def test_add_uri_passes_uris_and_options(server, client):
    server.replies["aria2.addUri"] = "gid123"
    gid = client.add_uri(["https://e.com/a.iso"], {"dir": "/tmp"})
    assert gid == "gid123"
    assert server.calls[0]["params"][1] == ["https://e.com/a.iso"]
    assert server.calls[0]["params"][2] == {"dir": "/tmp"}


def test_tell_active_sends_no_extra_params(server, client):
    server.replies["aria2.tellActive"] = []
    client.tell_active()
    assert len(server.calls[0]["params"]) == 1


def test_tell_waiting_sends_offset_and_num(server, client):
    server.replies["aria2.tellWaiting"] = []
    client.tell_waiting()
    assert server.calls[0]["params"][1:] == [0, 1000]


def test_tell_stopped_sends_offset_and_num(server, client):
    server.replies["aria2.tellStopped"] = []
    client.tell_stopped()
    assert server.calls[0]["params"][1:] == [0, 1000]


def test_change_position_params(server, client):
    server.replies["aria2.changePosition"] = 2
    assert client.change_position("g1", -1, "POS_CUR") == 2
    assert server.calls[0]["params"][1:] == ["g1", -1, "POS_CUR"]


def test_change_global_option_params(server, client):
    server.replies["aria2.changeGlobalOption"] = "OK"
    client.change_global_option({"max-overall-download-limit": "2M"})
    assert server.calls[0]["params"][1] == {"max-overall-download-limit": "2M"}


def test_get_option_sends_the_gid(server, client):
    server.replies["aria2.getOption"] = {"all-proxy": "http://127.0.0.1:2080"}
    assert client.get_option("g1")["all-proxy"] == "http://127.0.0.1:2080"
    assert server.calls[0]["params"][1:] == ["g1"]


def test_pause_unpause_remove_send_gid(server, client):
    for method, name in [
        ("aria2.pause", "pause"),
        ("aria2.unpause", "unpause"),
        ("aria2.remove", "remove"),
    ]:
        server.calls.clear()
        server.replies[method] = "g1"
        getattr(client, name)("g1")
        assert server.calls[0]["params"][1] == "g1"


def test_rpc_fault_raises_aria2error(server, client):
    bad = Aria2("127.0.0.1", server.server_address[1], "wrong-secret")
    with pytest.raises(Aria2Error) as exc:
        bad.get_version()
    assert exc.value.code == 1
    assert "Unauthorized" in exc.value.message


def test_connection_refused_raises_unreachable():
    dead = Aria2("127.0.0.1", 1, SECRET, timeout=0.5)
    with pytest.raises(Aria2Unreachable):
        dead.get_version()


def test_ids_are_unique_across_calls(server, client):
    server.replies["aria2.getVersion"] = {}
    client.get_version()
    client.get_version()
    assert server.calls[0]["id"] != server.calls[1]["id"]


def test_the_local_daemon_is_reached_directly_whatever_the_proxy_settings(server, client, monkeypatch):
    """With http_proxy set and no no_proxy entry for 127.0.0.1, urlopen sent the
    call, secret included, to the proxy, and the daemon looked unreachable."""
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    server.replies["aria2.getVersion"] = {"version": "1.37.0"}
    assert client.get_version()["version"] == "1.37.0"


def test_a_lost_daemon_is_revived_once_and_the_call_retried(server):
    dead = Aria2("127.0.0.1", 9, SECRET)
    revived = []

    def revive():
        revived.append(1)
        return server.server_address[1], SECRET

    dead.revive = revive
    server.replies["aria2.getVersion"] = {"version": "1.37.0"}
    assert dead.get_version()["version"] == "1.37.0"
    assert revived == [1]
    assert dead.port == server.server_address[1]


def test_a_daemon_that_cannot_be_revived_is_still_unreachable_and_not_retried_at_once():
    dead = Aria2("127.0.0.1", 9, SECRET)
    attempts = []

    def revive():
        attempts.append(1)
        raise Aria2Unreachable("aria2c did not answer within 5s")

    dead.revive = revive
    for _ in range(3):
        with pytest.raises(Aria2Unreachable):
            dead.get_version()
    assert attempts == [1]


def test_multicall_batches_requests_and_get_options(server, client):
    server.replies["system.multicall"] = [[{"all-proxy": "http://127.0.0.1:2080"}], [{}]]
    opts = client.get_options(["g1", "g2"])
    assert len(server.calls) == 1
    assert server.calls[0]["method"] == "system.multicall"
    inner = server.calls[0]["params"][0]
    assert [c["methodName"] for c in inner] == ["aria2.getOption", "aria2.getOption"]
    assert inner[0]["params"] == [f"token:{SECRET}", "g1"]
    assert opts == {"g1": {"all-proxy": "http://127.0.0.1:2080"}, "g2": {}}


def test_non_dict_json_response_raises_unreachable(monkeypatch):
    from firelink import rpc

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'["unexpected"]'

    monkeypatch.setattr(rpc._DIRECT, "open", lambda *a, **k: Response())
    client = Aria2("127.0.0.1", 6800, SECRET)
    with pytest.raises(Aria2Unreachable):
        client.get_version()


def test_shutdown_does_not_revive_daemon():
    dead = Aria2("127.0.0.1", 9, SECRET)
    revived = []
    dead.revive = lambda: revived.append(1) or (9, SECRET)
    with pytest.raises(Aria2Unreachable):
        dead.shutdown()
    assert revived == []


def test_multicall_empty_and_malformed_and_fault_handling(server, client):
    assert client.multicall([]) == []
    assert client.get_options([]) == {}
    assert server.calls == []

    server.replies["system.multicall"] = [[{"dir": "/tmp"}], {"code": 1, "message": "not found"}]
    assert client.get_options(["g1", "gone"]) == {"g1": {"dir": "/tmp"}}

    server.replies["system.multicall"] = [{"code": 1, "message": "Unauthorized"}]
    with pytest.raises(Aria2Error):
        client.multicall([("aria2.getGlobalStat",)])

    server.replies["system.multicall"] = [[{"only": "one"}]]
    with pytest.raises(Aria2Unreachable):
        client.multicall([("aria2.getGlobalStat",), ("aria2.tellActive",)])


def test_revived_rotates_secret_for_call_and_multicall(monkeypatch):
    seen_tokens = []
    client = Aria2("127.0.0.1", 6810, "old-secret")

    def fake_send(method, params):
        if method == "system.multicall":
            tok = params[0][0]["params"][0]
        else:
            tok = params[0]
        seen_tokens.append(tok)
        if len(seen_tokens) in (1, 3):
            raise Aria2Unreachable("down")
        if method == "system.multicall":
            return [[{"ok": True}]]
        return {"ok": True}

    rotations = iter([(6811, "new-secret-1"), (6812, "new-secret-2")])
    client.revive = lambda: next(rotations)
    monkeypatch.setattr(client, "_send", fake_send)

    assert client.get_version() == {"ok": True}
    assert client.multicall([("aria2.getGlobalStat",)]) == [[{"ok": True}]]
    assert seen_tokens == [
        "token:old-secret",
        "token:new-secret-1",
        "token:new-secret-1",
        "token:new-secret-2",
    ]
