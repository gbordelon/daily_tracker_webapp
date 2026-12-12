# Daily Tracker

A cute, phone-friendly daily goal tracker that runs on your LAN, for one or more people. Each person can also have their days sent automatically to a Google Sheet in their own Drive.

## Run

```
pip install -r requirements.txt   # only needed for Google Sheets sync
python3 server.py                 # port 8080
python3 server.py --port 9000     # another port
```

The core app needs Python 3.8+ and nothing else. `gspread` and `google-auth` are only needed for Google Sheets sync.

The console prints the phone URL (for example `http://192.168.1.20:8080`). Open it on your phone. Both devices must be on the same Wi-Fi. In Safari, use Share > Add to Home Screen to open it like an app.

If the phone cannot connect, allow Python through the computer's firewall on that port.

## Use

1. **People**: on first visit, pick or add a person (name and avatar). The choice is remembered on that phone. Tap the avatar in the top-right corner to switch. Each person has their own prompts, answers and Google Sheet. There is no password, which suits a trusted home network.
2. **Today**: one card per prompt.
   1. A plain yes/no goal has big Yes, Skip and No buttons. Swipe right for yes, left for no, up for skip.
   2. Other prompts show their question on the card. Follow-up questions appear as you answer. Press **Next** when everything shown is answered, or **Skip** to skip the rest.
   3. Undo is available.
3. When every prompt has an answer, review the list, change any answer, and press **Save today**. Answers go to disk only at this point. If a Google Sheet is connected, unsent days are sent right away.
4. Answers before saving are kept in the browser tab's session storage. Back/forward, switching tabs in the app, or a reload do not lose them.
5. Opening the app again later that day asks again only for prompts whose "Ask again" setting calls for it (see below). Earlier answers are filled in.
6. **Prompts**: add a quick yes/no goal, or tap **New prompt with choices or follow-ups**. Reorder with the arrows, and tap the pencil to edit or retire a prompt.
7. **Export**: connect a Google Sheet or download a CSV.

## Prompts

Each prompt is one question asked every day, or a small tree of questions.

### Kinds of question

| Kind | On the card | Answer |
| --- | --- | --- |
| Yes / No | Yes and No buttons | yes or no. Each answer can lead to its own follow-up, and a third follow-up can be asked after either answer. |
| Pick one | A row of choices | one choice. Choices can have a number (for example 1–5) for charts. The number is used only in the data and isn't shown on the card. |
| Pick any | Options to toggle | any number of options. Leaving all untapped means none, and Next works anyway. |
| Checklist | One button per line. Each tap goes from not set to green (yes), to blue (no), and back to not set. | yes or no for each line. Lines can stay blank, and Next works anyway. |
| Group | Several questions on the same card | each question in order |

Follow-ups can themselves be any kind of question. A prompt can go 3 levels deep: the main question, a follow-up, and a follow-up to that.

A yes/no question's follow-ups are **If Yes**, **If No** and **Either way**. "Either way" is asked after Yes or No, after that answer's own follow-up, but not after a Skip.

Example: **Exercise?** If Yes, ask a group of two questions: *What kind?* (pick any: Run, Swim) and *How hard?* (pick one: Easy = 1, Hard = 3). If No, ask *Why not?* (pick one: Tired, Busy).

In the editor, drag the ⠿ handle to reorder choices, options, checklist lines and the questions in a group. **Try it** shows the card exactly as it will appear, without saving anything.

### Settings for each prompt

1. **Ask again later today?**

   | Setting | Asked again the same day when |
   | --- | --- |
   | Until done | the answer was No, or something was skipped. The default for yes/no prompts, and how goals always worked. |
   | If skipped | something was skipped. The default for other kinds. |
   | Once | never, even after a skip |

2. **Allow Skip**: show a Skip button. Turn it off for prompts that must be answered.
3. **Counts toward "all goals met"**: yes/no prompts only. Turn it off for things you want to track but that aren't goals.

### Editing a prompt

Edits apply from today. Answers already saved are never changed or lost:

