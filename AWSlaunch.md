Launch an instance  Info
Amazon EC2 allows you to create virtual machines, or instances, that run on the AWS Cloud. Quickly get started by following the simple steps below.

Name and tags  Info
Name
Panther

Add additional tags
Application and OS Images (Amazon Machine Image)  Info
An AMI contains the operating system, application server, and applications for your instance. If you don't see a suitable AMI below, use the search field or choose Browse more AMIs.

Quick Start
Amazon Linux
macOS
Ubuntu
Windows
Red Hat
SUSE Linux
Debian



Amazon Machine Image (AMI)

Amazon Linux 2023 kernel-6.18 AMI
ami-035827357e3c7e810 (64-bit (x86), uefi-preferred) / ami-00b0a08d4568c22e8 (64-bit (Arm), uefi)
Virtualization: hvm
ENA enabled: true
Root device type: ebs
Description
Amazon Linux 2023 (kernel-6.18) is a modern, general purpose Linux-based OS that will be supported until June 2029. It is optimized for AWS and designed to provide a secure, stable and high-performance execution environment to develop and run your cloud applications.

Amazon Linux 2023 AMI 2023.12.20260803.3 x86_64 HVM kernel-6.18
Architecture

64-bit (x86)
Boot mode
uefi-preferred

AMI ID
ami-035827357e3c7e810
Creation Date
2026-08-03
Username
ec2-user
Verified provider
Instance type  Info | Get advice
Instance type

t3.micro
Free tier eligible
Family: t3
2 vCPU
1 GiB Memory
Current generation: true
On-Demand Linux base pricing: 0.0112 USD per Hour
On-Demand SUSE base pricing: 0.0112 USD per Hour
On-Demand Windows base pricing: 0.0204 USD per Hour
On-Demand Ubuntu Pro base pricing: 0.0147 USD per Hour
On-Demand RHEL base pricing: 0.04 USD per Hour
All generations

Compare instance types
Additional costs apply for AMIs with pre-installed software
Key pair (login)  Info
You can use a key pair to securely connect to your instance. Ensure that you have access to the selected key pair before you launch the instance.
Key pair name - required 



Create new key pair
Network settings  Info
Edit
Network
 Info
vpc-02e974c89af45fdfd

Subnet
 Info
No preference (Default subnet in any availability zone)

Auto-assign public IP
 Info
Enable

Firewall (security groups)
 Info

A security group is a set of firewall rules that control the traffic for your instance. Add rules to allow specific traffic to reach your instance.
Create security group
Select existing security group
We'll create a new security group called 'launch-wizard-1' with the following rules:
Allow SSH traffic from
Helps you connect to your instance

Anywhere
0.0.0.0/0
Allow HTTPS traffic from the internet
To set up an endpoint, for example when creating a web server
Allow HTTP traffic from the internet
To set up an endpoint, for example when creating a web server
Rules with source of 0.0.0.0/0 allow all IP addresses to access your instance. We recommend setting security group rules to allow access from known IP addresses only.

Configure storage  Info
Advanced
1x
8
GiB

gp3
Root volume,
3000 IOPS,
Not encrypted
Add new volume
Click refresh to view backup information
The tags that you assign determine whether the instance will be backed up by any Data Lifecycle Manager policies.

File systems
S3 Files - new
EFS
FSx
None
Advanced details  Info
Summary
Number of instances
 Info
1
Cancel

Launch instance
Preview code


Info

Tutorial

Launch a test instance
Task 1: Launch a test instance
Total steps: 8
Step 1: Name your instance
Step 2: Select an AMI
Step 3: Select an instance type
Step 4: Create a new key pair
Step 5: Edit your security group rules
Step 6: Security group settings
Step 7: Storage
Step 8: Review and launch your instance
Task 2: Post Launch Setup
Total steps: 1
Task 3: Terminate (delete) your instance
Total steps: 2
Dismiss tutorial
