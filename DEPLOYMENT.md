# Production deployment

This Flask project is configured for Vercel's current zero-configuration Python runtime. The Flask entry point is `app.py`; public assets are mirrored under `public/` so Vercel can serve them from its CDN. Python is pinned to 3.14 to match the verified local runtime.

## Required environment variables

Set these in the Vercel project before deploying:

- `KV_REST_API_URL` and `KV_REST_API_TOKEN`: persistent generation and opt-in visitor counters for the private dashboard.
- `ADMIN_DASHBOARD_TOKEN`: a strong random secret for HTTP Basic Auth. The dashboard username is `admin`.
- `ANALYTICS_UTC_OFFSET_MINUTES`: dashboard day boundary offset; defaults to India Standard Time (`330`).
- `TTS_RATE_LIMIT_PER_MINUTE`: per-client limit for speech generation, previews, and voice-sample endpoints; defaults to `20`.

Optional variables configure experimental voice sample matching. Set `CUSTOM_HF_API_URL` for a dedicated provider or `F5_TTS_SPACE` for an approved Gradio Space with the compatible `/predict` API. A private Space can use `HF_TOKEN` or `HUGGINGFACE_TOKEN`. With no cloning provider configured, Vercel uses available neural voice matching. Local XTTS requires a separate runtime. Speech generation requires outbound network access.

Never commit `.env`, `.env.local`, or production tokens. Use `.env.example` as a list of variable names. If a Redis token was ever pushed to a shared remote, rotate it in Upstash and update the Vercel environment variables.

## Local run

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env.local
# Add your local values to .env.local, then:
python app.py
```

Open `http://127.0.0.1:5000`. The dashboard is at `/admin/dashboard`; authenticate with username `admin` and the local `ADMIN_DASHBOARD_TOKEN`.

## Vercel release

Import the repository in Vercel or link it with the Vercel CLI. First create a Preview deployment and check `/`, `/languages`, `/blog`, a guide, the Hindi, Marathi, and US English pages and their `/samples/*.mp3` files, `/robots.txt`, `/sitemap.xml`, `/healthz`, and the authenticated dashboard. On the Preview, generate and save both MP3 and WAV, open the files on a device, and send a result to the audio editor. Speech generation depends on the deployed host's network and provider response. Promote the verified Preview to Production.

The app enforces request and generated-audio response caps for Vercel's 4.5 MB function payload limit. Large WAV output returns a clear size error; MP3 is the recommended format. Visitor analytics count only browsers that opt in. Without Redis, counts are process-local and reset when the function instance is replaced.

## Search and AdSense

The language directory links to all 104 configured locales. Hindi India, Marathi India and US English have standalone exercises with original and edited scripts, playable audio, and listening checks. The other former locale pages redirect to the full studio with the corresponding locale selected. Only standalone exercises appear as locale URLs in the XML sitemap.

Their main copy is English, so the pages use `lang="en"` and do not claim to be translated `hreflang` versions. Add reviewed native-language copy and a useful locale-specific guide before making another page indexable.

Confirm the publisher ID in `ads.txt` matches the AdSense account. Verify the European regulations message is published for this domain in AdSense **Privacy & messaging** before serving personalized ads to visitors in the EEA, UK, or Switzerland. VoicePro's optional first-party statistics prompt is independent of advertising consent.

The homepage and guide articles include the AdSense tag. The guide and language directories, locale exercises, audio editor, and legal and support pages omit it. If Auto ads are enabled, preview mobile placements in the account and exclude areas near the playback, generation and download controls. After release, verify that the listening comparison and e-learning guides can play their samples before requesting a site review.

## Voice Library regression checks

Run these checks from the repository root with Python dependencies installed. For the browser check, run the local app on port 5000, install Chrome and make playwright-core available to Node. Use a local environment without production counters. The browser check sends short public test phrases to the configured speech provider. It blocks third-party ad and measurement scripts.

```powershell
python -m unittest -q test_app
python test_voice_rules.py
npm install --prefix scratch/browser-tests --no-save playwright-core
$env:NODE_PATH = (Resolve-Path 'scratch/browser-tests/node_modules').Path
node tests/voice_library.cjs http://127.0.0.1:5000
```
