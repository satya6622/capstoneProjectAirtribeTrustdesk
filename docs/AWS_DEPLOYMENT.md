# Deploy TrustDesk on AWS

Run the dashboard, API, worker, PostgreSQL and Redis on one Ubuntu 24.04 instance. Use demo mode for a capstone walkthrough. It needs no AI keys and makes no paid model calls. The database and queue use Docker volumes on the instance.

## Choose the instance

- **Predictable monthly cost.** Choose the Lightsail Linux public IPv4 bundle with 1 GB of RAM and 40 GB of disk at **$7 USD/month**. This is the starting size for a low-traffic demo. The 512 MB bundle leaves little room for the database, worker and image builds. If the 1 GB instance runs out of memory during builds or regular use, use the 2 GB bundle at **$12 USD/month**. [Lightsail pricing](https://aws.amazon.com/lightsail/pricing/)
- **Use Free Tier credits if eligible.** Check your balance and expiration in AWS Billing before launching. You can use the same instructions on an eligible Ubuntu EC2 instance such as a `t3.small` with a public IPv4 address and a gp3 root volume if your account offers it. Confirm eligibility and post-credit EC2, disk and IPv4 charges in the launch console. New-account Free Tier benefits expire after up to six months or when credits run out. [EC2 Free Tier](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-free-tier-usage.html)

## Start the demo

1. Launch the instance with your SSH key. Allow inbound TCP 22 from your IP address. Install Docker Engine and the Compose plugin on the instance using Docker's apt repository instructions. Use Compose 2.24.4 or newer. [Install Docker Engine on Ubuntu](https://docs.docker.com/engine/install/ubuntu/)
2. Copy the project source to the instance. From your local project directory, replace `PUBLIC_IP` with the instance address. Add your SSH key with `-i` to the SSH command and use the same key in rsync's SSH transport if needed.

   ```sh
   rsync -a --exclude='.git' --exclude='.env*' --exclude='.venv' \
     --exclude='.idea' --exclude='node_modules' --exclude='dist' \
     --exclude='__pycache__' --exclude='.pytest_cache' \
     --exclude='docs/TrustDesk_Demo.webm' ./ ubuntu@PUBLIC_IP:~/trustdesk/
   ssh ubuntu@PUBLIC_IP
   ```

3. On the instance, generate fresh credentials once per deployment, build the app, and check the dashboard proxy.

   ```sh
   cd ~/trustdesk
   sh deploy/aws/init-env.sh
   sudo docker compose --env-file .env.aws -f compose.yaml -f compose.aws.yaml up --build -d --wait
   curl -fsS http://127.0.0.1:5173/api/health
   ```

   If startup fails, use `sudo docker compose --env-file .env.aws -f compose.yaml -f compose.aws.yaml logs --tail=50 init api worker` to inspect migration and startup output.

4. From your local computer, open an SSH tunnel and visit [the dashboard](http://127.0.0.1:5173).

   ```sh
   ssh -N -L 5173:127.0.0.1:5173 ubuntu@PUBLIC_IP
   ```

   Read the agent or manager password from `.env.aws` on the instance. Sign in and run triage on a seeded ticket. Seeing a completed result checks the dashboard, API, queue, worker, and database together.

## Share a public HTTPS URL

Use a hostname you control. On Lightsail, attach a static IPv4 address and point the hostname's DNS A record at it. Open inbound TCP ports 80 and 443 in the AWS firewall. Add `TRUSTDESK_DOMAIN=helpdesk.example.com` to `.env.aws` using your actual hostname. Then start the HTTPS profile. Caddy obtains and renews its certificate automatically. Lightsail includes the static IPv4 while it is attached to an instance. [Lightsail billing FAQ](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-frequently-asked-questions-faq-billing-and-account-management.html)

```sh
sudo docker compose --env-file .env.aws -f compose.yaml -f compose.aws.yaml --profile public up -d --wait
curl -fsS https://helpdesk.example.com/api/health
```

## Updates and cleanup

Copy the updated source to the same directory and rerun the Compose startup command with `--build`. Include `--profile public` if you enabled HTTPS. Keep `.env.aws` and the Compose volumes between updates. The initializer runs migrations and refreshes the bundled demo data and policy index when it runs. If you opt into Gemini or OpenRouter later, edit `.env.aws` and rerun startup. The provider bills model and embedding usage separately.

Before deleting the instance, export PostgreSQL with `sudo docker compose --env-file .env.aws -f compose.yaml -f compose.aws.yaml exec -T db pg_dump -U trustdesk -d trustdesk -Fc > trustdesk.dump` and copy the dump off the server if you need the data. A stopped Lightsail instance still incurs charges. Delete it when finished and release any unused static IPv4 address. Check AWS Billing for remaining resources and credit usage. [Lightsail billing FAQ](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-frequently-asked-questions-faq-billing-and-account-management.html)