1. Renaming the prompt, a question or an option keeps its column. Only the header text changes.
2. Adding questions or options adds columns.
3. A removed question or option stops being asked. Its column stays in the CSV and Google Sheet, with its history, after the prompt's current columns.
4. Changing the kind of a follow-up starts a new column for it. The old one is kept as history.
5. Changing the kind of the main question starts a new prompt and retires the old one, because the old answers no longer fit. The editor warns you before saving.

Retiring a prompt (in the editor) stops it being asked and keeps its history. **Bring back** in the Retired list restarts it.

## Google Sheets sync (one-time setup)

The server uses a Google **service account**, which is a robot Google account. Each person shares a Sheet with it. Phone-based Google sign-in is not used because Google does not allow sign-in redirects to LAN addresses such as `192.168.x.x`.

### Server owner, once

1. Open the Google Cloud Console (console.cloud.google.com) and create a project (any name).
2. In **APIs & Services > Library**, enable the **Google Sheets API**. The Drive API is not needed.
3. In **IAM & Admin > Service Accounts**, create a service account. It needs no roles.
4. Open the service account, go to **Keys > Add key > Create new key > JSON**, and download the file.
5. Save the file as `data/service_account.json`. To keep it somewhere else, start the server with `--credentials /path/key.json` or set `GOOGLE_APPLICATION_CREDENTIALS`.
6. Restart the server. The console shows `Google Sheets: on; share sheets with ...@....iam.gserviceaccount.com`.

Keep the key file private. `.gitignore` already excludes it.

### Each person

1. Create a new Google Sheet in your own Drive.
2. Share it with the service account email as **Editor**. The app's Export tab shows the email with a Copy button.
3. Paste the Sheet's link into the Export tab and tap **Connect**.

Your past days are sent right away, and new days are sent every time you save. **Sync now** retries manually, for example after the server was offline.

### What gets written

1. The tracker writes to a tab named **Daily Tracker**. It creates the tab if needed. Other tabs, such as charts or pivot tables, are not touched.
2. Row 1 holds `date` and then the columns for each prompt. Each later row holds one day. Dates are real date cells, so charts work directly.

   | Part of a prompt | Column(s) | Values |
   | --- | --- | --- |
   | Yes / No (the main question or a follow-up) | one | 1 = yes, 0 = no, blank = skip |
   | Pick one | one, plus "(number)" if choices have numbers | the choice's name (and its number), or `skip` |
   | Pick any | one per option | 1 = picked, 0 = not picked, blank = skip |
   | Checklist | one per line | 1 = yes, 0 = no, blank = skip or not set |

   Follow-up columns are named like `Exercise › Details › What kind? › Run`. A follow-up that wasn't asked that day, because of the other answer, is left blank.
3. "Unsent" means any day whose answers differ from what was last sent:
   1. A new day is appended as a new row.
   2. A day already in the sheet (for example a skip that later became a yes) is updated in place. Only the goal cells change, so columns or formulas you add yourself are kept.
4. Columns are matched by an internal id. Renames change only the header, and new questions or options add columns.
5. Connecting a different Sheet sends all days to it again.

### Charts

The first sync to a Sheet adds two tabs:

1. **Charts**:
   1. A line chart, "Goals: % done over the last 7 days", with one line per yes/no prompt. Each point is the share of the last 7 days, among days the goal was tracked, on which it was done. A rolling rate is used because raw yes/no values would plot as overlapping 0/1 steps.
   2. A column chart, "Days with all goals met", with a bar on each day every goal was done.
2. **Chart data**: the numbers behind both charts. The tracker rewrites this tab whenever something changes, so do not edit it. Put your own work in other tabs.

Rules that keep history stable:

1. "All goals met" only counts yes/no prompts set to count toward it that were being tracked on that day. The main question must be Yes; follow-ups don't matter. Adding a goal later never turns an earlier perfect day into a miss.
2. Retiring a goal removes it from later days. If a retired goal is brought back, the days while it was retired still don't count it.
3. A skip counts as not met. Days that were never saved show no bar.
4. When you add a goal, a line for it is added to the line chart. New days appear in both charts automatically.
5. You can move, resize or restyle the charts. A deleted chart is not recreated.

