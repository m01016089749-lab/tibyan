# Deploy تبيان bot (free, no card)

1. Create the bot with BotFather, get the token, put it in the vault as a login named "تبيان bot".
2. Create a GitHub repo (public, so Actions minutes are free), push this folder.
3. Repo Settings, Secrets and variables, Actions: add
   - TELEGRAM_BOT_TOKEN
   - GROQ_API_KEY
4. Actions tab, enable workflows. The schedule runs at 00:05, 06:05, 12:05, 18:05 UTC.
   First run by hand with "Run workflow" to see the log.
5. Talk to the bot. Send a voice note. Expect: "استلمت التسجيل" then the note and the .md file.

Caveats to keep in mind
- GitHub disables scheduled workflows after 60 days with no repo activity. A trivial commit once a month prevents it.
- Job gaps: a message that lands between jobs waits for the next one. Telegram keeps updates for 24h.
- Repo is public; secrets are not in it. Keep the Groq key only in repo secrets and the vault.
- The bot writes job files to /tmp inside the runner; nothing persists between jobs, so there is no cache yet.
- Same reason the per-user cap resets with every job: it limits one run, not the whole day. With four jobs a day the real daily ceiling is the Groq quota, and when it is reached the job fails with the "حصلت مشكلة" message. Fix that before opening it to more than a handful of students: keep the counter in the repo and commit it back, or move to a host with a disk.
