# Daily Tracker

A cute, phone-friendly daily goal tracker that runs on your LAN. Python 3.8+ only, with no packages to install.

## Run

```
python3 server.py              # port 8080
python3 server.py --port 9000  # another port
```

The console prints the phone URL (for example `http://192.168.1.20:8080`). Open it on your phone. Both devices must be on the same Wi-Fi. In Safari, use Share > Add to Home Screen to open it like an app.

If the phone cannot connect, allow Python through the computer's firewall on that port.

## Use

1. **Today**: one card per goal with Yes, Skip and No. Swipe right for yes, left for no, up for skip. Undo is available.
2. When every goal has an answer, review the list, tap any answer to change it, and press **Save today**. Answers go to disk only at this point.
3. Answers before saving are kept in the browser tab's session storage. Back/forward, switching tabs in the app, or a reload do not lose them.
4. If you open the app again later that day, only goals saved as No or Skip are asked again. A saved Yes is final for that day.
5. **Goals**: add a goal (name and icon). It is asked from today onward. Reorder with the arrows. Retiring a goal stops it from being asked and keeps its history.
6. **Export**: download a CSV with one row per day and one column per goal.
   1. Numeric: 1 = yes, 0 = no, blank = skip or not tracked. Use this for charts.
   2. Text: yes / no / skip.
   3. In Google Sheets: File > Import > Upload. To update an existing sheet, choose "Replace current sheet".

## Data

`data/items.json` holds the goals and `data/entries.json` holds the answers for each day. Writes are atomic. To back up, copy the `data` folder. Use the `TRACKER_DATA=/some/path` environment variable to store data somewhere else.

## Run at boot (Linux, optional)

`~/.config/systemd/user/daily-tracker.service`:

```
[Unit]
Description=Daily Tracker
[Service]
ExecStart=/usr/bin/python3 /path/to/daily-tracker/server.py
Restart=on-failure
[Install]
WantedBy=default.target
```

Then run `systemctl --user enable --now daily-tracker` and `loginctl enable-linger $USER`.

On macOS or Windows, a login item or Task Scheduler entry that runs `python3 server.py` does the same job.

## Notes

The app uses the phone's date, so a day starts at local midnight. There is no login, which is fine on a home network. Do not expose the port to the internet.

## License

CC0 1.0 Universal. See `LICENSE`.
