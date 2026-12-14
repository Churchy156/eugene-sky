# eugene-alerts VM (main alert sender)
Debian 12 VM `eugene-alerts` on the GROKBOTS Hyper-V host. A systemd timer runs `run_alerts.sh` every 10 min:
checker -> email over SMTP (no bot) -> heartbeat to repo variable `ALERT_PRIMARY_HEARTBEAT`.
`.github/workflows/alerts.yml` is the backup: it keeps running the checker, but only POSTs to the bot webhook
when the heartbeat is missing or older than 30 minutes. Settings: `/etc/eugene-alerts/alerts.env` (see example).
Logs: /var/log/eugene-alerts/ (logrotate weekly, 8 kept). State: /var/lib/eugene-alerts/alert_state.json.
Test email: `sudo /opt/eugene-alerts/repo/vm_alerts/run_alerts.sh --test`.
Weekday daily outlook: `eugene-daily.timer` at 6:45 AM PT runs `run_daily.sh` (build + send via the same SMTP). Test: `sudo /opt/eugene-alerts/repo/vm_alerts/run_daily.sh`.

## Optional n8n feed cache (opt-in)
Set EUGENE_N8N_BASE (+ EUGENE_N8N_TOKEN_REF) in /etc/eugene-alerts/alerts.env and alert_check.py / daily_report.py read the BOT-N8N
cached feeds (/webhook/eugene-alert-feeds, /webhook/eugene-daily-feeds) through zip_tools/n8n_feed.py. The n8n copy is turned back into the
exact upstream response shape, so thresholds, filters, dedupe and report text are unchanged. Any problem (n8n unreachable/timeout >10 s, non-200,
source missing, stale:true, older than the max age, or a source the n8n copy cannot reproduce exactly) means a normal direct fetch for that source.
Never routed to n8n (always direct): TripCheck, ESPN, MLB, PHIVOLCS, MAGMA, BPA TODAY.HTM, drive plans. Each run logs which sources came from n8n
('n8n: n8n used N source(s) ...') in run.log / alert_check.log / daily.log. Unset the variables (or EUGENE_N8N_DISABLE=1) to go back to all-direct.
