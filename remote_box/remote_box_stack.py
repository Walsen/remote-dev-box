from aws_cdk import (
    CfnOutput,
    Stack,
    Tags,
    aws_ec2 as ec2,
    aws_iam as iam,
    aws_scheduler as scheduler,
)
from constructs import Construct

# ---------------------------------------------------------------------------
# Tunables. Change these if you want a bigger/smaller box.
# ---------------------------------------------------------------------------
# t4g.xlarge: 4 vCPU / 16 GiB RAM, Graviton2 (arm64), burstable, on-demand
# ~$0.1344/hr in us-east-1 (~$98/mo if left running 24/7). Sized up from
# t4g.small (2 GiB RAM) after that ran out of memory mid `dnf update` while
# also running Kiro's remote language servers - and to have enough headroom
# to double as a kirocrew worker alongside interactive dev use.
# Stop the instance when idle (see justfile / auto-stop schedule below) to
# avoid paying the on-demand rate around the clock.
INSTANCE_CLASS = ec2.InstanceClass.BURSTABLE4_GRAVITON
INSTANCE_SIZE = ec2.InstanceSize.XLARGE

ROOT_VOLUME_SIZE_GB = 20  # gp3, cheapest EBS type per GB

# Swap file size. Acts as a safety net against the OOM killer (e.g. `dnf
# update` competing with Kiro's remote language servers for RAM) rather
# than a substitute for right-sizing the instance.
SWAP_SIZE_GB = 2

# Auto-stop schedule: every day at 12:00 in Bolivia time (America/La_Paz,
# fixed UTC-4, no DST - so no seasonal drift to worry about). Purely a
# safety net for forgetting to stop the box yourself; it does not replace
# `just stop`.
AUTO_STOP_SCHEDULE_EXPRESSION = "cron(0 12 * * ? *)"
AUTO_STOP_TIMEZONE = "America/La_Paz"


