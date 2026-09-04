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

## Rollback

Stop the SSM launcher with `Ctrl+C` and run the existing SSH forwarding command
against the instance's current public IP. No application or container rollback
is required because both tunnel types terminate at the same EC2 loopback API:
`127.0.0.1:8000`.

Do not remove the current SSH inbound rule, Elastic IP/public networking, or
PEM key during this phase.
