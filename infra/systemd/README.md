# Scheduled market-data refresh (systemd)

Production market data only updates when something fetches it. These two
files make the server do that by itself, four times a day, using
`backend/scripts/run_ingestion_worker.py`. That script's docstring explains
what one run does and when it alerts.

- `talvrin-ingestion.service` runs one refresh.
- `talvrin-ingestion.timer` starts it at 00:15, 06:15, 12:15 and 18:15 UTC.

## One-time install

Merge and deploy first, so these files and the script exist on the server.
Then SSH in and run:

```sh
sudo cp /var/www/talvrin-backend/app/infra/systemd/talvrin-ingestion.service /etc/systemd/system/
sudo cp /var/www/talvrin-backend/app/infra/systemd/talvrin-ingestion.timer /etc/systemd/system/
sudo systemctl daemon-reload

# One run now, to see it work. It takes a minute or two and prints nothing.
# "failed" here means it found a problem; the log below says what.
sudo systemctl start talvrin-ingestion.service
journalctl -u talvrin-ingestion.service -n 100 --no-pager

# Turn on the schedule (it survives reboots).
sudo systemctl enable --now talvrin-ingestion.timer
systemctl list-timers talvrin-ingestion.timer
```

The unit runs as `lennox` from `/var/www/talvrin-backend/app/backend`,
the same user and paths as `.github/workflows/deploy.yml`. If either
changes, edit the copy in `/etc/systemd/system/` and run
`sudo systemctl daemon-reload`. Deploys don't touch the installed copies,
so a code change to the script needs no reinstall. Only a change to these
two files does.

## Checking on it

```sh
systemctl list-timers talvrin-ingestion.timer        # last and next run
systemctl status talvrin-ingestion.service           # did the last run succeed?
journalctl -u talvrin-ingestion.service --since today
journalctl -u talvrin-ingestion.service | grep PAGE: # every problem it has reported
```

A run ends "failed" (exit code 1) when any source could not be fetched, or
when a watched series (the UK and US 10-year curve points, GBP/USD, each
pilot stock) has had no new value for more than 7 days. Each problem is a
`PAGE:` line in the log. DBnomics (yearly GDP and CPI) is the exception:
it often times out or rate-limits, and a missed fetch changes nothing users
see, so its problems are `WARN:` lines that don't fail the run.

## Alert email

A failed run also emails its `PAGE:` problems, with any `WARN:` lines,
through the SMTP mailbox in `backend/.env` (`SMTP_HOST`, `SMTP_USER`,
`SMTP_PASS`, ...), the same one support emails use. It goes to
`OPS_ALERT_EMAIL` if that is set in `.env`, otherwise to the mailbox itself
(`SMTP_FROM`, else `SMTP_USER`). A clean run sends nothing. A failing run
emails every time, so a source that stays down sends at most four a day.

To check delivery without waiting for a real failure (fetches nothing):

```sh
cd /var/www/talvrin-backend/app/backend
/home/lennox/.local/bin/uv run python -m scripts.run_ingestion_worker --test-alert
```

It prints `Alert email sent to ...`, or `ALERT EMAIL FAILED ...` if the SMTP
settings are wrong. If an email can't be sent, the run still fails as
before and the `PAGE:` lines are still in the journal.

## Turning it off

```sh
sudo systemctl disable --now talvrin-ingestion.timer
```
