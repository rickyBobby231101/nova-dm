"""Phase 11: enough of a lock for a game that leaves the LAN.

Everything here was deliberately absent while nova-dm was a LAN app: the threat
model was "my friends, in my house, on my wifi", and a join form that asked for
nothing was the right amount of friction. Playing online changes who can reach
the door, not who is invited -- so this adds the smallest thing that keeps
strangers out, and nothing more.

Two secrets, because there are two different powers. The **join code** lets you
play: it is short, spoken aloud over a call, and typed on a phone. The **DM
password** lets you run the game -- start encounters, deal damage, award XP --
and is deliberately longer and separate, because handing someone a seat at the
table should not hand them the board.

They are stored in plaintext, on purpose. Daniel has to be able to read the join
code back to tell it to someone, which a hash cannot do, and the file sits in his
own home directory at mode 0600: anyone who can read it already has his account,
at which point the campaign database is theirs anyway. Hashing here would buy
nothing and cost the one thing the code is for.
"""
import hashlib
import json
import os
import secrets
import stat
import threading
import time
from pathlib import Path

# No 0/O/1/I/5/S: these get read aloud over a voice call and typed on a phone
# keyboard, and a code nobody can dictate is a code nobody can join with.
ALPHABET = "ABCDEFGHJKMNPQRTUVWXYZ2346789"

JOIN_CODE_LENGTH = 6
DM_PASSWORD_LENGTH = 10

SECRETS_PATH = Path(
    os.environ.get("NOVA_DM_SECRETS", Path.home() / ".config" / "nova-dm" / "secrets.json")
)

_cache = None


def _generate(length: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def _fresh() -> dict:
    return {
        "secret_key": secrets.token_hex(32),
        "join_code": _generate(JOIN_CODE_LENGTH),
        "dm_password": _generate(DM_PASSWORD_LENGTH),
    }


def load() -> dict:
    """Read the secrets, creating them on first run.

    Kept outside the repo entirely: a secret in the working tree is one `git add
    .` away from being committed, and this file is the difference between a
    private game and an open one.
    """
    global _cache
    if _cache is not None:
        return _cache

    if SECRETS_PATH.exists():
        # A file left world-readable by an older run, or by a copy, is still
        # the join code. Tighten it before anything else reads it.
        try:
            os.chmod(SECRETS_PATH, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        try:
            data = json.loads(SECRETS_PATH.read_text())
        except (OSError, json.JSONDecodeError):
            data = {}
    else:
        data = {}

    # Fill in anything missing rather than regenerating the lot -- rotating the
    # join code because the DM password was absent would lock out a live table.
    fresh = _fresh()
    changed = False
    for key, value in fresh.items():
        if not data.get(key):
            data[key] = value
            changed = True

    if changed:
        save(data)

    _cache = data
    return data


def save(data: dict):
    """Write secrets at mode 0600, with no world-readable moment in between.

    `Path.write_text` creates the file with the process umask and only then
    chmods it. Under a permissive umask that is a window where the join code
    is readable. Open the temp file at 0600, chmod again in case the umask
    widened the open, then replace.
    """
    directory = SECRETS_PATH.parent
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, stat.S_IRWXU)  # 0700
    except OSError:
        pass
    payload = (json.dumps(data, indent=2) + "\n").encode()
    tmp = SECRETS_PATH.with_name(SECRETS_PATH.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, SECRETS_PATH)
    os.chmod(SECRETS_PATH, stat.S_IRUSR | stat.S_IWUSR)  # 0600


def secret_key() -> str:
    return load()["secret_key"]


def join_code() -> str:
    return load()["join_code"]


def dm_password() -> str:
    return load()["dm_password"]


def _matches(supplied: str, actual: str) -> bool:
    """Case- and space-insensitive, and constant time for any length.

    Someone is typing this on a phone while being read it over a call, so
    demanding exact case would fail people who are entering the right code.
    The comparison is a digest of both sides: `compare_digest` on the raw
    strings returns early when the lengths differ, which is exactly the
    guess a phone keyboard produces. Two SHA-256 digests are the same width,
    so the compare itself does not leak the length or a matching prefix.
    """
    cleaned = (supplied or "").strip().replace(" ", "").replace("-", "").upper()
    # A megabyte of junk should not be what makes the door slow.
    cleaned = cleaned[:128]
    left = hashlib.sha256(cleaned.encode()).digest()
    right = hashlib.sha256((actual or "").upper().encode()).digest()
    return secrets.compare_digest(left, right)


def check_join_code(supplied: str) -> bool:
    return _matches(supplied, join_code())


def check_dm_password(supplied: str) -> bool:
    return _matches(supplied, dm_password())


def rotate(which: str) -> str:
    """Issue a new join code or DM password. Returns the new value.

    Wanted the evening someone shares a screenshot of the join screen.
    """
    if which not in ("join_code", "dm_password"):
        raise ValueError(f"nothing called {which!r} to rotate")
    data = load()
    length = JOIN_CODE_LENGTH if which == "join_code" else DM_PASSWORD_LENGTH
    data[which] = _generate(length)
    save(data)
    return data[which]


def reset_cache():
    """Drop the in-process copy. For tests, and after editing the file by hand."""
    global _cache
    _cache = None


class AttemptLimiter:
    """Pause an address after a run of wrong codes.

    The join code is six characters dictated over a call, which is short
    enough to guess if the door will answer forever. A handful of misses
    from one address pauses that address. The code itself is not changed,
    so a player who mistypes is waiting, not locked out of the campaign.
    """

    def __init__(self, max_failures: int = 8, window_seconds: float = 900,
                 lock_seconds: float = 900):
        self.max_failures = max_failures
        self.window = window_seconds
        self.lock_seconds = lock_seconds
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}
        self._mu = threading.Lock()

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._mu:
            return now < self._locked_until.get(key, 0)

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._mu:
            recent = [t for t in self._failures.get(key, []) if now - t < self.window]
            recent.append(now)
            self._failures[key] = recent
            if len(recent) >= self.max_failures:
                self._locked_until[key] = now + self.lock_seconds
                self._failures[key] = []

    def record_success(self, key: str) -> None:
        with self._mu:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)

    def reset(self) -> None:
        with self._mu:
            self._failures.clear()
            self._locked_until.clear()


# Separate counters: mistyping the join code must not lock the DM out of the
# chair, and the other way around.
join_attempts = AttemptLimiter()
dm_attempts = AttemptLimiter()
