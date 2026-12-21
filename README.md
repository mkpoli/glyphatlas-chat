# glyphatlas-chat

Matrix web client (`chat.glyphatlas.org`) and server maintenance scripts (`server/chat-backup`, `server/chat-media-prune`, `server/chat-disk-alert`) for `matrix.glyphatlas.org`.

See [docs/chat-server.md](docs/chat-server.md) for full server architecture, bridges, and bot deployment notes. Companion bot repositories:

- [`mkpoli/fish-bot`](https://github.com/mkpoli/fish-bot) — Big Fat Fish (大肥魚)
- [`mkpoli/ids-bot`](https://github.com/mkpoli/ids-bot) — IDS Workshop rendering bot
- [`mkpoli/matrix-relay-hub`](https://github.com/mkpoli/matrix-relay-hub) — Discord, Telegram, IRC, QQ, and WeCom bridges

## Development

```sh
uv run pytest -q
```
