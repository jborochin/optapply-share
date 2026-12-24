# Phone dashboard: setup

The dashboard runs on your PC (`optapply serve`, on 127.0.0.1:8765 only). Your phone reaches it through your own Tailscale network. Nothing is exposed to the internet.

1. Install Tailscale on the PC and the phone, and sign in with the same account.
2. In the Tailscale admin console (login.tailscale.com/admin/dns), enable **MagicDNS** and **HTTPS certificates**.
3. Turn it on from the app: **Settings → Phone access → Turn on** (or on the PC, once: `tailscale serve --bg 8765`). It prints an address like `https://<pc>.<tailnet>.ts.net`. Don't use `tailscale funnel`, which would make it public.
4. Add that address to `.env`: `DASHBOARD_URL=https://<pc>.<tailnet>.ts.net`. This also switches Telegram to quiet mode: one message per run, only when something needs you or a run failed.
5. Start it with `uv run optapply serve`. To have it start at every login, run the commands printed by `uv run optapply autostart`.
6. On the iPhone, open the address in Safari, then Share → **Add to Home Screen**.

Going live (auto-submit) is still only possible by editing `profile/preferences.yaml` on the PC.

The Phone access panel in Settings also shows the address (with a Copy button), turns access off again, and warns if Tailscale Funnel (public internet) was ever enabled; Turn off closes it. The app only ever uses `tailscale serve`.
