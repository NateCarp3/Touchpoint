# TouchPoint

Automatic birthday wishes, holiday greetings (Thanksgiving, holiday season, New Year) and quarterly check-ins for Medicare clients, by text and email. It runs on free tiers: a free Render web service for the dashboard, a free Neon database, and a free GitHub Actions schedule that wakes the app each morning to send.

Also in this folder:
- `touchpoints.html`: the offline, tap-to-send version (no setup needed).
- `facebook_ad.html` / `facebook_ad_copy.txt`: the "Turning 65" Facebook ad.

## How it works

- **Dashboard** (password protected): upload the HealthSherpa export, see the next 30 days, edit messages, pause clients, see what was sent.
- **Every morning** GitHub Actions wakes the app and calls `/run`, which sends anything due today (or yesterday, if a run was missed). Each message is recorded, so a client never gets the same one twice.
- **Preview mode** is on until you set `DRY_RUN=false`. Nothing goes to clients before then.
- Only names, birthdays, phones and emails are stored. Medicare numbers, medications and notes are dropped on upload.
- Clients who reply STOP stop getting texts.

## Install it on a phone

TouchPoint works as a phone app with no app store needed. Open the Render address in the phone's browser and log in, then:
- **iPhone:** in Safari, tap the Share button, then **Add to Home Screen**.
- **Android:** in Chrome, tap the ⋮ menu, then **Install app** (or **Add to Home screen**).

It opens full screen with its own icon. Each client has **Call**, **Text** and **Email** buttons, and **Ready to send** lists messages due in the next couple of days. Tap **Text** to open the message in the phone's messaging app ready to send, then tap **Mark sent** so the automatic run won't send it again. Client data isn't saved on the phone: every screen loads fresh from the server.

## Install it on a computer

On Windows or Mac, open the Render address in **Chrome** or **Microsoft Edge**, log in, and click **Install app** (on the dashboard, in the top bar, or the install icon at the right end of the address bar). On a Mac in Safari, choose **File > Add to Dock**. TouchPoint then opens in its own window from the Start menu, taskbar or Dock, and updates itself whenever a new version is pushed. To remove it, open the app's ⋯ menu and choose **Uninstall**.

## Setup

### 1. Free database (Neon)
1. Sign up at neon.tech and create a project.
2. Copy the connection string (starts with `postgresql://`).

### 2. Render environment settings
In the Render dashboard, open the **touchpoint** service, then **Environment**, and add:

| Key | Value |
|---|---|
| `APP_PASSWORD` | the dashboard password you'll use |
| `SECRET_KEY` | any long random text |
| `RUN_TOKEN` | another long random text (also goes in GitHub, step 4) |
| `DATABASE_URL` | the Neon connection string |
| `DRY_RUN` | `true` for now |

### 3. Email (Gmail)
1. Turn on 2-Step Verification for the Gmail account, then create an **App password** (Google Account, Security, App passwords).
2. Add to Render: `SMTP_USER` (the Gmail address), `SMTP_PASSWORD` (the app password), `FROM_NAME` (your name). A daily summary goes to `SMTP_USER` (or set `SUMMARY_EMAIL`).

### 4. Daily schedule (GitHub)
In the GitHub repo: **Settings, Secrets and variables, Actions, New repository secret**:
- `APP_URL`: the Render address, e.g. `https://touchpoint-xxxx.onrender.com`
- `RUN_TOKEN`: the same value as in Render

To test it: **Actions, Daily TouchPoint send, Run workflow**.
GitHub pauses schedules in repos with no activity for 60 days. If that happens, click "Enable workflow" on the Actions tab.

### 5. Texting (Twilio) - when ready
1. Create a Twilio account, buy a local number, and complete **A2P 10DLC** registration (Sole Proprietor if there's no EIN). Approval takes days to a couple of weeks.
2. Add to Render: `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_MESSAGING_SERVICE_SID` (or `TWILIO_FROM_NUMBER` as `+1XXXXXXXXXX`).
3. In Twilio, set the number's incoming-message webhook to `https://<your-app>.onrender.com/twilio/sms` (POST) so STOP replies are recorded.

### 6. Go live
Log in, add your name and phone under **Messages & settings**, upload the client CSV, and click **Preview today's messages**. When everything looks right, set `DRY_RUN=false` on Render.

## Run it on your computer

```
pip install -r requirements.txt
set APP_PASSWORD=test
python app.py
```
Then open http://127.0.0.1:5000. Without `DATABASE_URL` it saves to a local `touchpoint.db` file.

Client CSV files are excluded by `.gitignore`. Never commit them.
