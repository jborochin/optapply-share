# optapply

optapply finds new-grad software jobs, writes a one-page resume tailored to each good match, fills in the application forms and keeps track of where everything stands. You stay in control from your phone. You approve each filled form, answer new questions once, and handle the sites it can't fill.

## How it works

```
SimplifyJobs listings
  → filter    (US only, title words, lookback window)
  → describe  (fetch the job description; Workday stays link-only)
  → score     (Claude Haiku 5.5, 0–100 against your profile + preferences)
  → tailor    (Claude Opus 5.5 rewrites bullets → LaTeX → one-page PDF)
  → apply     (Greenhouse / Lever / Ashby: Playwright fills the form)
  → you       (approve, answer, or apply yourself, from the dashboard or Telegram)
  → tracker   (SQLite: every job, state change and submitted application)
```

1. **Discovery** downloads the SimplifyJobs new-grad listings. It keeps the categories and the lookback window set in `profile/preferences.yaml`, then drops non-US postings and titles that contain excluded words (senior, intern, …).
2. **Scoring** gives each described job a 0–100 score and lists any dealbreakers. A role outside the `roles` in `profile/preferences.yaml` is a dealbreaker (closely related roles in the same field are fine). The scorer is also told your work authorization from `us_citizen` and `requires_sponsorship` in `profile/answers.yaml`: if you need sponsorship, postings that rule it out are dealbreakers, and if those answers are blank, nothing is assumed. Jobs at or above `score_threshold` with no dealbreakers move on to tailoring.
3. **Tailoring** picks and rewrites bullets from `profile/master.yaml`, then renders and compiles the resume with pdflatex until it fits on one page. If a rewrite claims a technology you never confirmed for that experience, it turns into a Yes/No question. Your answer is saved, so you are only asked once.
4. **Applying** works only on Greenhouse, Lever and Ashby jobs (`ready_auto`). Jobs on other sites become `ready_manual`, and you apply to those yourself with the tailored PDF. For an auto job, optapply opens the form in headless Chromium and fills every field from your answers. It then does one of the following:
   - **Waits for your approval** (dry run mode) with a full-page screenshot of the filled form.
   - **Asks you** about any field it can't answer. Each new wording is asked once and reused after that. If an answer only fits one job, tap **Only this job**.
   - **Hands the job to you** ("apply yourself") when a captcha or bot check appears, or a required field is one it can't read or fill. optapply never tries to get past a captcha.
   - **Lets you finish it prefilled.** For a job handed to you, or one waiting for answers, press **Finish on PC** (**Open on PC** for a captcha). The form opens in a browser window on the PC with every answer optapply has already entered. The fields left for you are outlined, and a banner says what's left. Fill those in and press Submit. If a required field is still empty, that first press is stopped and the banner names the empty fields. Press Submit again to send anyway. optapply watches for the confirmation and records the application.
   - **Gets the verification code** when a site such as Greenhouse emails one after submit. If Gmail is connected (see [Gmail](#gmail)), optapply finds the code in your inbox and finishes the application. If not, or if no code arrives, paste it into the **ENTER CODE** card on the dashboard within about 10 minutes.
5. **Tracking.** Every submit is checked for a confirmation page. Confirmed submits are recorded with the exact answers that were sent. An unconfirmed submit goes to your Inbox as **Check this one**, with a screenshot.

### Add a job yourself

For a job you found somewhere else, press **Add job** on the **Roles** page, paste a link or the job description, and press **Tailor resume**. The job's page shows **Tailoring…** while a background process reads the posting, scores the match (shown, never blocking) and writes the resume. You can leave the page; the job is listed on Roles.

- **LinkedIn is never opened.** Paste the description along with a LinkedIn link; the link is only stored. Workday pages can't be read, so they need the description too. The Finish on PC browser also blocks LinkedIn, so **Apply with LinkedIn** buttons don't work there.
- **Greenhouse, Lever and Ashby links** have their form filled in the background where optapply can. Press **Finish on PC** to open it, fill what's left and submit. Questions it can't answer are left blank rather than sent to your Inbox. If filling fails, the page offers **Try filling again**.
- **Any other site** gets the resume and the link, and you apply there. Mark the status as for any other job.
- **optapply never submits a job you added**, in either apply mode.
- **Duplicates.** A link you already track opens that job and, unless it was already sent, makes it yours: no run applies to it, and one queued to auto-apply leaves the queue. A copy found by a run (same link, or same company and title in any location) is filtered out. Differently worded titles aren't recognised as copies, and a same-titled role in another city is treated as one. While a run is working, tailoring a tracked job it may be working on waits until the run finishes; the job is yours meanwhile.
- If tailoring fails, or the link can't be read, the job's page offers a retry with a box for the description.

### Apply modes

`apply_mode` in `profile/preferences.yaml` is the only switch. The phone, the dashboard and Telegram cannot change it.

| Mode | What happens |
|---|---|
| `dry_run` (default) | Fills each form and waits for you to tap **Submit** on the approval screen. |
| `live` | Submits clean forms by itself. Anything with a gap, a new sensitive question or a challenge still comes to you. |

Both modes respect `daily_submit_cap` (submissions per local day), `per_company_open_cap` and `apply_pacing_seconds`.

## Setup

Requirements: Windows, Python 3.12, [uv](https://docs.astral.sh/uv/), pdflatex (TinyTeX works; if pdflatex isn't on PATH, set `OPTAPPLY_PDFLATEX`), and either a Claude subscription with [Claude Code](https://claude.com/claude-code) signed in, or an Anthropic API key (see [Model backend](#model-backend)).

```powershell
uv sync                                  # install dependencies
uv run optapply setup-browser            # download Chromium for form filling (once)
uv run optapply check-profile            # validate profile/master.yaml
uv run optapply render-baseline          # untailored resume, to compare with resume_source.tex
```

### Make it yours

The profile in this repo belongs to a made-up person, Alex Sample. Before a real run:

1. Replace everything in `profile/master.yaml` with your own details, then run `uv run optapply check-profile`.
2. Set your roles and locations in `profile/preferences.yaml`. Leave `apply_mode: dry_run` until you trust the results.
3. Copy `profile/answers.example.yaml` to `profile/answers.yaml` and check every value, including work authorization.
4. Create `.env` with your own keys (see the table below).

`master.yaml` and `preferences.yaml` are tracked by git, so don't push your filled-in versions to a shared repo. Push to a private repo of your own instead. The tests check the sample profile, so many fail once you replace it.

### Files you fill in

| File | What it holds | In git? |
|---|---|---|
| `.env` | `OPTAPPLY_LLM`, `ANTHROPIC_API_KEY` (API backend only), `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `DASHBOARD_URL` | no |
| `profile/master.yaml` | Every experience, project and bullet the tailor can use | private remote only |
| `profile/preferences.yaml` | Roles, filters, score threshold, apply mode and caps | private remote only |
| `profile/answers.yaml` | Form answers: contact info, EEO answers, learned answers (copy `answers.example.yaml`) | no |
| `profile/tech_answers.yaml` | Your Yes/No answers to "did you use X at Y?" | private remote only |

### Model backend

Scoring (Haiku), tailoring (Opus) and drafting free-text answers (Opus) are the only model calls. `OPTAPPLY_LLM` in `.env` decides how they're made:

| `OPTAPPLY_LLM` | How calls are made | Billing |
|---|---|---|
| `claude-code` | Runs `claude -p` once per call: no tools, no saved session, structured JSON output | Your Claude subscription (the account `claude auth status` shows) |
| `api` (default) | Anthropic Python SDK | Per token, through `ANTHROPIC_API_KEY` |

With `claude-code`:
- Sign the CLI in once with `claude login`.
- The API key is removed from the CLI's environment, so calls never fall back to API billing.
- If `claude` isn't on PATH (Task Scheduler jobs often lack `~/.local/bin`), set `OPTAPPLY_CLAUDE` to the full path of `claude.exe`.
- Calls count against your plan's usage limits. When a run hits the limit, scoring and tailoring stop and the run summary says so. The remaining jobs keep their state and continue in the next run, without using up any retry attempts. If that keeps happening, lower `max_tailor_per_run`.

### Telegram

1. Create a bot with @BotFather and put its token in `.env` as `TELEGRAM_BOT_TOKEN`.
2. Send the bot any message, then run `uv run optapply telegram-setup`. Copy the `TELEGRAM_CHAT_ID=…` line it prints into `.env`.

### Gmail

This step is optional. With Gmail connected, optapply reads emailed verification codes for you. The access is read-only (the `gmail.readonly` scope): Google won't let optapply send, delete, label or mark any message.

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and turn on the **Gmail API**.
2. Under **Google Auth Platform**, set up the consent screen as **External** and add your own address under **Test users**.
3. Under **Clients**, create an OAuth client of type **Desktop app**. Download its JSON file and save it as `data/gmail_client_secret.json`.
4. Run `uv run optapply gmail-login` and allow access in the browser window that opens. The token is saved to `data/gmail_token.json`. Both files stay local, because `data/` is gitignored.

While a code is pending, optapply checks the inbox about every 12 seconds. It looks only at mail received since the submit and prefers messages that name the company. The dashboard's **ENTER CODE** card still works as a fallback. To revoke access, delete `data/gmail_token.json`, or remove optapply under **Third-party apps** in your Google account.

While the consent screen is in **Testing**, Google expires the token after 7 days. When that happens, the run log warns that Gmail is unavailable, and you rerun `gmail-login`.

### Google Sheet

This step is optional. With a sheet set up, optapply adds one row to your job-tracker spreadsheet for every application: each one it submits, and each job you mark applied on the dashboard, in Telegram or with `mark`. It fills Company Name, Job Link, Job Title, Date Applied (like `August 31, 2026`), Type of Job (`Internship` if the title says intern, otherwise `Full-Time`), Location and Application Status (`Applied`). Rows are only ever added. optapply never edits or deletes a row, so later status changes are yours to make in the sheet. A job whose link is already in the sheet is skipped.

1. In the same Google Cloud project as Gmail, turn on the **Google Sheets API**.
2. Under **IAM & Admin → Service Accounts**, create a service account. Open it, go to **Keys → Add key → JSON**, and save the file as `data/google_service_account.json`.
3. Open your sheet, press **Share**, and add the service account's email (the `client_email` in that file) as an **Editor**.
4. Put the sheet's ID (the part of its URL between `/d/` and `/edit`) in `profile/preferences.yaml` as `google_sheet_id`. If the tab isn't called `Sheet1`, set `google_sheet_tab` too.
5. Run `uv run optapply sheet-sync --dry-run` to see the rows it would add, then `uv run optapply sheet-sync` to add them.

After that, rows are added at the end of every `run`, `apply` and `solve`, and right after you mark a job applied. If the sheet can't be reached, the run log says so and the rows are added on the next sync. An application is never held up by the sheet.

### Phone dashboard

The full steps are in [docs/dashboard.md](docs/dashboard.md). In short:

1. Install Tailscale on the PC and on the phone.
2. Turn on MagicDNS and HTTPS in the Tailscale admin console.
3. Run `tailscale serve --bg 8765` once.
4. Put the `https://….ts.net` address it prints into `.env` as `DASHBOARD_URL`.
5. Run `uv run optapply serve`, open the address on your phone and choose **Add to Home Screen**.

Setting `DASHBOARD_URL` also puts Telegram in **quiet mode**. Instead of a message per question or form, you get one alert after a run, and only if something needs you, something was submitted or the run failed. Verification codes always get an alert of their own.

## Desktop app

```powershell
uv run optapply desktop-shortcut   # once: puts optapply on the Desktop and in the Start menu
uv run optapply desktop            # or open it from a terminal
```

The app opens in its own window (Edge WebView2). It runs the same pages as the phone dashboard, laid out for a big screen:

- **Overview**: what the agent is doing right now, when it runs next, this week's numbers, everything that needs you, a live feed of what the agents just did, and the pipeline from found to interview. **Run full hunt**, **Scout new roles** and **Apply queued** start a run straight away.
- **Roles** and **Applied**: every role in progress with its score and status, and every application sent.
- **Schedule**: when the agents run. Each schedule has one of three jobs:

  | Job | What it runs |
  |---|---|
  | Full hunt | `run`: find, score, tailor and fill applications |
  | Scout only | `run --dry-run`: find and score new roles only |
  | Apply queued | `apply`: fill applications for roles already tailored |

  Schedules are saved in `data/schedules.json` and registered with Windows Task Scheduler (folder `\optapply\`), so they fire even when the app is closed. The PC has to be on and signed in at that time. A run that comes due while another is still going is skipped, so runs never overlap. If you move the project folder or rebuild `.venv`, press **Re-register with Windows**.
- **Settings**: your preferences, recent runs, and (in the desktop app only) buttons that open `preferences.yaml`, `master.yaml`, `answers.yaml` and the logs folder.

Closing the window doesn't stop a run that is already going. The theme toggle (dark or light) is at the bottom of the sidebar.

## Everyday use

Keep two things running: the Telegram listener and the dashboard.

```powershell
uv run optapply listen      # Telegram commands and button taps
uv run optapply serve       # phone dashboard on 127.0.0.1:8765
```

To start both every time you log in, run `uv run optapply autostart` and paste the two `schtasks` commands it prints. Set run times on the desktop app's **Schedule** page. (`uv run optapply schedule` still prints a single daily 07:00 task, if you'd rather not use the app.)

A run happens on that schedule, from the dashboard (**Settings → Run now**), from Telegram (`/run`), or by hand:

```powershell
uv run optapply run                 # discover → score → tailor → apply
uv run optapply apply               # only the apply step, for queued jobs
uv run optapply apply --job 35      # one job
```

## Command reference

| Command | What it does |
|---|---|
| `run [--dry-run] [--max N] [--notify-done]` | Full pipeline. `--dry-run` scores but doesn't tailor. `--max` caps the number of resumes tailored. |
| `apply [--job ID] [--max N] [--notify-done]` | Fills (and in live mode submits) queued Greenhouse, Lever and Ashby jobs. |
| `solve ID` | Opens a parked job's form, filled, in a visible window on the PC for you to finish and submit. The dashboard's **Finish on PC** / **Open on PC** button runs this. |
| `add-job ID` | Tailors (and on a supported form prefills) a job added by hand. The dashboard's **Add job** form runs this. |
| `listen [--once]` | Telegram poller. Only one can run at a time. |
| `desktop` | Opens the desktop app. |
| `desktop-shortcut` | Puts an optapply shortcut on the Desktop and in the Start menu. |
| `serve [--port 8765]` | Phone dashboard, bound to 127.0.0.1 only. |
| `jobs [--state S] [--limit N]` | Lists tracked jobs, newest first. |
| `mark ID STATUS` | Sets a job's status by hand: `applied`, `skipped`, `interview`, `rejected` or `offer`. |
| `tailor JOB.txt --company C --title T` | Tailors a resume for one job description you pasted into a file. Output goes to `data/manual/…`. |
| `questions` | Lists unanswered technology questions. |
| `check-profile` | Validates `master.yaml`. |
| `render-baseline` | Renders the untailored resume. |
| `setup-browser` | Installs Playwright Chromium. |
| `telegram-setup` | Finds your Telegram chat id. |
| `sheet-sync [--dry-run]` | Adds a Google Sheet row for every application that doesn't have one. `--dry-run` prints the rows instead. |
| `schedule` / `autostart` | Print the Windows Task Scheduler commands. |

Each command runs as `uv run optapply <command>`. `run` and `apply` share a lock, so only one of them runs at a time.

## Telegram commands

| Command | Reply |
|---|---|
| `/today` | What the last run found |
| `/jobs` | Jobs ready to apply to, best first |
| `/linkonly` | Link-only jobs (Workday etc.) to apply to yourself |
| `/job <id>` | Details, the tailored PDF and status buttons |
| `/status` | Counts, last run, open questions |
| `/questions` | Re-sends unanswered technology questions |
| `/run`, `/apply` | Starts a run or an apply pass |
| `/review` | Re-sends form questions and approvals |
| `/mode` | Apply mode and today's submissions |

## The dashboard

- **Inbox**: everything that needs you, most urgent first. This includes:
  - verification codes
  - forms to approve (tap one for the full-screen screenshot, then Submit or Skip)
  - field questions
  - resume tech questions
  - jobs to apply to yourself
  - tailored manual jobs
  - submits to check
- **Jobs**: active jobs by score, plus link-only jobs.
- **Applied**: everything submitted. Each entry shows the answers that were sent and the confirmation screenshot.
- **Settings**: apply mode, today's submission count, last run and last apply, and the **Run now** and **Apply now** buttons.

Tapping a screenshot, **Resume** or **Cover letter** opens it over the page instead of in a new tab. A long page scrolls inside the viewer, with a scroll bar you can drag. Tap the image to zoom in. The resume and cover letter PDFs are shown as images of their pages, drawn on the PC by Chromium the first time and kept until the PDF changes. The open button in the viewer opens the PDF itself. Under the title is the file's full path with **Copy path**; the desktop app also has **Show in folder**, which opens Explorer with that file selected.

The dashboard and Telegram go through the same actions, so they never disagree. If you approve on one, the other shows the job as already handled.

## Job states

```
discovered → filtered_out | described | no_description
described  → scored | below_threshold | score_failed
scored     → ready_auto (Greenhouse/Lever/Ashby) | ready_manual | tailor_failed
ready_auto → awaiting_approval | needs_answers | apply_yourself | submitting
awaiting_approval → approved → submitting → submitted | awaiting_code | submit_failed
you add    → tailoring → apply_yourself (prefilled) | ready_manual | tailor_failed
you set    → applied | skipped | interview | rejected | offer
```

When a listing closes, any job that is still open becomes `closed`. If a run crashes, the next run sweeps its leftovers. A job stuck in `submitting` becomes `submit_failed` so you can check it. A job stuck in `awaiting_code` becomes `apply_yourself`.

## Where things are

```
optapply/
  cli.py          commands
  pipeline.py     discover → filter → describe → score → tailor
  manual.py       jobs you add by hand
  links.py        comparing job links; never requesting LinkedIn
  discovery/      SimplifyJobs feed, filters, descriptions, scoring, preferences
  tailor/         bullet selection and rewriting
  resume/         LaTeX rendering, one-page fitting, pdflatex
  apply/          answers, form resolution, approval gate, browser, ATS adapters, the apply stage
  web/            FastAPI + HTMX app (desktop window and phone dashboard)
  desktop.py      the desktop window (pywebview)
  schedule.py     schedules and their Windows Task Scheduler tasks; scheduled.py is what a task runs
  notify/, bot.py Telegram
  tracker.py      SQLite job store (data/optapply.db)
profile/          your data (see above)
data/jobs/<id>-<company>-<title>/   tailored PDF, plan.json, filled.png, after_submit.png, submitted.png
data/logs/        run, apply, listen and serve logs
tests/            pytest suite; saved form fixtures in tests/fixtures/forms/
```

## Development

```powershell
uv run pytest -q
```

The tests need no network, API key, LaTeX or browser. LLMs, fetchers and pages are injected, and `tests/conftest.py` points the data paths at a temp folder.

While `listen` or `serve` is running, Windows locks `.venv\Scripts\optapply.exe`, so `uv sync` and plain `uv run` fail to replace it. Stop them first, or use `uv run --no-sync …`.

## Ground rules

- Personal data goes only to the Anthropic API (for scoring and tailoring) and to the application sites you apply to.
- `.env` and `profile/answers.yaml` are never committed. `profile/` is pushed only to a private remote.
- No stealth browsing, user-agent spoofing or captcha solving. A blocked form goes to you.
- Live mode can only be turned on by editing `profile/preferences.yaml` on the PC.
