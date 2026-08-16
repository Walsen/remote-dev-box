# RemoteBox

CDK (Python) app that provisions a single low-cost ARM64 EC2 instance to use
as a remote development box for Kiro.

## Instance type

Default: **`t4g.xlarge`** (4 vCPU, 16 GiB RAM, Graviton2/arm64, burstable).

- On-demand price in `us-east-1`: ~$0.1344/hr -> ~$98/mo if left running
  24/7. Since you'll stop it when idle, actual cost tracks however many
  hours it's actually running, plus ~$1.60/mo for the 20 GiB gp3 root
  volume (storage is billed even while stopped, compute is not).
- Why `t4g` over `t3`/`t3a`: same burstable model, but Graviton (arm64) is
  roughly 10-20% cheaper per vCPU/hour than the x86 equivalent, which matches
  the ARM64 requirement anyway.
- Why `xlarge`: started at `t4g.small` (2 GiB RAM), but that ran out of
  memory (OOM-killed a process) running `dnf update` alongside Kiro's remote
  language servers. Sized up to `xlarge` for enough headroom to use this box
  both as an interactive dev box and as a kirocrew worker at the same time.
- If it's still tight, or you want to size back down for a lighter/cheaper
  box, adjust `INSTANCE_SIZE` in `remote_box/remote_box_stack.py`
  (`ec2.InstanceSize.SMALL`/`MEDIUM`/`LARGE`/`XLARGE`) and redeploy.

## What gets created

- A minimal VPC: 1 AZ, 1 public subnet, **no NAT Gateway** (NAT costs ~$32/mo
  just for existing - not worth it for a single box that can sit in a public
  subnet).
- A Security Group with **no inbound rules** by default. Remote access is
  via AWS Systems Manager Session Manager (IAM-authenticated, TLS-encrypted,
  no open ports). Optionally allow direct SSH from one CIDR with:
  `cdk deploy -c allowedSshCidr=YOUR_IP/32`
- An IAM role with just `AmazonSSMManagedInstanceCore` attached.
- An ED25519 EC2 Key Pair (private key generated and stored securely in SSM
  Parameter Store, in case you want SSH/SFTP/IDE remote extensions in
  addition to Session Manager).
- The instance itself: latest Amazon Linux 2023 (arm64), IMDSv2 enforced,
  standard (non-"unlimited") CPU credits, 20 GiB gp3 root volume.
- A 2 GiB swap file (`/swapfile`), provisioned idempotently via UserData on
  first boot, with `vm.swappiness=10` so it's a safety net against the OOM
  killer rather than something the kernel reaches for proactively.

## Prerequisites

This directory uses [devbox](https://www.jetify.com/devbox) + direnv to pin
tool versions (`uv`, Python, the CDK CLI, AWS CLI, the SSM Session Manager
plugin, [`just`](https://github.com/casey/just)). Run `direnv allow` the
first time you `cd` into this folder, or install the tools yourself if
you're not using devbox.

Run `just` (no arguments) to see the list of available tasks - it covers
deploying, starting/stopping the instance, and connecting via SSM, so you
generally won't need to type raw `aws` commands.

Bootstrap your AWS account/region for CDK once, if you haven't already:

```bash
cdk bootstrap
```

## Deploy

```bash
uv sync
just deploy
```

This will create real AWS resources and start incurring charges. Review the
diff CDK prints before confirming.

## Connect

Session Manager (recommended, no key or open port needed):

```bash
just connect
```

Or, to start the instance first if it's stopped and then connect in one go:

```bash
just dev
```

### Plain SSH over Session Manager (for Kiro Remote, scp, sftp, etc.)

This is what Kiro's Remote plugin needs: a normal `Host` alias in
`~/.ssh/config` whose `ProxyCommand` tunnels through SSM instead of opening
a TCP port. No inbound rule, no public IP requirement.

1. One-time: print the config block (fills in the real instance ID, your
   current AWS profile and region) and paste it into `~/.ssh/config`:

   ```bash
   just ssh-config
   ```

2. One-time: retrieve the generated private key:

   ```bash
   just get-key
   ```

3. Connect (from a terminal, or point Kiro Remote at the `remote-box`
   host):

   ```bash
   ssh remote-box
   ```

Notes:
- The instance must be running first (`just start` or `just dev`) - SSM
  can't tunnel to a stopped instance.
- `--profile`/`--region` are baked into the generated `ProxyCommand` so it
  works even when Kiro launches `ssh` outside your devbox/direnv shell.
- Requires the [Session Manager plugin for the AWS CLI](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html)
  to be on `PATH` (devbox already provides it - check `devbox.json`).
- If the instance is ever recreated (e.g. after `just destroy` + `deploy`),
  its instance ID changes - rerun `just ssh-config` and update the `Host`
  block.

## Stop it when you're not using it

Stopping the instance halts compute billing; you only keep paying for the
20 GiB EBS volume (~$1.60/mo) while stopped.

```bash
just stop
just start
just status   # check current state (running/stopped)
```

Or do it from the EC2 console.

### Automatic daily stop

The stack also deploys an **EventBridge Scheduler** rule that stops the
instance every day at **12:00 (noon), Bolivia time** (`America/La_Paz`,
fixed UTC-4, no DST) as a safety net for when you forget. It calls the EC2
`StopInstances` API directly (a "universal target") - no Lambda function
involved, and the IAM role behind it can only stop this one instance.

This is a backstop, not a replacement for `just stop` - if you're still
working past noon Bolivia time, the instance will be stopped out from under
you. Adjust `AUTO_STOP_SCHEDULE_EXPRESSION` / `AUTO_STOP_TIMEZONE` in
`remote_box/remote_box_stack.py` and redeploy if you want a different time
or want to remove it (delete the `AutoStopSchedulerRole` and
`AutoStopSchedule` resources).

## Tear down

```bash
just destroy
```

This deletes the instance, its volume, and the generated key pair (private
key material is removed from SSM Parameter Store too).
