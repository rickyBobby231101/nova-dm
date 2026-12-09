# nova-dm

A tabletop game that runs on your laptop. An LLM is the dungeon master. Players join from a browser.

## Play from your phone

The game listens on **127.0.0.1** only. It is not on your wifi, and it is not on the public internet. Your phone reaches it through Tailscale, which serves HTTPS to your tailnet and nothing else.

On the laptop, after you pull:

```bash
systemctl --user restart nova-dm
```

No new environment variable. Leave `NOVA_DM_BIND` unset. If the unit file sets `Environment=NOVA_DM_BIND=0.0.0.0`, delete that line — that address is the whole LAN — then:

```bash
systemctl --user daemon-reload
systemctl --user restart nova-dm
```

Once, if it is not already serving (this sticks across restarts of the game):

```bash
tailscale serve --bg 5050
```

That publishes `https://<this-machine>.<your-tailnet>.ts.net/` on the tailnet only, and proxies it to `127.0.0.1:5050`. It does not open the LAN. `tailscale serve status` should show port 5050 forwarding to `127.0.0.1:5050`. `tailscale serve reset` turns it off.

Find the join code (and the DM password, which you do not give out):

```bash
journalctl --user -u nova-dm -n 40
```

Both are also in `~/.config/nova-dm/secrets.json`, mode 0600. The join code is the one players type. The DM password is the other one, for `/dm`.

On the phone: Tailscale connected, then open `https://<name>.<tailnet>.ts.net/` in the browser. No port. `tailscale status` prints the name. `tailscale serve` is HTTPS, so the session cookie is marked Secure.

`NOVA_DM_BIND=tailscale` is the other way: bind the machine's 100.x address directly, which the wifi cannot open. It only works when Tailscale is in kernel mode. This laptop's Tailscale is rootless, so inbound traffic arrives through `tailscale serve`, not through a bind. Binding `100.x` here accepts nothing.

Players: [Join-The-Table.md](Join-The-Table.md). The rest of the operating notes: [RUNNING.md](RUNNING.md).
