# RemoteBox tasks. Run `just` to list them.
#
# Assumes AWS_PROFILE / AWS_REGION are already set (see .envrc) and that
# `aws`, `aws ssm`, and the Session Manager plugin are on PATH (all provided
# by devbox).

stack_name := "RemoteBoxStack"

# List all available tasks.
default:
    @just --list

# Look up the instance id from the deployed stack's CFN output.
instance-id:
    @aws cloudformation describe-stacks \
        --stack-name {{stack_name}} \
        --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" \
        --output text

# Current power/status state of the instance (e.g. running, stopped).
status:
    #!/usr/bin/env bash
    set -euo pipefail
    id=$(just instance-id)
    aws ec2 describe-instance-status \
        --instance-ids "$id" \
        --include-all-instances \
        --query "InstanceStatuses[0].InstanceState.Name" \
        --output text

# Start the instance and wait until it's running.
start:
    #!/usr/bin/env bash
    set -euo pipefail
    id=$(just instance-id)
    echo "Starting $id..."
    aws ec2 start-instances --instance-ids "$id" > /dev/null
    aws ec2 wait instance-running --instance-ids "$id"
    echo "Running."

# Stop the instance (halts compute billing; EBS volume still billed).
stop:
    #!/usr/bin/env bash
    set -euo pipefail
    id=$(just instance-id)
    echo "Stopping $id..."
    aws ec2 stop-instances --instance-ids "$id" > /dev/null
    aws ec2 wait instance-stopped --instance-ids "$id"
    echo "Stopped."

# Open an interactive shell on the instance via SSM Session Manager.
connect:
    #!/usr/bin/env bash
    set -euo pipefail
    id=$(just instance-id)
    aws ssm start-session --target "$id"

# Start the instance if needed, then connect. Convenience for daily use.
dev:
    #!/usr/bin/env bash
    set -euo pipefail
    state=$(just status)
    if [ "$state" != "running" ]; then
        just start
    fi
    just connect

# Print a ready-to-paste ~/.ssh/config block for connecting via SSM
# tunneling (used by Kiro's Remote plugin, or plain ssh/scp/sftp).
ssh-config:
    #!/usr/bin/env bash
    set -euo pipefail
    id=$(just instance-id)
    region="${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region || echo "us-east-1")}}"
    profile="${AWS_PROFILE:-default}"
    echo ""
    echo "Host remote-box"
    echo "    HostName $id"
    echo "    User ec2-user"
    echo "    IdentityFile ~/.ssh/remote-box.pem"
    echo "    IdentitiesOnly yes"
    echo "    StrictHostKeyChecking no"
    echo "    UserKnownHostsFile /dev/null"
    echo "    ProxyCommand sh -c \"aws ssm start-session --target %h --document-name AWS-StartSSHSession --parameters 'portNumber=%p' --profile $profile --region $region\""

# Retrieve the generated SSH private key from SSM Parameter Store to
# ~/.ssh/remote-box.pem (used by the ProxyCommand SSH setup in the README).
get-key:
    #!/usr/bin/env bash
    set -euo pipefail
    param=$(aws cloudformation describe-stacks \
        --stack-name {{stack_name}} \
        --query "Stacks[0].Outputs[?OutputKey=='PrivateKeyParameter'].OutputValue" \
        --output text)
    aws ssm get-parameter --name "$param" --with-decryption \
        --query Parameter.Value --output text > ~/.ssh/remote-box.pem
    chmod 400 ~/.ssh/remote-box.pem
    echo "Wrote ~/.ssh/remote-box.pem"

# CDK convenience wrappers.
diff:
    uv run cdk diff

deploy:
    uv run cdk deploy

destroy:
    uv run cdk destroy
