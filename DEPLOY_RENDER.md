# Running the bot on Render (free, no card)

Render's free plan has two catches, both handled:

| Catch | Fix |
|---|---|
| Falls asleep after 15 minutes without web visits | A free pinger (UptimeRobot) visits it every 5 minutes |
| Forgets every file on restart (database, photos) | The bot keeps its database in a private Telegram channel and restores it on startup; photos are fetched back from Telegram |

## 1. Create the backup channel (Telegram, 2 minutes)
1. Telegram → **New Channel** → name it e.g. `Bot backup` → **Private** → skip adding members.
2. Open the channel → **Administrators** → **Add Admin** → search for your bot → keep "Post / Edit / Delete messages" on → **Save**.
3. Start the bot on your PC (`.\start.bat`). It sends you a message: *"Its ID is -100…"*. Copy that number.

## 2. Move your current data into the channel (once)
1. Add this line to `.env` on your PC: `BACKUP_CHAT_ID=-100…` (the number from step 1).
2. Restart the bot (`.\start.bat`). Within 2 minutes a **📦 Database backup** message appears, pinned, in the channel.
3. **Close the bot on your PC.** From now on only Render runs it - never run start.bat again
   (two copies at once make Telegram reject one of them).

## 3. Put the code on GitHub
The code must be in your GitHub repo `transaction-checker` (make it **Private**: repo → Settings → Danger Zone →
Change visibility). Your `.env` (bot token) is never uploaded.

## 4. Create the service on Render (10-15 minutes)
1. Sign up at https://render.com with your GitHub account.
2. **New + → Web Service** → choose the `transaction-checker` repo → **Connect**.
3. Settings:
   - **Language:** Docker (detected automatically)
   - **Instance type:** **Free**
4. **Environment Variables → Add from .env**: paste the contents of your PC's `.env`,
   then **delete** the `WEBAPP_URL`, `WEB_HOST` and `WEB_PORT` lines. Make sure `BACKUP_CHAT_ID` is there.
5. **Deploy Web Service.** The first build takes about 10 minutes.
6. In **Logs** you should see `Restored the database from the backup channel` and `Bot @… is running`.
   Copy your address from the top of the page, e.g. `https://transaction-checker-xxxx.onrender.com`.

## 5. Keep it awake (UptimeRobot, free, no card)
1. Sign up at https://uptimerobot.com.
2. **New monitor** → type **HTTP(s)** → URL: your Render address → interval **5 minutes** → **Create**.

## 6. Test
Send `/start` to the bot, send a receipt photo, open the dashboard from the bot's menu button.

## Later
- **Update the bot:** push new code to GitHub - Render rebuilds and restarts it automatically. Data is kept.
- **Logs:** Render → your service → Logs.
- **Don't** delete or unpin the 📦 message in the backup channel, and don't pin anything else there.
- If the bank checks say *"HTTP 403 - blocked"*, the banks are refusing Render's servers (outside Ethiopia):
  owners then confirm payments with the Verify button.
