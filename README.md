# AdGen: product photo + 3–4 words → finished video ads

Upload a product photo, type e.g. `Black Friday 30% off`, get 3 vertical (9:16) video ads with
perfect text, logo, music and voiceover. Rate them 👍/👎 and the next ads follow the brand's taste.

## How it works
1. **AI planner** (Amazon Nova Lite, or Claude) looks at the photo + words + what this brand liked → 3 ad plans
2. **Scene image** (Amazon Nova Canvas) keeps the product pixel-exact and paints a new scene around it
3. **Motion**: free camera push-in made on the server (or real AI motion with Luma Ray2)
4. **ffmpeg** adds headline, subline, logo, music and an **Amazon Polly** voiceover.
   The AI never writes text, so it is always spelled correctly.

## Free mode: everything on AWS credits
Cost per request (3 ads): about **$0.15**, all from AWS credits. Switch providers in `.env` (see `.env.example`).

### One-time AWS setup (10 min)
1. AWS console → **IAM → Users → Create user** `adgen-app` → *Attach policies directly*:
   `AmazonBedrockFullAccess`, `AmazonPollyReadOnlyAccess` (add `AmazonS3FullAccess` only if you use Luma)
2. Open the user → **Security credentials → Create access key** → "Application running outside AWS"
   → copy both keys into `.env` (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`)
3. AWS console → switch region to **US East (N. Virginia)** → **Amazon Bedrock** → open the
   **Nova Lite** and **Nova Canvas** model pages; if it asks for model access, request it.
4. Never share or commit the access keys.

### Update an existing install
```bash
cd ~ && rm -rf adgen_old && mv adgen adgen_old && unzip -o adgen.zip
cp adgen_old/.env adgen/.env && cp -r adgen_old/data adgen/ 2>/dev/null; cd adgen
nano .env      # add the new lines from .env.example
docker compose up -d --build
```

## Cost guards
- `NUM_VARIANTS=3`: videos per request
- `MAX_JOBS_PER_DAY=20`: hard daily limit
- plus the spending limit in your fal.ai account

## Memory (per brand)
- **Brand notes**: free text the planner always reads ("calm, gold, logo bottom right")
- **Likes**: 👍 or ⬇ download → the planner gets the 5 newest liked plans as examples
- **Dislikes**: 👎 → the 3 newest disliked plans are avoided
- Everything is stored in `data/adgen.db` (SQLite). Back up the `data/` folder.

## Next steps (not built yet)
- Customer logins, so each company sees only its own brand (right now: one shared login, for you)
- Credits + Stripe payments
- Embeddings for "find similar liked ads" once a brand has many ads
- Extra formats: 1:1 and 16:9
