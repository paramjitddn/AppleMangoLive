# PantherGit Cloud Paper startup

Status: GitHub startup and read-only status workflows are implemented; the
private repository, AWS OIDC role, and isolated PantherGit EC2 runtime are
operational.

This development path replaces only the laptop's daily startup role. It does
not change the strategy, the `STREAM_PAPER` engine, broker credentials, report
generation, or the existing Panther fallback.

## Repository separation

Keep the local remotes separated as follows:

```text
origin          -> https://github.com/paramjitddn/pantherGit.git
panther-source  -> https://github.com/paramjitddn/pantherCloud.git
```

Push PantherGit only through `origin`; retain `panther-source` for later
comparison and final merging with Panther.

## Serial EC2 layout

Keep the existing Panther checkout and runtime unchanged:

```text
/home/ec2-user/pantherCloud
container: panther-bot
volumes: panther-data, panther-artifacts
```

Install the development copy separately:

```text
/home/ec2-user/pantherGit
container: panther-git-bot
image: panther-git-bot:dev
volumes: panther-git-data, panther-git-artifacts
```

Both containers bind the same private host port, `127.0.0.1:8000`, so only one
can run at a time. `scripts/activate_panthergit.sh` refuses to stop Panther when
its `/health` response reports an active engine. It stops only an inactive
production container and never removes a container or volume.

Use one EC2-owned broker credential file outside both repositories:

```text
/home/ec2-user/panther-secrets/.env
```

The existing Compose `PANTHER_ENV_FILE` setting passes this file to either
runtime. Never copy this file into Git or GitHub Actions.

## One-time PantherGit deployment to EC2

Use the existing SSM Git-bundle deployment path to create or update
`/home/ec2-user/pantherGit`. EC2 does not need a GitHub token. After the files
are present, build the isolated development image from the PantherGit checkout:

```bash
cd /home/ec2-user/pantherGit/myQuant
docker build -t panther-git-bot:dev .
docker compose -f compose.yaml -f compose.panthergit.yaml config
```

Do not start it while `panther-bot` is running. The GitHub workflow performs
the guarded serial switch when a Cloud Paper start is requested.

## GitHub repository variables

Configure these Actions variables in `paramjitddn/pantherGit`:

```text
PANTHER_AWS_ROLE_ARN       ARN of the PantherGit OIDC role
PANTHER_EC2_INSTANCE_ID   i-0063b5f53f3925bb5
PANTHER_AWS_REGION        ap-south-1
PANTHER_GIT_EC2_DIR       /home/ec2-user/pantherGit/myQuant
PANTHER_EC2_ENV_FILE      /home/ec2-user/panther-secrets/.env
```

These are identifiers and paths, not secrets. Do not add AWS access keys or
broker credentials to GitHub.

## AWS OIDC role

If the account does not already have the GitHub OIDC provider, create it for:

```text
Provider: token.actions.githubusercontent.com
Audience: sts.amazonaws.com
```

Create a role such as `PantherGitHubCloudPaperRole` using:

- `infrastructure/panther-github-actions-trust-policy.json`
- `infrastructure/panther-github-actions-permissions.json`

The trust policy uses GitHub's immutable owner/repository IDs and allows only
`paramjitddn/pantherGit` on `main`. The permission policy can start only the
Panther EC2 instance and can send only
`AWS-RunShellScript` to that instance. It cannot stop or terminate EC2 and
cannot open an interactive SSM session.

## Daily GitHub flow

From GitHub Actions, run **Start PantherGit Cloud Paper** and provide:

1. The exact Angel One trading symbol.
2. Paper confirmation.
3. `validation_only=true` for a no-AWS contract check, or `false` for a start.

The workflow:

1. Downloads the Angel One Scrip Master into runner memory.
2. Requires exactly one symbol match.
3. Validates token, exchange, instrument type, expiry, lot size and tick size.
4. Creates `CONTRACT_SNAPSHOT_V1`.
5. Deletes the temporary snapshot file; the complete master was never written.
6. Starts EC2 if required and waits for SSM.
7. Refuses to switch away from an actively trading Panther container.
8. Starts the isolated PantherGit container.
9. Sends only the base64url contract snapshot to EC2.
10. Uses the existing local `/start`, `/health` and `/status` API endpoints.

The full Scrip Master is not committed, cached, uploaded as an artifact, or
sent to EC2.

## Read-only phone status check

After a start workflow succeeds, run **Check PantherGit Status** from the
repository's Actions page. It does not start or stop EC2, change a container,
start or stop the engine, place an order, or download/delete an artifact.

The workflow reports EC2 and Systems Manager state, container health and
restart count, API lifecycle state, Paper profile, symbol, active-trade state,
Paper P&L, cloud run ID, report status, and the latest available engine
heartbeat. During the weekday 09:15-15:10 IST trading window, it also requires
a recent engine heartbeat reporting `feed_entry=True` and
`health_reason=NONE`. Tick-file age remains visible as supporting evidence but
is not a hard gate because the active CSV writer is buffered. A failed status
workflow therefore means the bot was not verified healthy; it does not attempt
a repair.

The status workflow uses the existing OIDC role and a fixed read-only shell
command sent through Systems Manager. No AWS login is required on the phone.

## Returning to Panther during development

Do not switch while PantherGit is actively trading. After its engine is
inactive, stop only the test container and start the existing production
container:

```bash
docker stop --time 120 panther-git-bot
docker start panther-bot
curl -fsS http://127.0.0.1:8000/health
```

This does not delete either version's data or reports.

## Final merge

After the GitHub path completes a full accepted Cloud Paper session, merge the
PantherGit changes into Panther. Then add `pantherCloud/main` to the OIDC trust,
deploy the merged Panther image, and test it before disabling PantherGit. Keep
the PantherGit volumes until the merged Panther version has completed several
successful runs; deletion is a separate manual decision.
