# Running the table

Everything is a user service and everything is enabled, so **after a reboot the
game is already up and already on the tailnet**. There is no startup ritual.

## Where it lives

The process listens on **127.0.0.1:5050** unless `NOVA_DM_BIND` is set. The
wifi cannot open it, and neither can the public internet.

| | |
|---|---|
| This laptop | `http://127.0.0.1:5050` |
| Your phone, over the tailnet | `https://<this-machine>.<your-tailnet>.ts.net/` |
| DM screen | add `/dm` |

`NOVA_DM_BIND=0.0.0.0` listens on every interface, including the LAN. Don't set
it. `NOVA_DM_BIND=tailscale` binds this machine's 100.x address and nothing
else, which works when Tailscale is in kernel mode. This laptop's Tailscale is
rootless, so use `tailscale serve` (below) instead of binding 100.x — the
address is not in the kernel, and a bind to it accepts nothing.

The tailnet name never changes. `tailscale status` prints yours; it is
deliberately not written down here, because this repo is public.

## Play from your phone

After pulling, on the laptop:

```bash
systemctl --user restart nova-dm
```

Nothing else, if `tailscale serve` is already forwarding 5050 to
`127.0.0.1:5050`. If the unit sets `NOVA_DM_BIND=0.0.0.0`, remove that line,
`systemctl --user daemon-reload`, and restart. Do not set a bind address to
"make the phone work" — serve does that without opening the LAN.

If serve is not up yet (once; it survives restarts of the game):

```bash
tailscale serve --bg 5050
tailscale serve status
```

The phone, with Tailscale connected, opens `https://<name>.<tailnet>.ts.net/`.
No `:5050`. The proxy is HTTPS, so the session cookie is Secure. `tailscale
serve reset` turns the proxy off.

The join code is printed in the service log, and stored next to the DM
password:

```bash
journalctl --user -u nova-dm -n 40
```

`~/.config/nova-dm/secrets.json` (mode 0600) has both. Give players the join
code only. `/dm` asks for the other one.

## Codes

Printed every time the service starts, and stored in
`~/.config/nova-dm/secrets.json` (mode 0600, outside the repo).

```
systemctl --user status nova-dm    # the banner, including both codes
```

- **Join code** — give to players. Lets them play.
- **DM password** — keep. Lets you run the game: start fights, deal damage,
  award XP. A player who only has the join code cannot do any of it.

To reissue one without disturbing the other, or without logging anyone out:

```python
from engine import auth
auth.rotate("join_code")     # or "dm_password"
```

## The commands you'll actually use

```
systemctl --user status nova-dm      # is it up? what are the codes?
systemctl --user restart nova-dm     # after changing code
systemctl --user stop nova-dm        # done playing
journalctl --user -u nova-dm -f      # watch a turn happen live
```

## Inviting someone

1. `tailscale invite` — or the admin console at
   <https://login.tailscale.com/admin/users>
2. They install Tailscale (phone or desktop) and accept.
3. Send them the tailnet URL (`https://…ts.net/`, from `tailscale serve`) and
   the join code. Not the DM password.

The player-facing walkthrough lives in `Join-The-Table.md`.

Nothing is on the public internet, and nothing is on the LAN, as long as the
process is on 127.0.0.1 and `tailscale serve` is what publishes it. A device
on the tailnet still needs the join code. The DM password is a second door
for the controls on `/dm`.

## Backups

The campaign is the one thing here that cannot be rebuilt. Code can be
rewritten and the SRD re-ingested; a character somebody rolled on their phone,
and the story that happened to it, has no source to restore from.

A snapshot is taken **automatically every time the service starts**, and the
last 20 are kept in `db/backups/`. They are tens of kilobytes.

```
.venv/bin/python -m engine.backup                    # snapshot now
.venv/bin/python -m engine.backup list               # what each one holds
.venv/bin/python -m engine.backup restore <file>     # put one back
```

`list` prints the characters and event count inside each snapshot, because a
backup you cannot identify is one you will not dare restore. `restore` snapshots
the current campaign first -- restoring the wrong file is exactly when you need
the thing you just overwrote.

Players can also export their own sheet from `/characters`, which produces a
portable JSON file that survives the database entirely.

## When something's wrong

**Nobody can connect.** Check the game is actually up — `systemctl --user
status nova-dm`. Then check the tunnel — `tailscale status` should list your
machine and theirs, and `tailscale serve status` should show port 5050
forwarding to `127.0.0.1:5050`.

**A remote player sees nothing but the laptop works.** Their Tailscale toggle is
probably off. Being logged in is not the same as being connected.

**Tests and the live game.** The suite runs against its own throwaway database
(`NOVA_DM_CAMPAIGN_DB`, set in `tests/conftest.py`), so `pytest` is safe to run
while people are playing and cannot touch `db/campaign.sqlite`. It used to
delete it -- that cost a player two characters. `conftest.py` refuses to start
if the redirect ever stops working.

**Turns suddenly take many minutes.** Run `ollama ps`. Only one model stays
resident, so if something left a different one loaded, the first turn pays to
swap it out — `ollama stop <model>` clears it. The startup banner warns about
this too. (This is *not* caused by Nova Cathedral; the two coexist fine.)

**No voice.** Narration is queued to a worker, so the audio arrives roughly
20 seconds *after* the text — that is normal, not a fault. On a phone, nothing
plays until the player taps **TAP TO ENABLE THE DM'S VOICE**; phones block
audio nobody asked for, silently.

## Notes on this machine

Tailscale is installed **rootless** — static binaries in `~/.local/bin`, running
in userspace-networking mode as a user service, because there was no root
available. Two consequences:

- Inbound traffic reaches the game through `tailscale serve`, not through the
  kernel. That is why the forward exists and must stay configured.
- This laptop **cannot reach its own tailnet address**. Testing
  its own `100.x` address from here will always fail; it works only from
  another device. Use `localhost` to test locally.

`~/.local/bin/tailscale` is a wrapper that points the CLI at the rootless
daemon's socket. Without it the CLI reports "not connected" while the tailnet is
perfectly healthy.
