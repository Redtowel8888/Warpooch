# War Dogs • Discord Voice-Channel Switcher & Server Bot

A 100% ToS-compliant **Shared Discord Bot + Windows In-Game Hotkey Client** that lets your squad switch Discord voice channels with global keybinds—including **Hold-to-Talk & Auto-Return** (radio/whisper style) for tactical games like *War Dogs*.

## How It Works (Shared Bot + `/pair`)
1. **One Discord Bot runs for your whole server** (`bot_server.py` / `run_bot.bat`). Nobody ever needs to share the Discord Bot Token.
2. **Each player runs `/pair` in Discord** to receive a private, personal **Pairing Token** (can only move *that* player in *that* server).
3. **Each player connects their PC Hotkey Client** (`app.py` / `run.bat`) with the Bot Server URL and their Pairing Token—then uses Mouse4/Mouse5, F-keys, or combos in-game!

### Slash Commands
- `/pair` — Privately generates (or rotates) your personal Pairing Token and shows the Bot Server URL.
- `/unpair` — Revokes your Pairing Token and disconnects your PC app.
- `/radio_status` — Shows your pairing state, whether your PC app is online, and your current voice channel.
- `/channels` — Lists voice channels the bot can see and checks `Move Members` permissions.

---

## 3-Minute Setup to Test Live on Your Discord Server

### 1. Create & Invite the Discord Bot
1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application** (e.g., `War Dogs Radio`).
2. Go to the **Bot** tab → click **Reset Token** → copy your **Bot Token**.
3. Go to **OAuth2 → URL Generator**:
   - **Scopes:** check **`bot`** AND **`applications.commands`**
   - **Bot Permissions:** check **`Move Members`** and **`View Channels`**
   - Open the generated URL at the bottom and invite the bot to your Discord server.
4. *(Recommended for instant slash commands)* In Discord, enable **User Settings → Advanced → Developer Mode**, right-click your server icon, and click **Copy Server ID**.

### 2. Configure & Start the Bot Server (`run_bot.bat`)
1. Copy `.env.example` to `.env` (or just double-click `run_bot.bat` once and it will create `.env` for you).
2. Open `.env` and set:
   ```env
   DISCORD_BOT_TOKEN=your_bot_token_here
   DEV_GUILD_ID=your_server_id_here
   ```
3. Double-click **`run_bot.bat`** (or run `.venv\Scripts\python.exe bot_server.py`).
   - You should see the bot log in to Discord, sync slash commands, and start listening on `http://0.0.0.0:8765`.
   - You can verify it's alive at `http://127.0.0.1:8765/health`.

### 3. Pair & Test with the PC Hotkey Client (`run.bat`)
1. In your Discord server, type **`/pair`** in any text channel.
2. Copy the **Pairing Token** from the bot's private reply.
3. Double-click **`run.bat`** to open the PC Hotkey Client.
4. Leave **Shared Bot (`/pair`)** selected, keep **Bot Server URL** as `http://127.0.0.1:8765`, paste your **Pairing Token**, and click **Save & Connect**.
5. Join any voice channel in your Discord server, add a keybind (e.g., `Mouse4` on **Hold & Return (Radio)** to your Command channel), and test it live!
6. *(Recommended)* In Discord → **User Settings → Notifications → Sounds**, toggle **OFF** **User Join**, **User Leave**, and **User Moved** so rapid squad radio switching doesn't spam Discord's chime.

---

## Hosting the Bot 24/7 (So Squadmates Can Connect Anytime)

This repo includes ready-to-deploy configs for **Railway**, **Render**, and **Docker / VPS**:

### Option A: Railway (Fastest)
1. Push this folder to a private GitHub repo (`.gitignore` already excludes `.env`, `config.json`, and `pairings.json`).
2. Create a new Railway project → **Deploy from GitHub repo** (it auto-detects `railway.toml` + `Dockerfile`).
3. In Railway **Variables**, add:
   - `DISCORD_BOT_TOKEN` = your Bot Token
   - `DEV_GUILD_ID` = your Discord Server ID *(optional, for instant slash commands)*
   - *(Optional persistent storage)* Attach a Volume mounted at `/data` and set `PAIRINGS_PATH=/data/pairings.json` so players stay paired across redeploys.
4. Enable **Public Networking** (port `8765`) — Railway sets `RAILWAY_PUBLIC_DOMAIN` automatically, so `/pair` will automatically show your `https://...` URL!

### Option B: Render
1. Push this folder to a GitHub repo and create a **Blueprint** or **Web Service** using `render.yaml` / `Dockerfile`.
2. Add `DISCORD_BOT_TOKEN` in Environment Variables (Render sets `RENDER_EXTERNAL_URL` automatically).

### Option C: Any VPS / Docker Host
```bash
docker build -t wardogs-vc-bot .
docker run -d --name wardogs-vc-bot --restart unless-stopped \
  -p 8765:8765 \
  -v wardogs_data:/data \
  -e DISCORD_BOT_TOKEN="your_token" \
  -e PUBLIC_SERVER_URL="https://your-domain.example" \
  -e PAIRINGS_PATH="/data/pairings.json" \
  wardogs-vc-bot
```

---

## Building the Standalone Windows `.exe` for Squadmates

Double-click **`build_exe.bat`** to compile a single-file Windows app:
- Output: **`dist\WarDogsVCSwitcher.exe`**
- Squadmates **do not need Python installed**—just send them `WarDogsVCSwitcher.exe`.
- Settings and keybinds are saved right next to the `.exe` in `config.json` (portable).
- Squadmates simply run `/pair` in Discord, paste the Bot Server URL + their personal Pairing Token, and play!

---

## Running Tests

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

> **Note on Discord voice reconnect delay:** Discord takes ~0.4–0.8s to reconnect WebRTC audio whenever you move voice channels. Listen for the upward radio beep (or watch the mini HUD turn amber) before speaking on Hold-to-Talk. You must already be in *a* voice channel in the server for the bot to move you between channels.