## CSV export

Each download has one row per day and the same columns as the Google Sheet. There are two versions:

1. Numeric: 1 = yes, 0 = no, blank = skip. Pick-one columns hold the choice's name.
2. Text: yes / no / skip instead of 1 / 0 / blank.

To load a CSV into Google Sheets: File > Import > Upload, then "Replace current sheet".

## Data

| File | Contents |
| --- | --- |
| `data/users.json` | People, and the Sheet each one is connected to |
| `data/users/<id>/items.json` | That person's prompts, with their questions and settings |
| `data/users/<id>/entries.json` | That person's answers by day |
| `data/users/<id>/sync.json` | What was last sent to their Sheet |

Writes are atomic. To back up, copy the `data` folder. Use the `TRACKER_DATA=/some/path` environment variable to store data somewhere else.

Upgrading from the single-user version: on first start, existing `data/items.json` and `data/entries.json` move into a profile named "Me". It can be renamed with the pencil icon on the people screen.

Upgrading from versions with plain goals: each goal becomes a yes/no prompt set to "Until done", and saved answers are converted the first time they are read. Columns and history stay the same.

## Tests

```
python3 -m unittest discover -s tests
```

The sync logic is tested against an in-memory fake worksheet, so the tests need no Google account or network.

## Run as a service (Linux with systemd)

`setup.sh` installs the app as a systemd service that runs from a Python virtual environment:

```
sudo ./setup.sh                      # install or update, port 8080
sudo ./setup.sh --port 9000          # another port
sudo ./setup.sh --user alice         # run as this user (default: the user who ran sudo)
sudo ./setup.sh --credentials /path/service_account.json
./setup.sh --dry-run                 # show every step and the unit file; change nothing
sudo ./setup.sh --uninstall          # remove the service; keeps data, logs and .venv
```

What it sets up:

1. **Virtual environment**: `.venv/` in the app folder, with `requirements.txt` installed, owned by the service user.
2. **Start on boot**: the service is enabled for `multi-user.target` and starts after the network is up.
3. **Restart on failure**:
   1. `Restart=always` restarts the app 5 seconds after any crash, error exit or kill.
   2. `StartLimitIntervalSec=0` means systemd never gives up restarting.
   3. Errors while handling a request are logged and do not stop the server.
4. **Hang detection**: the server pings the systemd watchdog only while its `/healthz` endpoint answers. If the server stops answering for 60 seconds, systemd restarts it.
5. **Logs**:
   1. The journal: `journalctl -u daily-tracker -f`.
   2. A log file: `logs/daily-tracker.log`, rotated at 1 MB with 5 files kept. Crashes are logged with a full traceback.
   3. To log every request, add `--verbose` to the `ExecStart` line, or run `python3 server.py --verbose` by hand.
6. **Light sandboxing**: the service cannot gain new privileges, and system folders are read-only to it.

To update the app, run `git pull && sudo ./setup.sh`. Re-running the script is safe.

### Admin page (restart and logs from your browser)

`setup.sh` also installs `daily-tracker-admin.service`, a small HTTPS page at `https://<this-computer>:8081/` (for example `https://192.168.86.32:8081/`). It shows:

1. **Status**: running or not, PID, start time, automatic restarts, and whether the tracker answers its health check. It refreshes every few seconds.
2. **Reload & restart**: one button that runs `systemctl daemon-reload` and then `systemctl restart daily-tracker.service`. The page then waits for a new PID that is running and answering, and says "Restarted ✓ PID old → new". Otherwise it says what's wrong.
3. **Log**: the tracker's journal (`journalctl -u daily-tracker.service`), following live. **More lines** shows more history.

