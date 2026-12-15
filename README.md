# libsubstack

An alternative front end for Substack. Inspired by [libmedium](https://git.batsense.net/realaravinth/libmedium).

- No JavaScript, no ads, no trackers
- All requests go through the server, the browser never talks to Substack
- Images and podcast audio are proxied too
- Publications, posts, comments, notes, profiles and search
- RSS feeds for publications and profiles
- Themes: auto, light, dark, sepia, black
- Works on mobile
- Cache in memory or in Redis/Valkey

## Run locally

Needs Python 3.11 or newer.

```sh
python -m venv .venv
.venv/bin/pip install -e ".[redis]"
cp config.example.toml config.toml
```

Set `secret_key` under `[media]` in `config.toml`. You can make one with:

```sh
python -c "import secrets; print(secrets.token_hex(32))"
```

Then start it:

```sh
.venv/bin/libsubstack --config config.toml
```

Open http://127.0.0.1:8080.

## Docker / Podman

Create `config.toml` like above first. The file must be readable by the container (`chmod 644 config.toml`).

With Docker:

```sh
docker compose up -d --build
```

With Podman:

```sh
podman compose up -d --build
```

This starts libsubstack and a Valkey cache. The site is on http://127.0.0.1:8080.

### Podman with systemd (Quadlet)

```sh
podman build -t localhost/libsubstack:latest .
mkdir -p ~/.config/libsubstack ~/.config/containers/systemd
cp config.toml ~/.config/libsubstack/config.toml
cp deploy/podman/* ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user start libsubstack
```

## Configuration

All options are in [`config.example.toml`](config.example.toml).
Every option can also be set with an environment variable named `LIBSUBSTACK_<SECTION>_<KEY>`,
for example `LIBSUBSTACK_SERVER_PORT=9000` or `LIBSUBSTACK_CACHE_BACKEND=redis`.

Important ones:

- `media.secret_key`: signs media URLs. If empty, a new one is made on every start and old image links break.
- `server.public_url`: your public URL, used for links in RSS feeds.
- `server.base_path`: set this if you serve the site under a sub path, like `/substack`.
- `cache.backend`: `memory` or `redis`.
- `upstream.proxy`: send all outgoing traffic through a proxy, for example Tor (`socks5://127.0.0.1:9050`).

## Reverse proxy

Examples for nginx, Caddy and systemd are in [`deploy/`](deploy).

## Routes

| Path | Page |
|---|---|
| `/` | Home and search |
| `/search?q=...` | Search posts, notes, publications and people |
| `/pub/<name>` | Publication (`name.substack.com`) |
| `/pub/<name>/p/<slug>` | Post, add `/comments` for comments |
| `/pub/<name>/feed` | Publication RSS |
| `/@<handle>` | Profile, add `/feed` for RSS |
| `/note/<id>` | Note and replies |
| `/r?url=<substack url>` | Redirect a Substack link to this instance |
| `/settings` | Theme, font, images |

You can also paste a Substack link or an `@handle` into the search box.

## Development

```sh
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
```

## Notes

Substack has no public API. This project uses the same internal API as the Substack website, so things can break when Substack changes it.
Paid posts only show the free preview.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
