# loraaprs-wardriver

Public repo for the LoRa APRS Wardriver: the phone page and its guide, served at loraaprs.io/wardriver/.

- This repo is public. Only code and user-facing docs belong here. Never commit working notes, handoffs, personal thoughts, secrets, webhooks, private keys or home coordinates. Those stay in chats or private places.
- Before every push, check the change for personal notes, secrets and home coordinates.
- The Cloudflare Worker is `loraaprs-wardriver`, with the route `loraaprs.io/wardriver*`. Do not rename it in `wrangler.jsonc`.
- The rest of loraaprs.io (home, Getting started, Apps, Shop, Community, About) is built from a separate private repo. The shared stylesheet `/assets/style.css` is served from there, and the guide page here carries a copy of the site menu that must be kept in step with it.
- Tests: `node test/parser.test.js`.