4. **Update from GitHub**: runs `git pull` and then `sudo ./setup.sh`, and shows its progress and output. The page restarts during the update and reconnects by itself. When the update finishes it shows the new version, with a button to reload the page if the page itself changed. The current branch and commit are shown next to the button.

How the update stays safe without a password: the tracker's own user can edit every file in the app folder, so root never runs anything from it. `setup.sh` installs a root-owned updater (`/usr/local/sbin/daily-tracker-update`), run as a one-off systemd unit (`daily-tracker-update.service`):

1. `git pull --ff-only` runs as the tracker's user.
2. As root, the updater fetches the same branch from GitHub into a root-only copy (`/var/lib/daily-tracker`).
3. It refuses to continue unless the checkout is exactly the commit on GitHub. Local commits or a diverged branch stop it.
4. It runs `setup.sh` from that root-only copy, with the options it was installed with. An edited `setup.sh` in the folder is never run as root.

The updater fetches from the checkout's `origin`, with `git@github.com:` addresses turned into `https://github.com/`, so a public repository needs no setup. For a private repository, root needs read access:

1. `--update-url https://<token>@github.com/<owner>/<repo>.git` gives it a read-only token.
2. `--update-trust-local` skips the GitHub check and runs `setup.sh` from the folder. Then anyone who can change files as the tracker's user, including through a bug in the tracker, could get root. Use it only if that is acceptable.

The Update button appears only when the app folder is a git checkout on a branch with an `origin` remote.

There is no password. In its place:

1. **Network**: only devices on private home-network addresses can open the page. To limit it further, use for example `sudo ./setup.sh --admin-allow 192.168.86.0/24`, or a single phone with `--admin-allow 192.168.86.45/32`.
2. **Fixed commands**: the page can run only its two buttons, and nothing typed into it reaches a command line. Its sudo rule (`/etc/sudoers.d/daily-tracker-admin`) allows exactly `systemctl daemon-reload`, `systemctl restart daily-tracker.service` and `systemctl start --no-block daily-tracker-update.service`. Any other command, such as `stop`, another service, the updater run directly, or a shell, is refused.
3. **Other websites**: actions need a request that only the page itself can send, so a website open in your browser can't press the buttons for you.
4. **Pacing**: one action at a time, with a 3-second pause between actions.

Anyone already on your Wi-Fi can open the page, restart the tracker, read its log, and start an update. An update can only install what is on GitHub. That suits a home network. If you need more than that, narrow `--admin-allow`.

**Certificate**: the page uses a self-signed certificate created by `setup.sh` (`tls/`, not committed to git). It follows Apple's rules for TLS certificates: valid for 800 days (Apple allows at most 825) and marked for server use. Without these, Safari on iPhone shows the warning but its "Visit Website" button does nothing. Re-running `setup.sh` replaces the certificate automatically when it:

1. is from an earlier version of this script,
2. expires within 30 days, or
3. doesn't cover the computer's current IP address or `<hostname>.local`.

`sudo ./setup.sh --new-cert` forces a new one.

The browser warns the first time:

1. On iPhone, tap **Show Details**, then **visit this website**, then **Visit Website** in the box that appears.
2. In Chrome, tap **Advanced**, then **Proceed**.

**Opening it by name**: phones find `https://<hostname>.local:8081/` (for example `raspberrypi.local`) only if the computer runs `avahi-daemon` (`sudo apt install avahi-daemon`). A bare hostname without `.local` won't resolve on a phone. The IP address always works. A DHCP reservation in your router keeps that address from changing.

Other options: `--admin-port 8443` uses a different port. `--no-admin` leaves the page out, or removes it. `--uninstall` removes both services and the sudo rule.

Needs Python 3.8+ with the venv module. On Debian, Ubuntu or Raspberry Pi OS, install it with `sudo apt install python3-venv`. If the `ufw` firewall is on, the script prints the command that lets phones connect.

## Notes

The app uses the phone's date, so a day starts at local midnight. There are no passwords, which is fine on a home network. Do not expose the port to the internet.

## License

CC0 1.0 Universal. See `LICENSE`.
