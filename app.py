"""nova-dm web app: player join -> character creation -> live play. Phase 2 --
no DM/LLM pipeline yet (that's Phase 3); the action box in player.html exists
but isn't wired to anything. This phase proves the multiplayer plumbing works
via a real live-sync round trip: roll a check, every connected device sees it."""
import functools
import json
import os
import shutil
import socket as _socket
import subprocess
from datetime import timedelta

import requests
from flask import (
    Flask,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask.sessions import SecureCookieSessionInterface
from flask_socketio import SocketIO, emit, join_room

from engine import (
    auth,
    avatar,
    backup,
    character,
    chronicle,
    companion,
    conditions,
    dice,
    dm,
    encounter,
    handoff,
    llm,
    portable,
    presence,
    rules,
    voice,
)

app = Flask(__name__)
# Persisted outside the repo and generated on first run. The old hardcoded key
# was fine while nothing but the living room could reach this; it is not fine
# now that the session cookie is the only thing saying who the DM is.
app.secret_key = auth.secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Secure is decided per request: on for HTTPS (including tailscale serve,
    # which terminates TLS and proxies to this process), off for localhost.
    SESSION_COOKIE_SECURE=False,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)
socketio = SocketIO(app, async_mode="threading")


def _request_is_https() -> bool:
    """True when the browser is on HTTPS.

    `tailscale serve` terminates TLS on the tailnet and proxies plain HTTP
    from 127.0.0.1, marking the original scheme in X-Forwarded-Proto. That
    header is only trusted from loopback — a client that can connect directly
    must not get to decide the cookie flags.
    """
    remote = request.remote_addr or ""
    if remote in ("127.0.0.1", "::1"):
        proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto == "https":
            return True
    return bool(request.is_secure)


def _cookie_secure() -> bool:
    forced = os.environ.get("NOVA_DM_COOKIE_SECURE", "").strip().lower()
    if forced in ("1", "true", "yes", "on"):
        return True
    if forced in ("0", "false", "no", "off"):
        return False
    try:
        return _request_is_https()
    except RuntimeError:
        return False


class _SessionInterface(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return _cookie_secure()


app.session_interface = _SessionInterface()


def _set_player_cookie(resp, token: str):
    """The seat cookie. HttpOnly so page script cannot read it, Secure when
    the browser arrived over HTTPS, SameSite so another site cannot post it."""
    resp.set_cookie(
        "session_token",
        token,
        max_age=60 * 60 * 24 * 30,
        httponly=True,
        samesite="Lax",
        secure=_cookie_secure(),
        path="/",
    )
    return resp


def _client_key() -> str:
    """Who to throttle. Behind `tailscale serve` every player is 127.0.0.1,
    and the real address is the first X-Forwarded-For hop. Off loopback that
    header is the client's to forge, so it is ignored."""
    remote = request.remote_addr or ""
    if remote in ("127.0.0.1", "::1"):
        forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return remote or "unknown"


@app.after_request
def _no_stale_pages(resp):
    """Never let a browser cache a page of this app.

    Every HTML page here is a live view of a shared table -- who is at it, what
    your characters are, whose turn it is -- and none of it is safe to re-serve
    from disk. The server was sending no cache headers at all, which leaves the
    decision to the browser: a phone reported the page simply not reloading, and
    a stale character list looks exactly like losing your party.

    Audio is the deliberate exception. A narration clip is written once under a
    generated id and never changes, so caching it saves re-downloading the DM's
    voice over a phone connection.
    """
    if resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
    return resp


OLLAMA_HOST = llm.OLLAMA_HOST

CAMPAIGN_ROOM = "campaign"  # one shared campaign for now -- multi-campaign is out of scope


def _announce_narration(clip):
    """Tell every connected device a clip is ready to play.

    Called from engine.voice's worker thread, not a request context, which is why
    it uses socketio.emit with an explicit room rather than flask_socketio.emit.
    """
    socketio.emit("narration", clip, room=CAMPAIGN_ROOM)


voice.set_broadcast(_announce_narration)


@app.template_filter("initials")
def _initials(name):
    """Two letters for a character with no picture yet. An empty circle reads as
    broken; initials read as someone who simply hasn't chosen one."""
    return avatar.initials(name)


def _at_the_table() -> bool:
    """Has this browser given the join code? Held in the signed session, so it
    cannot be set by anyone who does not know the secret key."""
    return bool(session.get("at_the_table"))


def _is_dm() -> bool:
    """The join code seats you. The DM password runs the fight.

    Watching the table and playing a character need the join code. Starting
    encounters, dealing damage, awarding XP, and the rest of the manual
    controls need the DM password as well. A code read aloud over a call is
    not the credential that should be able to do those — anyone holding the
    phone it was typed into would otherwise have the board.

    The controls themselves stay. They are the escape hatch for when the model
    stalls or gets something badly wrong.
    """
    return _at_the_table() and bool(session.get("is_dm"))


def _player_owns(character_id) -> bool:
    """The character on this socket belongs to the seated player."""
    player = _current_player()
    char = character.get_character(character_id) if character_id else None
    return bool(player and char and char["player_id"] == player["id"])


def _current_player():
    if not _at_the_table():
        return None
    token = request.cookies.get("session_token")
    if not token:
        return None
    return character.get_player_by_token(token)


def requires_table(view):
    """Everything about the campaign is behind the join code."""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if not _at_the_table():
            return redirect(url_for("join"))
        return view(*args, **kwargs)
    return wrapper


@app.route("/")
def join():
    if _current_player():
        return redirect(url_for("characters"))
    return render_template("join.html", need_code=not _at_the_table())


@app.route("/join", methods=["POST"])
def do_join():
    name = request.form.get("name", "").strip()
    if not name:
        return redirect(url_for("join"))

    # An already-seated browser doesn't re-enter the code to make a second
    # character; a new one always does.
    if not _at_the_table():
        key = _client_key()
        if auth.join_attempts.blocked(key):
            return render_template(
                "join.html", need_code=True, name=name,
                error="Too many tries. Wait a few minutes and try again.",
            ), 429
        if not auth.check_join_code(request.form.get("join_code", "")):
            auth.join_attempts.record_failure(key)
            return render_template("join.html", need_code=True,
                                   error="That join code isn't right.",
                                   name=name), 403
        auth.join_attempts.record_success(key)
        session["at_the_table"] = True
        session.permanent = True

    # Reuse the seat rather than minting a new one. create_player() on every
    # submit left a trail of empty player rows -- fifteen of them by the time
    # anyone noticed -- each new one owning nothing, while the characters stayed
    # behind on the row before it. Backing out to the join screen and coming in
    # again was enough to lose your party.
    player = _current_player()

    # A cookie pointing at an empty seat must not outrank the name. Observed
    # 2026-09-05 on Daniel's phone: it still held an August cookie for one of
    # the empty "Chazel" rows, so `_current_player() or find_player_by_name()`
    # short-circuited on the cookie and the page said "No characters yet" while
    # his elf druid sat on player 15. The cookie was right about who he was and
    # wrong about which chair he had ended up in.
    #
    # find_player_by_name already prefers the seat that actually has
    # characters; it simply was never consulted once a cookie existed. So: keep
    # the cookie's seat unless it is empty and a seat under the same name is
    # not. Never move someone off a seat that holds characters.
    if player and not character.list_characters_for_player(player["id"]):
        by_name = character.find_player_by_name(name)
        if by_name and by_name["id"] != player["id"] \
                and character.list_characters_for_player(by_name["id"]):
            player = by_name

    player = player or character.find_player_by_name(name)
    if not player:
        player = character.create_player(name)

    resp = make_response(redirect(url_for("characters")))
    return _set_player_cookie(resp, player["session_token"])


@app.route("/characters", methods=["GET", "POST"])
def characters():
    player = _current_player()
    if not player:
        return redirect(url_for("join"))

    if request.method == "POST":
        ability_scores = {k: int(request.form.get(k, 10))
                          for k in ["str", "dex", "con", "int", "wis", "cha"]}
        char = character.create_character(
            player_id=player["id"],
            name=request.form.get("name", "Adventurer").strip(),
            race=request.form.get("race"),
            class_=request.form.get("class"),
            ability_scores=ability_scores,
        )
        return redirect(url_for("play", character_id=char["id"]))

    return _render_characters(player)


def _render_characters(player, import_error: str = None, status: int = 200):
    chars = character.list_characters_for_player(player["id"])
    html = render_template("characters.html", player=player, characters=chars,
                           npcs=character.list_npcs(),
                           classes=character.list_srd_classes(),
                           races=character.list_srd_races(), import_error=import_error)
    return (html, status) if import_error else html


@app.route("/character/<int:character_id>/claim", methods=["POST"])
def claim_character(character_id):
    """Take over one of the Cathedral's entities.

    They are NPCs the DM voices until somebody plays them. Claiming moves the
    character off the Cathedral seat and onto yours; nothing about the sheet
    changes, so an entity picked up mid-campaign keeps whatever has happened
    to it.
    """
    player = _current_player()
    if not player:
        return redirect(url_for("join"))
    r = character.claim_character(character_id, player["id"])
    if "error" in r:
        return _render_characters(player, import_error=r["error"], status=409)
    return redirect(url_for("play", character_id=character_id))


@app.route("/character/<int:character_id>/release", methods=["POST"])
def release_character(character_id):
    """Hand an entity back to the Cathedral, and to the DM's voice."""
    player = _current_player()
    if not player:
        return redirect(url_for("join"))
    r = character.release_character(character_id, player["id"])
    if "error" in r:
        return _render_characters(player, import_error=r["error"], status=409)
    return redirect(url_for("characters"))


@app.route("/character/<int:character_id>/export")
def export_character(character_id):
    player = _current_player()
    if not player:
        return redirect(url_for("join"))
    char = character.get_character(character_id)
    if not char or char["player_id"] != player["id"]:
        return redirect(url_for("characters"))

    payload = portable.export_character(character_id)
    resp = make_response(json.dumps(payload, indent=2))
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Content-Disposition"] = f'attachment; filename="{portable.filename_for(char)}"'
    return resp


@app.route("/characters/import", methods=["POST"])
def import_character():
    player = _current_player()
    if not player:
        return redirect(url_for("join"))

    upload = request.files.get("file")
    blob = upload.read().decode("utf-8", "replace") if upload and upload.filename else ""
    blob = blob or request.form.get("pasted", "")

    # Submitting the form empty is the commonest way to press this button, and
    # it used to fall through to the JSON parser and come back as "That isn't
    # valid JSON (Expecting value, line 1)" -- which reads like the player's
    # file is broken when they have not chosen one yet.
    if not blob.strip():
        return _render_characters(
            player, "Choose a .nova-dm.json file, or paste one into the box.", 400)

    try:
        char = portable.import_character(portable.parse(blob), player["id"])
    except portable.PortableError as e:
        # A bad paste is a normal thing for a player to do -- say what's wrong on
        # the page rather than handing them a 500.
        return _render_characters(player, import_error=str(e), status=400)
    except UnicodeDecodeError:
        return _render_characters(player, import_error="That file isn't text.", status=400)

    return redirect(url_for("play", character_id=char["id"]))


@app.route("/character/<int:character_id>/avatar", methods=["POST"])
def upload_avatar(character_id):
    """A player gives their own character a face. Only their own."""
    player = _current_player()
    if not player:
        return redirect(url_for("join"))
    char = character.get_character(character_id)
    if not char or char["player_id"] != player["id"]:
        return redirect(url_for("characters"))

    upload = request.files.get("image")
    blob = upload.read() if upload and upload.filename else b""
    try:
        avatar.set_for_character(character_id, blob)
    except avatar.AvatarError as e:
        # Choosing the wrong file is a normal thing to do on a phone -- say what
        # was wrong on the page rather than handing back a 400 and no advice.
        return _render_characters(player, import_error=str(e), status=400)

    socketio.emit("sheet_update", {"character": character.get_character(character_id)},
                  room=CAMPAIGN_ROOM)
    return redirect(url_for("characters"))


@app.route("/avatar/<avatar_id>")
@requires_table
def avatar_image(avatar_id):
    """Serve a portrait. avatar.path accepts only names it generated itself, so
    an id arriving from a URL cannot walk out of the directory."""
    found = avatar.path(avatar_id)
    if found is None:
        return jsonify({"error": "not found"}), 404
    return send_file(found, mimetype=avatar.mimetype(avatar_id), conditional=True)


@app.route("/play")
def play():
    player = _current_player()
    if not player:
        return redirect(url_for("join"))
    character_id = request.args.get("character_id", type=int)
    char = character.get_character(character_id) if character_id else None
    if not char or char["player_id"] != player["id"]:
        return redirect(url_for("characters"))
    return render_template("player.html", companions=character.list_npcs(), player=player, character=char)


def _render_dm(can_control: bool, error: str = None, status: int = 200):
    html = render_template(
        "dm.html",
        encounter=encounter.get_state(),
        characters=character.list_active_characters(),
        conditions=encounter.list_conditions(),
        scene=chronicle.get_scene(),
        here=presence.here(),
        can_control=can_control,
        error=error,
    )
    return html if status == 200 else (html, status)


@app.route("/dm", methods=["GET", "POST"])
@requires_table
def dm_screen():
    """The table, watched. The controls are a second door.

    Anyone with the join code can watch: the feed, the board, who is
    connected. Starting fights, dealing damage, and awarding XP need the DM
    password. The form on this page is that door; the socket events are
    where it is actually enforced.
    """
    if request.method == "POST":
        key = _client_key()
        if auth.dm_attempts.blocked(key):
            return _render_dm(False, "Too many tries. Wait a few minutes and try again.", 429)
        if not auth.check_dm_password(request.form.get("dm_password", "")):
            auth.dm_attempts.record_failure(key)
            return _render_dm(False, "That password isn't right.", 403)
        auth.dm_attempts.record_success(key)
        session["is_dm"] = True
        session.permanent = True
        return redirect(url_for("dm_screen"))
    return _render_dm(_is_dm())


@app.route("/narration/<clip_id>.wav")
@requires_table
def narration_clip(clip_id):
    """Serve one synthesized clip to whichever devices were told about it.

    voice.clip_path refuses anything that isn't one of its own hex names, so a
    crafted id can't walk out of the clip directory. Behind the join code too --
    narration is the story, and the story is for the table.
    """
    path = voice.clip_path(clip_id)
    if path is None:
        return jsonify({"error": "not found"}), 404
    return send_file(path, mimetype="audio/wav", conditional=True)


@app.route("/api/encounter")
@requires_table
def api_encounter():
    return jsonify({"encounter": encounter.get_state()})


@app.route("/api/character/<int:character_id>")
@requires_table
def api_character(character_id):
    char = character.get_character(character_id)
    player = _current_player()
    # Same rule as /play: a seat reads its own sheet. The DM reads any of them.
    # 404 either way, so guessing ids doesn't confirm who exists.
    if not char or (not _is_dm() and (not player or char["player_id"] != player["id"])):
        return jsonify({"error": "not found"}), 404
    return jsonify(char)


def at_table_only(handler):
    """A socket event that any seated player may send, and nobody else.

    `connect` already refuses a browser that never gave the join code. This
    is the same check on the event itself: a connection that raced the
    refusal, or one whose cookie has since been dropped, must not still be
    able to roll, act, or mute the table.
    """
    @functools.wraps(handler)
    def wrapper(*args, **kwargs):
        if not _at_the_table():
            return None
        return handler(*args, **kwargs)
    wrapper._needs_seat = True
    return wrapper


def dm_only(handler):
    """Guard for the events that run the game rather than play in it.

    Gating /dm alone would have been theatre: the page is just buttons, and every
    button is a socket event any connected client can emit. This is where the
    DM's authority actually lives — the DM password, not merely the join code.
    """
    @functools.wraps(handler)
    def wrapper(*args, **kwargs):
        if not _is_dm():
            emit("dm_denied", {"event": handler.__name__})
            return None
        return handler(*args, **kwargs)
    wrapper._needs_dm = True
    return wrapper


@socketio.on("connect")
def on_connect():
    # Refusing the connection outright, rather than letting it sit in the room
    # ignored: an unauthenticated socket should not receive campaign broadcasts.
    if not _at_the_table():
        return False

    join_room(CAMPAIGN_ROOM)
    player = _current_player()
    presence.arrive(request.sid, player["name"] if player else None)
    socketio.emit("who_is_here", {"here": presence.here()}, room=CAMPAIGN_ROOM)

    # A device joining mid-session needs the current state of the shared speaker
    # and whatever fight is already underway.
    emit("voice_state", {"enabled": voice.is_enabled(), "available": voice.available(),
                         "sink": voice.sink()})
    emit("encounter_update", {"encounter": encounter.get_state()})
    # ...and the story. This was missing, and the gap is invisible from the
    # server: a phone that sleeps or backgrounds its browser drops the socket,
    # and everything narrated meanwhile is broadcast to a room it is no longer
    # in. It reconnects to an empty feed and looks like nothing ever happened.
    emit("feed_history", {"entries": _recent_feed()})
    # ...and whether the table is mid-turn. Same class of gap as the feed: the
    # client disables its submit button on `dm_state` and re-enables it only on
    # the matching end, which it cannot receive while disconnected. A phone that
    # slept through a turn, or any page open across a restart, otherwise comes
    # back to a button that never works again.
    emit("dm_state", dm.turn_state())
    return None


# What the feed shows, oldest first so it reads in order. `archive` is left out:
# those are the imported Cathedral sessions, which are history rather than
# anything this table just watched happen.
FEED_KINDS = ("action", "dm", "roll", "hp", "encounter", "level_up", "level", "xp")


def _recent_feed(limit: int = 30) -> list:
    with character._campaign_con() as con:
        rows = con.execute(
            "SELECT kind, actor, content FROM campaign_log "
            f"WHERE kind IN ({','.join('?' for _ in FEED_KINDS)}) "
            "ORDER BY id DESC LIMIT ?",
            (*FEED_KINDS, limit),
        ).fetchall()
    return [{"text": r["content"], "kind": r["kind"]} for r in reversed(rows)]


@socketio.on("roll_request")
@at_table_only
def on_roll_request(data):
    data = data or {}
    character_id = data.get("character_id")
    ability = data.get("ability", "str")
    proficient = bool(data.get("proficient", False))
    # The HTTP play page already refuses someone else's sheet. The socket
    # used to roll for any id a seated player could guess.
    if not _player_owns(character_id):
        emit("roll_result", {"error": "unknown character"})
        return
    char = character.get_character(character_id)
    if not char:
        emit("roll_result", {"error": "unknown character"})
        return
    # A poisoned character rolls at disadvantage whether or not they remember to.
    adv = conditions.check_advantage(json.loads(char["conditions_json"] or "[]"))
    result = dice.roll_check(char, ability, proficient=proficient, adv=adv)
    character.log_campaign_event(
        "roll", char["name"],
        f"{char['name']} rolls {rules.ability_label(ability)}: "
        f"{result['d20']}+{result['modifier']}={result['total']}"
    )
    socketio.emit("roll_result", {"character": char["name"], **result}, room=CAMPAIGN_ROOM)


@socketio.on("disconnect")
def on_disconnect():
    presence.depart(request.sid)
    socketio.emit("who_is_here", {"here": presence.here()}, room=CAMPAIGN_ROOM)


@socketio.on("watching")
@at_table_only
def on_watching(data):
    """A device says which character's sheet it has open, so the table view can
    show people rather than just a count."""
    presence.set_character(request.sid, (data or {}).get("character"))
    socketio.emit("who_is_here", {"here": presence.here()}, room=CAMPAIGN_ROOM)


@socketio.on("player_roll")
@at_table_only
def on_player_roll(data):
    """A player picked up the die the DM asked for.

    The token is all the client sends. It cannot send a number -- a client that
    could would send a twenty every time -- so the engine still rolls; this only
    says when. The token is broadcast with the prompt so every phone can show
    it, which means any seated player can see it: only the character's own
    player, or the DM, is allowed to answer it.
    """
    data = data or {}
    token = data.get("token")
    character_id = handoff.character_for(token)
    if character_id is not None and not _player_owns(character_id) and not _is_dm():
        return
    handoff.answer(token)


@socketio.on("companion_turn")
@at_table_only
def on_companion_turn(data):
    """Let an unclaimed entity take its turn.

    Triggered rather than automatic, and one at a time. Measured on this box,
    a companion takes 59-85 seconds to decide before the turn's own narration
    call even begins — firing all seven every round would be a seven-minute
    round, and the humans would be waiting on characters nobody is playing.

    So the table calls on them: "Tillagon?" and Tillagon answers. That also
    keeps the Observer initiating, which is the rule everywhere else in this
    system.
    """
    character_id = data.get("character_id")
    char = character.get_character(character_id)
    if not char:
        return
    if not companion.is_automated(char):
        emit("companion_error", {"error": f"{char['name']} is being played"})
        return

    socketio.emit("campaign_event",
                  {"text": f"{char['name']} is deciding…", "kind": "action"},
                  room=CAMPAIGN_ROOM)

    action_text = companion.decide(char)
    if not action_text:
        socketio.emit("campaign_event",
                      {"text": f"{char['name']} holds.", "kind": "action"},
                      room=CAMPAIGN_ROOM)
        return

    # The same path a player's action takes. A companion turn is a real turn;
    # a parallel one would be a second place for turn logic to drift.
    dm.handle_player_action(character_id, action_text, socketio)


@socketio.on("submit_action")
@at_table_only
def on_submit_action(data):
    data = data or {}
    character_id = data.get("character_id")
    action_text = (data.get("action_text") or "").strip()
    if not action_text or not _player_owns(character_id):
        return
    dm.handle_player_action(character_id, action_text, socketio)


def _broadcast_encounter():
    """One full-state payload after any change, from either driver -- the human at
    /dm or the AI DM's tools. Small enough to send whole, and it keeps every device
    correct regardless of which one moved."""
    socketio.emit("encounter_update", {"encounter": encounter.get_state()}, room=CAMPAIGN_ROOM)


@socketio.on("monster_search")
@dm_only
def on_monster_search(data):
    data = data or {}
    monsters = encounter.list_srd_monsters(
        query=(data.get("query") or "").strip() or None,
        max_cr=data.get("max_cr"),
    )
    emit("monster_results", {"monsters": monsters[:60]})


@socketio.on("dm_start_encounter")
@dm_only
def on_dm_start_encounter(data):
    state = encounter.start_encounter(
        data.get("name") or "Encounter",
        data.get("monsters") or [],
        character_ids=data.get("character_ids"),
    )
    order = ", ".join(f"{c['name']} ({c['initiative']})" for c in state["combatants"])
    text = f"Encounter: {state['name']}. Initiative -- {order}"
    character.log_campaign_event("encounter", "DM", text)
    socketio.emit("campaign_event", {"text": text, "kind": "encounter"}, room=CAMPAIGN_ROOM)
    _broadcast_encounter()


@socketio.on("dm_damage")
@dm_only
def on_dm_damage(data):
    result = encounter.damage_combatant(data.get("combatant_id"), data.get("amount", 0))
    if "error" not in result:
        socketio.emit("campaign_event", {"text": result["text"], "kind": "hp"}, room=CAMPAIGN_ROOM)
    _broadcast_encounter()


@socketio.on("dm_heal")
@dm_only
def on_dm_heal(data):
    result = encounter.heal_combatant(data.get("combatant_id"), data.get("amount", 0))
    if "error" not in result:
        socketio.emit("campaign_event", {"text": result["text"], "kind": "hp"}, room=CAMPAIGN_ROOM)
    _broadcast_encounter()


@socketio.on("dm_condition")
@dm_only
def on_dm_condition(data):
    if data.get("apply"):
        result = encounter.apply_condition(
            data.get("combatant_id"), data.get("condition"),
            data.get("level"), data.get("duration_rounds"),
            data.get("until_turn_of"), data.get("until_boundary") or "end",
        )
    else:
        result = encounter.remove_condition(data.get("combatant_id"), data.get("condition"))
    if "error" in result:
        # Immunity refusals are worth showing the table, not swallowing.
        socketio.emit("campaign_event", {"text": result["error"], "kind": "condition"},
                      room=CAMPAIGN_ROOM)
    else:
        socketio.emit("campaign_event", {"text": result["text"], "kind": "condition"},
                      room=CAMPAIGN_ROOM)
    _broadcast_encounter()


@socketio.on("dm_next_turn")
@dm_only
def on_dm_next_turn():
    state = encounter.advance_turn()
    if state:
        # Anything that ran out this round is announced, so effects visibly end
        # rather than just stopping.
        for ended in state.get("expired_conditions") or []:
            socketio.emit("campaign_event", {"text": ended["text"], "kind": "condition"},
                          room=CAMPAIGN_ROOM)
        text = f"Round {state['round']} -- {state['current']['name']}'s turn."
        character.log_campaign_event("encounter", "DM", text)
        socketio.emit("campaign_event", {"text": text, "kind": "encounter"}, room=CAMPAIGN_ROOM)
    _broadcast_encounter()


@socketio.on("dm_end_encounter")
@dm_only
def on_dm_end_encounter():
    # Counted before the fight closes -- ending it clears the board this reads.
    award = encounter.victory_xp()
    if encounter.end_encounter():
        socketio.emit("campaign_event", {"text": "The encounter ends.", "kind": "encounter"},
                      room=CAMPAIGN_ROOM)
        if award["per_character"]:
            dm.award_xp(award["character_ids"], award["per_character"], socketio,
                        reason=dm._victory_reason(award["defeated"]))
    _broadcast_encounter()


@socketio.on("dm_award_xp")
@dm_only
def on_dm_award_xp(data):
    """The human DM's manual grant. Goes through the same path as the AI DM's
    tool, so a level-up earned this way is announced identically."""
    amount = int(data.get("amount") or 0)
    if not amount:
        return
    ids = data.get("character_ids") or [c["id"] for c in character.list_active_characters()]
    dm.award_xp(ids, amount, socketio, reason=data.get("reason"))


@socketio.on("set_voice")
@at_table_only
def on_set_voice(data):
    # Room-wide: this silences the DM for everyone, which is a table decision.
    # Muting only your own device is separate and lives in the browser, so one
    # player stepping away doesn't take the narration from everyone else.
    voice.set_enabled(bool(data.get("enabled")))
    socketio.emit(
        "voice_state",
        {"enabled": voice.is_enabled(), "available": voice.available(), "sink": voice.sink()},
        room=CAMPAIGN_ROOM,
    )


def _lan_ip():
    try:
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # no packet actually sent, just picks the local route
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


def _ollama_rivals():
    """Warn when Ollama is holding a model other than the DM's.

    This box runs Ollama with OLLAMA_MAX_LOADED_MODELS=1, so a resident model
    that is not ours has to be evicted and ours loaded before a turn can start
    -- and evicting a 3.5GB model to load a 1.4GB one is minutes, not seconds.

    Deliberately about *models* rather than about other applications. The first
    version of this named nova-cathedral, on the theory that another app sharing
    Ollama was the problem. That was wrong: Nova asks for the same llama3.2:1b
    the DM does, requests to Ollama run in parallel, and Nova idles at 0.2% of a
    core. Measured with it running, a turn was 83.5s; with it stopped, 93.4s.
    The slow turn that started the theory had a stale qwen3 sitting in Ollama
    from an experiment -- a resident wrong model, which is what this now checks.
    """
    try:
        response = requests.get(f"{OLLAMA_HOST}/api/ps", timeout=3)
        loaded = [m["name"] for m in response.json().get("models", [])]
    except Exception:
        return []

    wanted = llm.PROVIDERS[llm.chain()[0]].default_model if llm.chain() else None
    strangers = [m for m in loaded if m != wanted]
    if not strangers or not wanted:
        return []
    return [
        f"\n  ! Ollama is holding {', '.join(strangers)} but the DM wants {wanted}.\n"
        f"    Only one model stays resident, so the first turn will pay to swap\n"
        f"    them over. To do it now instead of mid-game:\n"
        f"        ollama stop {strangers[0]}"
    ]


def _tailscale_self() -> dict:
    if not shutil.which("tailscale"):
        return {}
    try:
        status = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True, timeout=5, text=True,
        )
        if status.returncode != 0:
            return {}
        return json.loads(status.stdout).get("Self") or {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def _tailscale_ips() -> list:
    return list(_tailscale_self().get("TailscaleIPs") or [])


def _tailscale_bind_ip() -> str | None:
    """The 100.x address, if Tailscale has one. Not a LAN address."""
    for ip in _tailscale_ips():
        if isinstance(ip, str) and ip.startswith("100."):
            return ip
    return None


def _tailscale_address():
    """This machine's name on the tailnet, if it is on one.

    MagicDNS when there is one — easier to read out than 100.x.y.z — and the
    raw address otherwise. This is what a phone opens. It is not an address
    this process binds unless NOVA_DM_BIND says so.
    """
    self_node = _tailscale_self()
    if not self_node:
        return None
    name = (self_node.get("DNSName") or "").rstrip(".")
    if name:
        return name
    ips = self_node.get("TailscaleIPs") or []
    return ips[0] if ips else None


def listen_host(raw: str | None = None) -> str:
    """Where the process listens.

    Loopback unless the operator opts in. The game is not on the LAN and not
    on the public internet unless someone sets NOVA_DM_BIND to an address that
    is. `tailscale` means this machine's 100.x address, which other tailnet
    devices can open and the wifi cannot. It does not fall back to 0.0.0.0:
    a missing tailnet must not become "listen everywhere".

    On a rootless Tailscale (userspace networking) the 100.x address is not
    in the kernel, so binding it accepts nothing. `tailscale serve` is the
    path that works there: HTTPS on the tailnet, proxied to 127.0.0.1.
    """
    if raw is None:
        raw = os.environ.get("NOVA_DM_BIND", "127.0.0.1")
    choice = (raw or "").strip()
    if choice.lower() in ("", "loopback", "localhost", "127.0.0.1"):
        return "127.0.0.1"
    if choice.lower() == "tailscale":
        ip = _tailscale_bind_ip()
        if not ip:
            raise SystemExit(
                "NOVA_DM_BIND=tailscale but this machine has no Tailscale "
                "100.x address. Leave NOVA_DM_BIND unset and run "
                "`tailscale serve --bg 5050` so the tailnet proxies to "
                "127.0.0.1."
            )
        return ip
    return choice


if __name__ == "__main__":
    host = listen_host()
    port = int(os.environ.get("NOVA_DM_PORT", "5050"))

    lan = _lan_ip()
    tailnet = _tailscale_address()

    print(f"nova-dm listening on {host}:{port}")
    if host in ("127.0.0.1", "::1", "localhost"):
        print(f"  this machine: http://127.0.0.1:{port}")
        print(f"  phone:        tailscale serve --bg {port}")
        if tailnet:
            print(f"                then https://{tailnet}/")
        else:
            print("                (tailscale is not connected)")
        print("  LAN and the public internet cannot open this.")
    elif host.startswith("100."):
        print(f"  tailnet only: http://{host}:{port}")
        if tailnet:
            print(f"                https://{tailnet}/  if `tailscale serve` is also on")
    else:
        print(f"  bound to {host}, which is not loopback.")
        if host in ("0.0.0.0", "::", "[::]"):
            print("  ! every interface is open. The wifi can reach this game.")
            print("    Unset NOVA_DM_BIND to listen on 127.0.0.1 only.")
            if lan:
                print(f"    wifi would be http://{lan}:{port}")

    # The codes are printed every start, not just the first: they live in a file
    # nobody is going to go looking for, and the DM needs to read the join code
    # out loud at the top of a session.
    print(f"  join code:   {auth.join_code()}      <- share this with the players")
    print(f"  DM password: {auth.dm_password()}  <- keep this")
    print(f"  (stored in {auth.SECRETS_PATH})")

    # Snapshot before the table opens. Cheap (tens of KB), automatic, and the
    # one moment we know the campaign is intact -- nobody remembers to back up
    # a game they are about to play.
    saved = backup.snapshot("startup")
    if saved:
        print(f"  campaign backed up: {saved.name}")

    for warning in _ollama_rivals():
        print(warning)

    socketio.run(app, host=host, port=port, allow_unsafe_werkzeug=True)
