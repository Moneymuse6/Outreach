# Lean job-outreach pipeline

Funded company -> worldwide-remote job -> Hunter contact -> Claude draft -> Gmail send -> follow-ups -> reply alerts.
LinkedIn is intentionally manual: each run emails you a "LinkedIn queue" with a search link and a ready note per contact.

## Setup (~30 min)
1. Fill in `profile.md` (real facts + numbers only; the AI is restricted to this file) and `config.yaml`.
2. Accounts/keys: Anthropic API key, Hunter.io free key, Gmail App Password (needs 2-Step Verification).
3. Create a PRIVATE GitHub repo, push this folder.
4. Repo Settings > Secrets and variables > Actions: add secrets
   ANTHROPIC_API_KEY, HUNTER_API_KEY, GMAIL_ADDRESS, GMAIL_APP_PASSWORD (optional TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID).
5. Actions tab > daily-outreach > Run workflow. It starts in REVIEW mode: drafts are emailed to you, nothing goes to contacts.
6. After ~a week of good drafts: Settings > Variables > add `MODE` = `auto`.

## Local test
pip install -r requirements.txt; export the env vars from .env.example; python pipeline.py

## Notes
- Hunter free tier is ~25 searches/month, so keep `daily_new_leads` low or upgrade later.
- State lives in data/leads.csv (committed back by the workflow). Stop a contact by adding their email to data/suppression.txt.
- Replying "stop" to any email auto-suppresses that address.
- Bounces are not handled yet; check your Gmail for delivery failures weekly.
- Use a dedicated sending domain once you pass ~20 emails/day.