class RemoteBoxStack(Stack):
    """
    A single low-cost ARM64 (Graviton) EC2 instance meant to be used as a
    remote development box for Kiro:

    - No NAT Gateway / Elastic IP: the instance sits in a public subnet with
      an auto-assigned public IP so it doesn't need a NAT Gateway to reach
      the internet (NAT Gateways cost ~$32/mo just for existing, on top of
      data charges -  not worth it for a single dev box).
    - Primary remote access is via AWS Systems Manager Session Manager,
      which tunnels SSH over IAM-authenticated, TLS-encrypted channels.
      That means the Security Group does not need an inbound SSH rule at
      all: nothing is exposed to the internet.
    - An EC2 Key Pair is still generated (private key stored securely in
      SSM Parameter Store) in case you want file transfer tools or IDE
      remote extensions that expect a private key.
    - Stop the instance whenever you're not using it (see README) to pay
      only for the EBS volume while idle - compute billing stops
      completely.
    """

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # ------------------------------------------------------------------
        # Network: minimal VPC, public subnet only, zero NAT gateways.
        # ------------------------------------------------------------------
        vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=1,
            nat_gateways=0,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="public",
                    subnet_type=ec2.SubnetType.PUBLIC,
                    cidr_mask=24,
                )
            ],
        )

        # ------------------------------------------------------------------
        # Security group: no inbound rules by default. All remote access
        # goes through SSM Session Manager, which doesn't need an open port.
        # Optionally allow SSH from a specific CIDR via context, e.g.:
        #   cdk deploy -c allowedSshCidr=203.0.113.4/32
        # ------------------------------------------------------------------
        security_group = ec2.SecurityGroup(
            self,
            "SecurityGroup",
            vpc=vpc,
            description="RemoteBox dev instance - no open inbound ports by default",
            allow_all_outbound=True,
        )

        allowed_ssh_cidr = self.node.try_get_context("allowedSshCidr")
        if allowed_ssh_cidr:
            security_group.add_ingress_rule(
                ec2.Peer.ipv4(allowed_ssh_cidr),
                ec2.Port.tcp(22),
                "Direct SSH from an explicitly allow-listed CIDR",
            )

        # ------------------------------------------------------------------
        # IAM role: only what's needed for SSM Session Manager to work.
        # ------------------------------------------------------------------
        role = iam.Role(
            self,
            "InstanceRole",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            description="RemoteBox dev instance role - SSM Session Manager access only",
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "AmazonSSMManagedInstanceCore"
                )
            ],
        )

        # ------------------------------------------------------------------
        # Key pair for SSH (private key auto-stored in SSM Parameter Store
        # at /ec2/keypair/{key_pair_id}). Useful for scp/rsync or IDE remote
        # extensions that want a private key even when tunneling over SSM.
        # ------------------------------------------------------------------
        key_pair = ec2.KeyPair(
            self,
            "KeyPair",
            type=ec2.KeyPairType.ED25519,
            format=ec2.KeyPairFormat.PEM,
        )

        # ------------------------------------------------------------------
        # UserData: provision a swap file on first boot. Idempotent (checks
        # for /swapfile before creating it) so it's safe across reboots and
        # doesn't fight with anything set up manually on a running box.
        # ------------------------------------------------------------------
        user_data = ec2.UserData.for_linux()
        user_data.add_commands(
            "if [ ! -f /swapfile ]; then",
            f"  fallocate -l {SWAP_SIZE_GB}G /swapfile",
            "  chmod 600 /swapfile",
            "  mkswap /swapfile",
            "  swapon /swapfile",
            "  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab",
            "  echo 'vm.swappiness=10' > /etc/sysctl.d/99-swappiness.conf",
            "  sysctl vm.swappiness=10",
            "fi",
        )

        # ------------------------------------------------------------------
        # The instance itself: ARM64 (Graviton) Amazon Linux 2023, gp3 root
        # volume, IMDSv2 enforced.
        # ------------------------------------------------------------------
        instance = ec2.Instance(
            self,
            "Instance",
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            instance_type=ec2.InstanceType.of(INSTANCE_CLASS, INSTANCE_SIZE),
            machine_image=ec2.MachineImage.latest_amazon_linux2023(
                cpu_type=ec2.AmazonLinuxCpuType.ARM_64,
            ),
            security_group=security_group,
            role=role,
            key_pair=key_pair,
            require_imdsv2=True,
            associate_public_ip_address=True,
            user_data=user_data,
            # Standard (not "unlimited") burst credits so a spike in usage
            # can never generate surprise CPU-credit charges.
            credit_specification=ec2.CpuCredits.STANDARD,
            block_devices=[
                ec2.BlockDevice(
                    device_name="/dev/xvda",
                    volume=ec2.BlockDeviceVolume.ebs(
                        ROOT_VOLUME_SIZE_GB,
                        volume_type=ec2.EbsDeviceVolumeType.GP3,
                        delete_on_termination=True,
                    ),
                )
            ],
            instance_name="remote-box",
        )

        Tags.of(instance).add("Purpose", "kiro-remote-dev")

        # ------------------------------------------------------------------
        # Auto-stop schedule: EventBridge Scheduler calls the EC2
        # StopInstances API directly via a "universal target" - no Lambda,
        # no custom code to maintain. Scoped IAM role can only stop this
        # one instance.
        # ------------------------------------------------------------------
        scheduler_role = iam.Role(
            self,
            "AutoStopSchedulerRole",
            assumed_by=iam.ServicePrincipal(
                "scheduler.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": self.account},
                },
            ),
            description="Lets EventBridge Scheduler stop the RemoteBox instance on a schedule",
        )
        scheduler_role.add_to_policy(
            iam.PolicyStatement(
                actions=["ec2:StopInstances"],
                resources=[
                    f"arn:{self.partition}:ec2:{self.region}:{self.account}:instance/{instance.instance_id}"
                ],
            )
        )

        scheduler.CfnSchedule(
            self,
            "AutoStopSchedule",
            description="Stop the RemoteBox instance every day at 12:00 Bolivia time",
            schedule_expression=AUTO_STOP_SCHEDULE_EXPRESSION,
            schedule_expression_timezone=AUTO_STOP_TIMEZONE,
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF"
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn="arn:aws:scheduler:::aws-sdk:ec2:stopInstances",
                role_arn=scheduler_role.role_arn,
                input=f'{{"InstanceIds":["{instance.instance_id}"]}}',
            ),
        )

        # ------------------------------------------------------------------
        # Outputs
        # ------------------------------------------------------------------
        CfnOutput(
            self,
            "InstanceId",
            value=instance.instance_id,
            description="Use with: aws ec2 start-instances / stop-instances --instance-ids <id>",
        )
        CfnOutput(
            self,
            "PublicDnsName",
            value=instance.instance_public_dns_name,
            description="Public DNS name (only resolves while the instance is running)",
        )
        CfnOutput(
            self,
            "SsmStartSessionCommand",
            value=f"aws ssm start-session --target {instance.instance_id}",
            description="Open an interactive shell over SSM (no SSH key or open port needed)",
        )
        CfnOutput(
            self,
            "PrivateKeyParameter",
            value=key_pair.private_key.parameter_name,
            description=(
                "SSM parameter holding the generated private key. Retrieve with: "
                "aws ssm get-parameter --name <value> --with-decryption "
                "--query Parameter.Value --output text > remote-box.pem "
                "&& chmod 400 remote-box.pem"
            ),
        )
