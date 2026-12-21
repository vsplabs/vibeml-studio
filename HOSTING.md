# Hosting VibeML Studio (on-demand backend)

The hosted backend (`python3 -m vibeml_hosted`) does **not** need to run
24/7. Split deployment:

| Piece | Always on? | Cost |
| :--- | :--- | :--- |
| Static site (this repo → GitHub Pages) | Yes | $0 |
| Intake Worker (Cloudflare) | Yes (serverless) | $0 free tier |
| Intake storage (Cloudflare R2) | Yes | $0 free tier (10 GB) |
| Backend (`vibeml_hosted` + worker) | **Only while processing** | $0 idle — your machine, or a short-lived VPS |
| GPU training (JarvisLabs) | Per job | From user credits |

## Live URLs

- Repo: https://github.com/vsplabs/vibeml-studio
  (distinct from `Vibe-ML-Studio`, the full local IDE repo — GitHub treats
  the names as different; both coexist)
- Site: https://vsplabs.github.io/vibeml-studio/

The `gh-pages` branch is generated from `vibeml_hosted/static/` with
`/static/` asset paths rewritten to relative paths. To redeploy:

```bash
git checkout gh-pages
cp ../vibeml_hosted/static/{index.html,app.js,style.css,config.js} . 2>/dev/null || true
# from the vibeml-hosted checkout root:
cp vibeml_hosted/static/index.html vibeml_hosted/static/app.js vibeml_hosted/static/style.css vibeml_hosted/static/config.js .
sed -i 's|/static/|./|g' index.html
git add -A && git commit -m "deploy: refresh Pages site" && git push origin gh-pages
git checkout master
```

## Intake (one-time, your Cloudflare account)

1. Create a free Cloudflare account; create an R2 bucket `vibeml-intake`.
2. Create a Telegram bot via [@BotFather](https://t.me/BotFather); note its
   token and your chat id.
3. Deploy `docs/intake-worker.js` as a Worker bound to the bucket, with
   secrets `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`:

   ```bash
   npx wrangler r2 bucket create vibeml-intake
   npx wrangler secret put TELEGRAM_BOT_TOKEN
   npx wrangler secret put TELEGRAM_CHAT_ID
   npx wrangler deploy docs/intake-worker.js --name vibeml-intake
   ```

4. Put the deployed Worker URL into `vibeml_hosted/static/config.js`
   (`intakeUrl`), redeploy Pages (above). Uploads on the static site then
   land in R2 and ping you on Telegram — backend still asleep.

Spam economics are bounded by design: the Worker accepts only
`.jsonl/.ndjson/.json/.csv/.tsv` ≤10 MB at 5 uploads/minute/IP, and the
bucket has a lifecycle rule (`expire-intake-7d`, applied via API) deleting
`intake/` objects after 7 days — sustained spam therefore can't accumulate
past ~7 days of inflow against the 10 GB free tier, and spam can never
trigger GPU spend (training only starts when you wake the backend).
Optional next layer: Cloudflare Turnstile on the upload button when the
site is promoted publicly.

## Wake the backend when notified

```bash
cd vibeml-hosted            # this repo, local checkout
python3 -m vibeml_hosted    # http://127.0.0.1:8000 (or a short-lived VPS)
# process the queued intake files from R2 (download via the R2 dashboard
# or `wrangler r2 object get`), then stop the server — idle cost stays $0.
```

Training itself is unchanged: pooled JarvisLabs key in the backend's env,
per-job instances, auto-pause. Users are charged credits per job; idle time
since the previous design costs nothing because nothing is running.
