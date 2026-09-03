# Cloud resilience phase 1: persistent artifacts and container health

This phase changes only the EC2 container runtime. Cloud Paper still starts
from the laptop GUI, and the bot still owns its configured session cutoff and
finalization.

## What this phase provides

- Existing `panther-data` remains mounted at `/data`.
- A new named volume, `panther-artifacts`, is mounted at `/exports`.
- Recovery checkpoints are stored at `/data/checkpoints`, never under the
  container system user's unavailable home directory.
- The API remains reachable only through EC2 loopback port `8000`.
- Docker restarts the API container after an unexpected process failure.
- Docker allows up to 120 seconds for graceful Uvicorn shutdown.
- `/health` reports API-process health without treating an idle trading engine
  as unhealthy.

The artifact volume is temporary durable storage. Finalized files remain there
until the laptop downloads them, verifies both file size and SHA-256 checksum,
and acknowledges them. The EC2 copy is deleted only after that acknowledgement.
Tick logs, workbooks, application logs, and detailed performance-metrics CSVs
use this transfer path.

Each cloud-paper start now also creates durable run state under
`/exports/.run-state`. The `/status` response reports the run ID, whether
session finalization completed, artifact totals, pending acknowledgements, and
whether the complete run has reached the laptop. Run acknowledgement is written
before an EC2 artifact is deleted, so a state-write failure retains the file.

## EC2 migration procedure

Perform the migration only while no trading session is running.

1. Confirm that the current container is idle and copy its current artifact
   spool to a dated host backup:

   ```bash
   curl -fsS http://127.0.0.1:8000/status
   mkdir -p /home/ec2-user/panther-migration-backup
   docker cp panther-bot:/exports/. /home/ec2-user/panther-migration-backup/
   ```

2. Pull the approved repository revision and enter the application directory:

   ```bash
   cd /home/ec2-user/pantherCloud
   git pull --ff-only origin main
   cd /home/ec2-user/pantherCloud/myQuant
   ```

3. Confirm that the existing broker credential file is available. By default,
   Compose reads `myQuant/.env`. To retain a differently located file, set
   `PANTHER_ENV_FILE` for the Compose command without copying secrets into Git.

4. Validate Compose support and the rendered configuration:

   ```bash
   docker compose version
   docker compose config
   ```

5. Build the new image under a phase-specific tag while the old container is
   still available:

   ```bash
   export PANTHER_IMAGE=panther-bot:phase1-20260903
   docker compose build
   ```

   This leaves the existing `panther-bot:latest` image available for rollback.

6. Reconfirm that no trading session is running, then replace the old
   manually-created container:

   ```bash
   curl -fsS http://127.0.0.1:8000/status
   docker stop -t 120 panther-bot
   docker rm panther-bot
   docker compose up -d
   ```

7. Restore any retained artifacts into the mounted spool and correct ownership:

   ```bash
   docker cp /home/ec2-user/panther-migration-backup/. panther-bot:/exports/
   docker exec -u 0 panther-bot chown -R panther:panther /exports
   ```

8. Verify the API, health state, mounts, and retained files:

   ```bash
   curl -fsS http://127.0.0.1:8000/health
   docker exec panther-bot printenv MYQUANT_CHECKPOINT_DIR
   docker exec panther-bot test -w /data/checkpoints
   docker inspect panther-bot --format '{{json .Mounts}}'
   docker exec panther-bot find /exports -maxdepth 3 -type f -print
   docker compose ps
   ```

Expected mounts include `panther-data` at `/data` and `panther-artifacts` at
`/exports`. The container should become `healthy` without starting a trading
session.

## Rollback

Keep the old image tag and the host backup until a complete paper session has
finished and all available artifacts have been recovered. If rollback is
required, stop the Compose-managed container and recreate the previous container
with its former command. Do not delete either named volume during rollback.

The new `panther-artifacts` volume can remain unused without affecting the old
runtime. SSH and the current security-group rule are intentionally unchanged in
this phase.
