# Layveo server worker

One always-on process (`gtm server-worker`, see `gtm/server_worker.py`) that, every minute:

- runs the agents' queued jobs (it replaces the GitHub Actions runner while it is online: the gateway then
  hands GitHub no jobs, so both never touch the same client's files);
- sends and reads email for every client whose sending engine is **Layveo** (our own sender), one email per
  mailbox every 9-15 minutes, within each campaign's hours and limits, and only from domains with SPF and
  DMARC records; new mailboxes ramp from 5 a day to their limit over two weeks; at most 75 cold emails per
  domain a day (`GTM_DOMAIN_DAILY_CAP`);
- runs the Deliverability Guardian (bounce and complaint check) for every client once an hour.

## Install (Hetzner, Ubuntu 24.04)

1. Hetzner Cloud console → your Layveo project → **Add server**: Ubuntu 24.04, the smallest shared-vCPU plan
   with 2 vCPU / 4 GB, backups on. Firewall: allow inbound SSH (22) only; outbound stays open (the sender
   uses ports 587 and 993 at Google, Microsoft and other mail providers; Hetzner's block on port 25 and 465
   does not matter).
2. app.layveo.com → **Admin → Server workers** → **Create server token**. Copy the token: it is shown once.
3. Open the server's console in Hetzner (the `>_` button) and run:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/arslanjaved009900/gtm-engine/main/deploy/server/install.sh | sudo bash
   ```

   Paste the token when asked (it does not show on screen).
4. Within a minute **Admin → Server workers** shows the server online.

## Run it, see it, stop it

- Logs: `journalctl -u layveo-worker -f`
- Restart: `sudo systemctl restart layveo-worker`; stop: `sudo systemctl stop layveo-worker` (the running job
  finishes first)
- Updates: a timer pulls `main` every hour and restarts the worker when the code changed
  (`sudo systemctl start layveo-worker-update` to update now).
- New token: create one on Admin → Server workers, run the install command again and paste it, then revoke
  the old one. Revoking a token stops that server at its next call.

Files: code in `/opt/layveo-worker`, lock files in `/var/lib/layveo-worker`, the token in
`/etc/layveo-worker.env` (readable by root and the `layveo` user only). Client data stays in Layveo's
database; the server keeps nothing else between minutes.
