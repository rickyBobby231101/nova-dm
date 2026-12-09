"""The door: loopback by default, and a seat or the DM password on every way in.

These do not need the SRD. A fight is not required to prove the door is shut.
"""
import os
import sys

import pytest
from flask_socketio import SocketIOTestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app as app_module
from engine import auth

# Events that run the game. A seated player who was only read the join code
# must be refused on every one of them. Adding a dm_* handler without listing
# it here fails the classification test below, which reads the registry.
DM_EVENTS = (
    "monster_search",
    "dm_start_encounter",
    "dm_damage",
    "dm_heal",
    "dm_condition",
    "dm_next_turn",
    "dm_end_encounter",
    "dm_award_xp",
)


@pytest.fixture
def client():
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def _cookies(resp):
    return resp.headers.getlist("Set-Cookie")


def _attrs(cookie: str) -> list[str]:
    """Flags after the value. The value itself can contain any letters."""
    return [part.strip() for part in cookie.split(";")[1:]]


def test_bind_defaults_to_loopback(monkeypatch):
    monkeypatch.delenv("NOVA_DM_BIND", raising=False)
    assert app_module.listen_host() == "127.0.0.1"


def test_bind_honours_an_explicit_address():
    assert app_module.listen_host("0.0.0.0") == "0.0.0.0"
    assert app_module.listen_host("100.99.1.2") == "100.99.1.2"
    assert app_module.listen_host("localhost") == "127.0.0.1"
    assert app_module.listen_host("") == "127.0.0.1"


def test_bind_tailscale_uses_the_tailnet_address_only(monkeypatch):
    monkeypatch.setattr(app_module, "_tailscale_bind_ip", lambda: "100.64.0.8")
    assert app_module.listen_host("tailscale") == "100.64.0.8"


def test_bind_tailscale_does_not_fall_open_onto_the_lan(monkeypatch):
    """No tailnet address must not become 'listen on every interface'."""
    monkeypatch.setattr(app_module, "_tailscale_bind_ip", lambda: None)
    with pytest.raises(SystemExit):
        app_module.listen_host("tailscale")


def test_the_seat_cookie_is_httponly_and_not_secure_on_plain_http(client):
    resp = client.post("/join", data={"name": "Chazel", "join_code": auth.join_code()},
                       base_url="http://127.0.0.1")
    cookies = _cookies(resp)
    seat = _attrs(next(c for c in cookies if c.startswith("session_token=")))
    signed = _attrs(next(c for c in cookies if c.startswith("session=")))
    for attrs in (seat, signed):
        assert "HttpOnly" in attrs
        assert "SameSite=Lax" in attrs
        assert "Secure" not in attrs


def test_cookies_are_secure_when_the_browser_used_https(client):
    resp = client.post("/join", data={"name": "Chazel", "join_code": auth.join_code()},
                       base_url="https://127.0.0.1")
    cookies = _cookies(resp)
    assert "Secure" in _attrs(next(c for c in cookies if c.startswith("session_token=")))
    assert "Secure" in _attrs(next(c for c in cookies if c.startswith("session=")))


def test_tailscale_serve_counts_as_https(client):
    """serve terminates TLS and proxies from loopback with X-Forwarded-Proto."""
    resp = client.post(
        "/join",
        data={"name": "Chazel", "join_code": auth.join_code()},
        base_url="http://127.0.0.1",
        headers={"X-Forwarded-Proto": "https"},
    )
    seat = next(c for c in _cookies(resp) if c.startswith("session_token="))
    assert "Secure" in _attrs(seat)


def test_a_direct_client_cannot_forge_the_secure_flag(client):
    resp = client.post(
        "/join",
        data={"name": "Chazel", "join_code": auth.join_code()},
        base_url="http://192.168.1.20",
        headers={"X-Forwarded-Proto": "https"},
        environ_overrides={"REMOTE_ADDR": "192.168.1.50"},
    )
    seat = _attrs(next(c for c in _cookies(resp) if c.startswith("session_token=")))
    assert "Secure" not in seat
    assert "HttpOnly" in seat


def test_join_throttles_a_run_of_wrong_codes(client, monkeypatch):
    monkeypatch.setattr(auth.join_attempts, "max_failures", 3)
    for _ in range(3):
        resp = client.post("/join", data={"name": "Ada", "join_code": "WRONG1"})
        assert resp.status_code == 403

    # The right code is refused too, or the lockout ends at the guess that hit.
    resp = client.post("/join", data={"name": "Ada", "join_code": auth.join_code()})
    assert resp.status_code == 429
    assert b"Too many" in resp.data
    assert "session_token" not in resp.headers.get("Set-Cookie", "")
    assert client.get("/characters").status_code == 302


def test_dm_login_throttles_separately_from_the_join_code(client, monkeypatch):
    monkeypatch.setattr(app_module.encounter, "list_conditions", lambda: [])
    monkeypatch.setattr(auth.dm_attempts, "max_failures", 3)
    client.post("/join", data={"name": "Ada", "join_code": auth.join_code()})

    for _ in range(3):
        resp = client.post("/dm", data={"dm_password": "NOPE"})
        assert resp.status_code == 403

    resp = client.post("/dm", data={"dm_password": auth.dm_password()})
    assert resp.status_code == 429
    assert client.get("/dm").status_code == 200
    assert b"Encounter Builder" not in client.get("/dm").data


def test_pages_other_than_the_door_are_closed(client):
    closed = [
        "/characters",
        "/play",
        "/play?character_id=1",
        "/dm",
        "/api/encounter",
        "/api/character/1",
        "/character/1/export",
        "/avatar/" + "ab" * 16 + ".png",
        "/narration/" + "ab" * 16 + ".wav",
    ]
    for path in closed:
        resp = client.get(path)
        assert resp.status_code == 302, path
        assert resp.headers["Location"].endswith("/")


def test_posts_without_a_seat_do_not_enter(client):
    for path in ("/characters", "/characters/import", "/character/1/claim",
                 "/character/1/release", "/character/1/avatar", "/dm"):
        resp = client.post(path, data={"name": "x"})
        assert resp.status_code == 302, path


def test_static_javascript_is_not_the_campaign(client):
    resp = client.get("/static/narration.js")
    assert resp.status_code == 200
    body = resp.data.lower()
    assert b"campaign_log" not in body
    assert b"join_code" not in body


def test_every_socket_event_is_classified():
    """A new event that forgets its guard shows up here as unclassified."""
    handlers = app_module.socketio.server.handlers["/"]
    seat = {name for name, fn in handlers.items() if getattr(fn, "_needs_seat", False)}
    dm = {name for name, fn in handlers.items() if getattr(fn, "_needs_dm", False)}
    open_events = set(handlers) - seat - dm
    assert open_events == {"connect", "disconnect"}
    assert set(DM_EVENTS) <= dm
    assert {"submit_action", "roll_request", "player_roll", "set_voice",
            "watching", "companion_turn"} <= seat


def test_a_seated_player_is_refused_every_dm_event():
    client = app_module.app.test_client()
    client.post("/join", data={"name": "Chazel", "join_code": auth.join_code()})
    sock = SocketIOTestClient(app_module.app, app_module.socketio, flask_test_client=client)
    sock.get_received()

    for name in DM_EVENTS:
        sock.emit(name, {})

    denied = [r["args"][0]["event"] for r in sock.get_received() if r["name"] == "dm_denied"]
    assert len(denied) == len(DM_EVENTS)
