# Putting Nexus on a server

You need a Linux server with Docker, at least 2 GB of memory, and ports 80 and
443 open. These steps use Oracle Cloud's always-free tier, but any server works.
Free offers change, so check the current limits when you sign up.

## 1. Create the server

1. Sign up at <https://www.oracle.com/cloud/free/>. It asks for a card to verify
   you. Pick a home region near you, because it cannot be changed later.
2. **Compute → Instances → Create instance.** Choose the **Ubuntu 24.04** image
   and the **VM.Standard.A1.Flex** shape with 1 OCPU and 6 GB. Download the
   private SSH key it offers.
3. In the instance's **subnet → security list**, add ingress rules for TCP 80
   and 443 from `0.0.0.0/0`. Do not open 8000 or 6379.

## 2. Install Docker

From your laptop:

```bash
ssh -i path/to/key ubuntu@YOUR_SERVER_IP
```

On the server:

```bash
sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git
sudo usermod -aG docker ubuntu
# Oracle's Ubuntu image has its own firewall as well as the security list.
sudo iptables -I INPUT 5 -p tcp -m multiport --dports 80,443 -j ACCEPT
sudo netfilter-persistent save
exit
```

Log in again so the group change counts.

## 3. Get the code and fill in the settings

```bash
git clone https://github.com/dhruvikaabansal/nexus.git && cd nexus
cp .env.example .env && chmod 600 .env
openssl rand -hex 32   # run twice: one for each secret below
nano .env
```

| Setting | Value |
|---|---|
| `GROQ_API_KEY` | your key |
| `NEXUS_API_KEY` | the first random string. You sign in to the dashboard with it |
| `GITHUB_WEBHOOK_SECRET` | the second random string |
| `SITE_ADDRESS` | your domain, or `YOUR-SERVER-IP.sslip.io` with dashes, such as `203-0-113-7.sslip.io` |
| `DEMO_MODE` | `true` for sample data, `false` for real pull requests |
| `GITHUB_TOKEN` | live mode only. A fine-grained token for the one repository |
| `SLACK_BOT_TOKEN`, `SLACK_CHANNEL_ID` | your values, or both empty |

`sslip.io` is a free service that turns an address with an IP inside into that
IP, so you get HTTPS without buying a domain.

## 4. Start it

```bash
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml ps
```

Open `https://SITE_ADDRESS` and sign in with `NEXUS_API_KEY`. The first visit
can take a minute while the certificate is made.

## 5. Connect GitHub (live mode)

Repository → **Settings → Webhooks → Add webhook**

- Payload URL: `https://SITE_ADDRESS/webhook/github`
- Content type: `application/json`
- Secret: the value of `GITHUB_WEBHOOK_SECRET`
- Events: only **Pull requests**

## Later

```bash
git pull && docker compose -f docker-compose.prod.yml up -d --build   # update
docker compose -f docker-compose.prod.yml logs -f nexus-worker        # watch it work
docker compose -f docker-compose.prod.yml down                        # stop, keeps the data
```

## What protects it

- Only Caddy can be reached from outside. Redis has no open port.
- `APP_ENV=production` turns the open demo off: the dashboard needs the key and
  every webhook needs a valid signature, in demo mode too.
- The containers run without root, on a read-only file system.
- There is no limit on login attempts. That is acceptable for a 64-character
  random key and not for one you made up, so use the `openssl` one.
