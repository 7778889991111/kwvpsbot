# Setup — 3 bot identity

1. `CREATOR_BOT_TOKEN` — public bot, sobai use korte parbe (New/My/Delete/Change/Detail VPS).
2. `OWNER_BOT_TOKEN` — shudhu owner/admin-der jonno. Keu add korle group-chanel theke nijei leave kore nebe, admin chara kono reply dey na.
3. Protiti user-er VPS-er nijer bot token — oita user nijer thekei deo diye.

## Deploy (ekbar, Render/Railway-e)

1. Ei folder-ta **public** GitHub repo-te (main branch) upload korun. Kono token repo-te commit korben na.
2. SECRET_KEY banan:
   `python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"`
3. Oi repo theke ekta Docker web service banan ebong env gulo din:
   ```
   MODE=master
   CREATOR_BOT_TOKEN=...
   OWNER_BOT_TOKEN=...
   ADMIN_ID=...
   SECRET_KEY=...
   AGENT_REPO=https://github.com/USER/REPO
   ```
4. Data persist korte disk/volume add kore `DATA_DIR=/data` din.
5. Owner bot-e `/start` din (eta na korle deploy copy/notify pathano jabe na, karon Telegram-e bot age theke chat start na thakle message pathate pare na).

## Jene rakhun

- Owner bot admin chara karo kache reply dey na, ar kono group/channel-e add dile nijei leave kore.
- User notun VPS banale ba file deploy korle, oi file/VPS-er info **automatic owner bot-e** chole ashbe.
- User-er VPS-er terminal, file edit/delete, live control — eigulo owner-er kache nei. Owner shudhu: activity dekha, deploy copy pawa, download (on-request), restart/delete VPS, ban/unban, force-join, admin add/remove korte pare.
- Disk/volume na thakle redeploy/restart-e project muche jete pare.
- Free plan ghumiye jete pare; 24/7-er jonno paid plan lagte pare.
- Telegram theke max 20MB file.
