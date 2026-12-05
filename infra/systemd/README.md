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

Nothing sends a notification yet, so someone has to look. Wiring
`OnFailure=` to an email or Slack alert is the next step.

## Turning it off

```sh
sudo systemctl disable --now talvrin-ingestion.timer
```
