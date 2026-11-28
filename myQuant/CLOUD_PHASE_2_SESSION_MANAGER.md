# Cloud resilience phase 2: Session Manager tunnel

This phase replaces the laptop-to-EC2 SSH port-forwarding dependency with AWS
Systems Manager Session Manager. It does not change the bot, Docker container,
API binding, artifact workflow, or trading lifecycle. SSH remains available as
a rollback path until the SSM tunnel passes an end-to-end test.

## Verified starting state (2026-09-04)

- EC2 instance: `i-0063b5f53f3925bb5` in `ap-south-1`
- AWS account: `433673700955`
- EC2 architecture: `x86_64`
- `amazon-ssm-agent` version: `3.3.4624.0`
- Agent service: enabled and active
- Agent can reach AWS Systems Manager over outbound HTTPS
- Blocker: the EC2 instance has no IAM instance profile
- Laptop blocker: AWS CLI and Session Manager plugin are not installed

The public EC2 address is deliberately absent from the launcher. SSM targets
the stable instance ID, so a stop/start public-IP change does not affect it.

## Step 1: grant the EC2 instance permission

In IAM, create an EC2 role named `PantherEC2SSMRole`:

1. Trusted entity type: **AWS service**
2. Use case: **EC2**
3. Permission policy: AWS managed policy **AmazonSSMManagedInstanceCore**

Then open EC2 in `ap-south-1`, select instance
`i-0063b5f53f3925bb5`, and choose **Actions > Security > Modify IAM role**.
Attach `PantherEC2SSMRole`.

This role belongs to the EC2 instance. Do not put broker credentials or a
GitHub token in the role or its policy.

After attaching the role, allow up to five minutes for registration. The agent
is already running; if the instance does not appear as Online, connect through
the retained SSH path and run:

```bash
sudo systemctl restart amazon-ssm-agent
sudo systemctl status amazon-ssm-agent --no-pager
```

## Step 2: authorize the laptop AWS identity

The IAM user or IAM Identity Center permission set used by AWS CLI needs the
policy in
`infrastructure/panther-session-manager-user-policy.json`. It is restricted to
this instance, the AWS port-forwarding session document, and sessions owned by
the calling identity. It also grants the read-only calls used by the launcher.

Prefer IAM Identity Center (`aws configure sso`) over long-lived access keys.
Do not paste AWS secrets into the repository, terminal history, or chat.

## Step 3: install the two laptop prerequisites

Install AWS CLI v2 and the Session Manager plugin from AWS, then open a new
PowerShell window and verify:

```powershell
aws --version
session-manager-plugin
aws sts get-caller-identity --region ap-south-1
```

If using IAM Identity Center, configure and sign in with:

```powershell
aws configure sso
aws sso login --profile YOUR-PROFILE
```

## Step 4: parallel acceptance test

Keep the current SSH tunnel on local port `8000`. Start SSM on local port
`8001`, which proves the new path without interrupting the GUI:

```powershell
Set-Location C:\Users\user\projects\Panther\myQuant
.\scripts\start_ssm_tunnel.ps1 -LocalPort 8001
```

If a named AWS profile is required, add `-Profile YOUR-PROFILE`.

From a second PowerShell window:

```powershell
Invoke-RestMethod http://127.0.0.1:8001/health
Invoke-RestMethod http://127.0.0.1:8001/status
```

Expected: `/health` returns `status: ok`, and `/status` returns the current bot
state. This test does not start a trading session.

## Step 5: cut over the GUI tunnel

Only after the parallel test succeeds:

1. Press `Ctrl+C` in the SSM test window.
2. Close the old SSH tunnel window (or stop only its `ssh -N` process).
3. Start SSM on the GUI's normal local port:

   ```powershell
   .\scripts\start_ssm_tunnel.ps1
   ```

4. Verify `Invoke-RestMethod http://127.0.0.1:8000/health`.
5. Open the Panther GUI and use the existing cloud workflow.

Closing the SSM PowerShell window or pressing `Ctrl+C` ends only the tunnel.
It does not stop the EC2 instance, container, or an active cloud-paper run.

## Step 6: remove public SSH exposure later

Run at least one full cloud-paper session through SSM, including finalization
and report download. Only after that acceptance test should the security-group
inbound SSH (`TCP 22`) rule be removed. No inbound rule is needed for Session
Manager because the SSM Agent initiates the connection over outbound HTTPS.

Retain the PEM key offline. Re-adding a narrowly scoped SSH rule remains the
break-glass rollback while the instance has a public route.

## Administrative shell and deployment verification

The operator policy also permits the default `SSM-SessionManagerRunShell`
document on this one EC2 instance. It does not grant shell access to other
instances or permission to manage other users' sessions.

Start the administrative shell from the laptop:

