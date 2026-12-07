# Setup Guide: Clipping Agency Discord Bot

Follow these step-by-step instructions to set up and run your Discord clipping agency bot from scratch—even if you have never hosted a Discord bot or PostgreSQL database before.

---

## Step 1: Prerequisites

- **Python 3.11 or newer** installed on your machine ([python.org/downloads](https://www.python.org/downloads/)).
- A **Discord account** and a Discord server where you have Administrator permissions.
- A free **Supabase** account (for PostgreSQL database hosting).
- A free **Google Cloud** account (for the YouTube Data API v3 key).

---

## Step 2: Create Your Discord Bot Token & IDs

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application**.
2. Give it a name (e.g., `Clipping Agency Bot`) and click **Create**.
3. Open the **Bot** tab on the left:
   - Click **Reset Token** (or **Add Bot**) and copy the token—this is your `DISCORD_TOKEN`. **Keep it secret!**
   - Under **Privileged Gateway Intents**, defaults are sufficient (no privileged message content intent is required since all commands are slash commands and modals).
4. Open the **OAuth2 → URL Generator** tab:
   - Under **Scopes**, check `bot` and `applications.commands`.
   - Under **Bot Permissions**, check:
     - `View Channels`
     - `Send Messages`
     - `Embed Links`
     - `Read Message History`
     - `Manage Roles` (required to grant the configured verification reward role)
   - Copy the generated URL at the bottom, open it in your browser, and invite the bot to your Discord server.
5. Get your Server IDs inside Discord:
   - Open **User Settings → Advanced** and enable **Developer Mode**.
   - **Admin Role ID (`ADMIN_ROLE_ID`):** Open **Server Settings → Roles**, right-click your Admin/Staff role, and click **Copy Role ID**.
   - **Reward Role ID (`REWARD_ROLE_ID`):** Copy the role to grant after a creator verifies a social account. Keep it below the bot's highest role.
   - **Review Channel ID (`REVIEW_CHANNEL_ID`):** Right-click your private staff review channel and click **Copy Channel ID**.
   - *(Optional)* **Guild ID (`GUILD_ID`):** Right-click your server icon and click **Copy Server ID** if you want slash commands to appear instantaneously during testing (global commands can take up to an hour to propagate).

---

## Step 3: Configure Supabase

1. Go to [supabase.com](https://supabase.com/) and create a free account.
2. Click **New Project**, choose an organization, enter a project name (e.g., `clipping-bot`), and create the project.
3. In **Project Settings → API**, copy the Project URL to `SUPABASE_URL` and the `service_role` API key to `SUPABASE_SERVICE_ROLE_KEY`. Keep this key in the bot's server-side `.env`; never put it in client-side code.
4. Open **SQL Editor**, run the contents of [`supabase_schema.sql`](./supabase_schema.sql), and confirm the tables are available: `users`, `campaigns`, `campaign_members`, `social_verifications`, and `submissions`. The script preserves existing account verification rows, adds campaign pricing/brief fields and submission review metadata, and creates restricted RPCs that update account and user verification state together.
   - The bot uses Supabase's REST API with the service role key. `DATABASE_URL` is not needed by the bot; it may be kept for direct database administration.

---

## Step 4: Get a Free YouTube Data API v3 Key

1. Visit the [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project (e.g., `clipping-bot-youtube`).
3. In the search bar at the top, search for **YouTube Data API v3**, select it, and click **Enable**.
4. Go to **APIs & Services → Credentials** in the left menu.
5. Click **+ Create Credentials → API Key**.
6. Copy the generated key—this is your `YOUTUBE_API_KEY`.
   - *(Recommended)* Click **Edit API key** → **API restrictions** → **Restrict key** and select **YouTube Data API v3**.

---

## Step 5: Configure `.env`

1. In the project folder, copy `.env.example` to `.env`:
   - **Windows (PowerShell):**
     ```powershell
     Copy-Item .env.example .env
     ```
   - **macOS / Linux:**
     ```bash
     cp .env.example .env
     ```
2. Open `.env` in any text editor and fill in your values:
   ```env
   DISCORD_TOKEN=your_actual_discord_bot_token
   ADMIN_ROLE_ID=123456789012345678
   REVIEW_CHANNEL_ID=123456789012345678
   REWARD_ROLE_ID=123456789012345678
   GUILD_ID=123456789012345678
   SUPABASE_URL=https://your-project-ref.supabase.co
   SUPABASE_SERVICE_ROLE_KEY=your_supabase_service_role_key
   YOUTUBE_API_KEY=AIzaSy...
   REQUIRE_WHOP_FOR_SUBMISSION=true
   ```
   - `REQUIRE_WHOP_FOR_SUBMISSION`: Defaults to `true` (creators must run `/linkwhop` before `/submit`). Set to `false` to allow submissions with a payout reminder instead.
   - `REWARD_ROLE_ID`: Discord role granted after verification. The bot needs **Manage Roles**, and the reward role must be below its highest role.
   - Supabase stores verification attempts, timestamps, account status, and the user's aggregate verification status in `social_verifications` and `users`.

---

## Step 6: Install Dependencies & Run the Bot

### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python bot.py
```

### macOS / Linux
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python bot.py
```

You should see logs confirming the database schema was initialized, cogs were loaded, slash commands were synced, and the 30-minute view tracker started.

---

## Step 7: Quick Usage Walkthrough

1. **Admin posts the onboarding panel & creates a campaign:**
   - `/panel` (posts the persistent **"Ready to Start Earning?"** button in your `#start-here` channel so creators can connect Whop & socials via popup modals).
   - `/campaign portal` opens the interactive campaign builder. Create campaigns with a two-step modal (title, one-line description, CPM, platforms, Google Drive brief, view cap, and announcement channel), browse Supabase campaigns, and edit or open/close campaigns.
   - `/campaign list` opens campaign showcase cards. Creators can join a campaign, see their linked-account and clip status, and access `/submit`. `/campaign create` supports the same campaign details directly; `/campaign status`, `/campaign open`, `/campaign close`, and `/campaign edit` manage existing records.
2. **Creator links their Whop payout account:**
   - Click **Join & Start Earning → Connect Whop** on the onboarding panel, or run `/linkwhop whop_username:@mywhopname` (check anytime with `/mywhop` or `/myaccounts`).
3. **Creator registers & verifies a social account:**
   - Click **Join & Start Earning → Connect Social** (select TikTok, Instagram, or YouTube and enter `@username`), or run `/register platform:TikTok username:@myhandle`.
   - Put the 4-digit code shown in the bot's reply into your TikTok/YouTube/Instagram bio, then click **Verify Bio**.
   - Check linked accounts and Whop status anytime with `/myaccounts`.
4. **Creator submits a clip:**
   - `/submit` (opens an interactive popup form) or `/submit campaign:SummerLaunch url:https://www.tiktok.com/@myhandle/video/123456789`
   - Campaign platform restrictions and start/end dates are enforced before accepting submissions.
   - Up to **3 submissions per campaign per UTC day** (rejected submissions still occupy their daily slot until `00:00 UTC`).
5. **Admin review & automatic view caps:**
   - New clips appear as **PENDING** in `REVIEW_CHANNEL_ID`. Moderators can accept a clip or reject it with a required reason; the bot updates the card and notifies the clipper.
   - Only approved clips count toward payouts and campaign view caps.
   - Every 30 minutes (and immediately after every submission), the bot checks if `SUM(approved views) >= view_cap` and automatically closes the campaign.
   - If an admin clicks **Reject Video** on a closed campaign and views drop below `view_cap`, the bot automatically reopens the campaign and announces it!
6. **Exporting payouts for Whop (`/payouts`):**
   - Run `/payouts campaign_name:SummerLaunch` (restricted to `ADMIN_ROLE_ID`).
   - The bot replies with a summary of total `APPROVED` views per creator and verified handle, highlights any creators missing a `whop_username`, and attaches a `<campaign>_payouts.csv` file (`discord_id, whop_username, platform, handle, approved_submissions, total_views`).
   - Open the CSV in Excel/Google Sheets, calculate each creator's payout from `total_views` using your campaign's RPM/rate, and send payouts directly to each creator's `whop_username` on Whop.

---

## Running Automated Tests

To verify URL normalization, rate limits, bio verification, and budget closure/reopening locally (uses an in-memory Supabase test double—no external credentials needed):

```bash
pytest -v
```
