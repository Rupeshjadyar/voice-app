# Private usage dashboard

The dashboard is available at `/admin/dashboard`. It uses HTTP Basic Authentication:

- Username: `admin`
- Password: the value of `ADMIN_DASHBOARD_TOKEN`

Set `ADMIN_DASHBOARD_TOKEN` in the hosting provider's environment settings before deploying. Use a randomly generated secret, keep it out of source control, and access the dashboard over HTTPS. If the variable is unset, the route returns 404.

For local PowerShell use, generate a secret with `python -c "import secrets; print(secrets.token_urlsafe(32))"`, then set it in the current session with `$env:ADMIN_DASHBOARD_TOKEN = 'paste-the-generated-value'` before starting the app.

Generation totals use the existing Redis counters when `KV_REST_API_URL` and `KV_REST_API_TOKEN` are configured. Without Redis, the dashboard shows in-process counters that reset when the app restarts.

Visitor counts are private to this dashboard, refresh every 15 seconds, start after this feature is deployed, and only include browsers that opt in through the statistics prompt. “Approx. all-time users” is a compact estimate of unique opted-in browsers; “Users today” is an exact daily count. The seven-day visitor figure sums daily distinct browsers, so a returning browser can be counted on more than one day. The homepage does not display visitor totals. See the site's Privacy and Cookie notices for the identifier and retention details.