```powershell
Set-Location C:\Users\user\projects\Panther\myQuant
.\scripts\start_ssm_admin_shell.ps1
```

The remote identity is `ssm-user`. The existing checkout belongs to
`ec2-user`, so repository and Compose checks should run under that account:

```bash
whoami
sudo -u ec2-user -H bash -lc 'cd ~/pantherCloud && git rev-parse HEAD && git status --short'
sudo -u ec2-user -H bash -lc 'cd ~/pantherCloud/myQuant && docker compose ps'
exit
```

An SSM shell has administrator-equivalent capability because `ssm-user` can
use passwordless `sudo` on the instance. Keep the IAM policy restricted to the
Panther instance and use the shell only for maintenance and deployment.

## Deploy without public SSH or EC2 GitHub credentials

Use Session Manager to carry SSH to the instance's loopback port. This still
uses the retained PEM key for host authentication, but it does not use the
instance's public address or require an inbound TCP 22 rule.

In the first PowerShell window, keep this deployment tunnel open:

```powershell
Set-Location C:\Users\user\projects\Panther\myQuant
.\scripts\start_ssm_tunnel.ps1 -Profile panther -RemotePort 22 -LocalPort 2222
```

In a second PowerShell window, transfer an exact Git bundle and fast-forward
the EC2 checkout. Run this only after the local commit has passed its tests:

```powershell
Set-Location C:\Users\user\projects\Panther
$key = "C:\Users\user\Downloads\PantherEC2Key.pem"
$bundle = Join-Path $env:TEMP "panther-deploy.bundle"
$sshOptions = @("-p", "2222", "-i", $key, "-o", "HostKeyAlias=panther-ec2-ssm", "-o", "StrictHostKeyChecking=accept-new")
$remoteHead = (& ssh @sshOptions ec2-user@127.0.0.1 "git -C /home/ec2-user/pantherCloud rev-parse HEAD").Trim()
git bundle create $bundle main "^$remoteHead"
git bundle verify $bundle
scp -P 2222 -i $key -o HostKeyAlias=panther-ec2-ssm -o StrictHostKeyChecking=accept-new $bundle ec2-user@127.0.0.1:/home/ec2-user/panther-deploy.bundle
ssh @sshOptions ec2-user@127.0.0.1 "git -C /home/ec2-user/pantherCloud fetch /home/ec2-user/panther-deploy.bundle main && git -C /home/ec2-user/pantherCloud merge --ff-only FETCH_HEAD && rm -f /home/ec2-user/panther-deploy.bundle"
Remove-Item -LiteralPath $bundle
```

If application/runtime files changed, rebuild and recreate the service through
the same tunnel. Documentation, scripts, policies, and tests alone do not
require a container restart:

```powershell
ssh @sshOptions ec2-user@127.0.0.1 "cd /home/ec2-user/pantherCloud/myQuant && docker build -t panther-bot:latest . && docker compose up -d --force-recreate --no-build && docker compose ps"
```

Press `Ctrl+C` in the first window when deployment verification is complete.

## Automatic EC2 stop at 15:30 IST

The bot's normal lifecycle stop remains the primary shutdown: it stops trading
at the configured 15:10 IST buffer, finalizes the workbook and logs, and
publishes artifacts. The Scheduler is a cost-control backstop that gracefully
stops the EBS-backed EC2 instance at 15:30 IST on weekdays.

The infrastructure definition is
`infrastructure/panther-auto-stop-scheduler.yaml`. Deploy it from an
administrator/root-authorized AWS profile in `ap-south-1`:

```powershell
aws cloudformation deploy `
  --template-file infrastructure/panther-auto-stop-scheduler.yaml `
  --stack-name panther-auto-stop `
  --capabilities CAPABILITY_NAMED_IAM `
  --region ap-south-1 `
  --profile ADMIN_PROFILE
```

The stack creates only the `PantherEc2AutoStopRole` execution role and the
enabled `PantherAutoStopWeekdays` schedule. The role can call only
`ec2:StopInstances` on the configured Panther instance. Do not add this
permission to `panther-operator`.

Keep the 20-minute gap between the bot's 15:10 trading cutoff and the 15:30
instance stop. If a future run shows finalization or transfer still pending at
15:30, move the schedule to 15:35 or 15:40 before relying on it.

EventBridge Scheduler uses a graceful EC2 stop by default. The named Docker
volume on the EBS root disk survives a stop/start, so artifacts not yet
downloaded can be recovered after the next start. The laptop GUI and SSM
tunnel must remain connected for automatic download during the gap.

## Rollback

Stop the SSM launcher with `Ctrl+C` and run the existing SSH forwarding command
against the instance's current public IP. No application or container rollback
is required because both tunnel types terminate at the same EC2 loopback API:
`127.0.0.1:8000`.

Do not remove the current SSH inbound rule, Elastic IP/public networking, or
PEM key during this phase.
