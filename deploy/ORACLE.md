# Deploy on Oracle Cloud's free tier

This puts the gateway on a public HTTPS address, for $0, on an Oracle Cloud "Always Free" server.
Only Caddy (the HTTPS proxy) is reachable from the internet. Everyone needs an access key to use the
gateway, each key is rate limited, and Grafana, Prometheus and `/metrics` stay private.

Two server options:

| | Ampere A1 (recommended) | E2.1.Micro (fallback) |
|---|---|---|
| Size | up to 2 ARM cores, 12 GB RAM (free limit) | 1/8 core, 1 GB RAM |
| Runs | gateway, HTTPS, local model (Ollama), Prometheus, Grafana | gateway and HTTPS only |
| Catch | often "out of capacity" when you create it | too small for the local model and Grafana |

Oracle halved the free A1 allowance in 2026 to 2 cores and 12 GB in total. Older guides that say 4 cores
and 24 GB are out of date. Check [Oracle's Always Free page](https://docs.oracle.com/en-us/iaas/Content/FreeTier/resourceref.htm)
for the current numbers.

Commands marked **Mac** run in Terminal on your Mac. Commands marked **server** run on the server after
you SSH in. Copy each block whole.

---

## 1. Make an SSH key (Mac, once)

```bash
ssh-keygen -t ed25519 -f ~/.ssh/oracle -N ""
cat ~/.ssh/oracle.pub
```

Copy the line that starts with `ssh-ed25519`. You paste it into Oracle in the next step.

## 2. Create the server (Oracle console)

1. Go to **Compute → Instances → Create instance**.
2. **Image**: click *Change image* and pick **Canonical Ubuntu 24.04**.
3. **Shape**: click *Change shape*.
   - A1: choose **Ampere → VM.Standard.A1.Flex**, then set **2 OCPUs** and **12 GB** memory.
   - Fallback: choose **Specialty and previous generation → VM.Standard.E2.1.Micro**.
   - Make sure the shape shows the **Always Free-eligible** label.
4. **Networking**: keep *Create new virtual cloud network* and *public subnet*, and make sure
   **Assign a public IPv4 address** is on.
5. **Add SSH keys**: choose *Paste public keys* and paste the line from step 1.
6. **Boot volume**: leave the default size (it's inside the free 200 GB).
7. Click **Create**. When it says *Running*, copy the **Public IP address** (for example `140.238.1.2`).

If you get **"Out of capacity"** for A1, Oracle has no free ARM machines in your region right now. Some
regions (Toronto included) have only one availability domain, so there's nothing else to pick. Machines free
up at random times as other people delete theirs. Instead of clicking Create over and over, let your Mac
keep trying (next section). The E2.1.Micro option works in the meantime if you'd rather not wait.

## 2b. If Oracle says out of capacity: let your Mac keep trying

`deploy/oci-retry.sh` asks Oracle for the server every 2-3 minutes (random spacing, and longer waits if
Oracle says "too many requests") until it gets one, then stops and prints the IP. It asks for 1 OCPU / 6 GB,
which finds free capacity more often; once you have the server you can resize it to 2 OCPU / 12 GB
(stop it, then **Edit → Edit shape**), or ask for the full size up front with `OCPUS=2 MEMORY_GB=12`.
It only ever asks for the Always Free size (at most 2 OCPUs, 12 GB, 50 GB disk), and it
refuses to run if you already have an ARM server, so it can't create anything you'd pay for.

Do the console part of step 2 once first, even if it fails: that creates the network (VCN and subnet)
the script reuses. To check, open **Networking → Virtual cloud networks**: you should see one VCN.

**1. Install the OCI command-line tool (Mac):**

```bash
brew install oci-cli
```

**2. Give it an API key (Oracle console, then Mac).** In the console, click your profile picture (top right)
→ **My profile** → **API keys** (under *Resources*; on some accounts it's in *Tokens and keys*) → **Add API
key** → keep **Generate API key pair** → click **Download private key** → **Add**. Oracle then shows a
*Configuration file preview*: click **Copy** and keep that window open.

Back on the Mac:

```bash
mkdir -p ~/.oci
mv "$(ls -t ~/Downloads/*.pem | head -1)" ~/.oci/oci_api_key.pem
nano ~/.oci/config
```

Paste the preview (**Cmd+V**). Change the last line so it reads exactly:

```
key_file=~/.oci/oci_api_key.pem
```

Save with **Ctrl+O, Enter**, quit with **Ctrl+X**. Then lock the files down and check that it works:

```bash
oci setup repair-file-permissions --file ~/.oci/config
oci setup repair-file-permissions --file ~/.oci/oci_api_key.pem
oci iam region-subscription list --output table
```

The last command should print a table with `ca-toronto-1`. If it prints an error instead, the config or key
file is off; redo this step.

**3. Get the script.** In your `llm-gateway` folder (the one you run the eval from):

```bash
git pull
```

**4. Start it.** Plug in the charger and keep the lid open (a closed lid puts the Mac to sleep no matter what;
the screen turning off is fine). Then:

```bash
bash deploy/oci-retry.sh
```

It finds your network, the Ubuntu 24.04 ARM image and your `~/.ssh/oracle.pub` key by itself, and prints a
line for each try. It keeps the Mac awake while it runs. When it gets a server, it shows a notification and
prints:

```
  Public IP: 140.238.1.2

  Log in with:  ssh -i /Users/you/.ssh/oracle ubuntu@140.238.1.2
```

Then carry on with step 3 below. Press **Ctrl+C** to stop it early; run the same command to start again.

If your SSH key is somewhere else, point at the `.pub` file:
`SSH_KEY=~/.ssh/id_ed25519.pub bash deploy/oci-retry.sh`. If it says you have more than one subnet, it
lists them; run it again with the one you want: `SUBNET_ID=<paste one> bash deploy/oci-retry.sh`.

## 3. Open ports 80 and 443 (Oracle console)

1. On the instance page, click the **subnet** link, then the **Default Security List**.
2. Click **Add Ingress Rules** and add two rules, both with *Source CIDR* `0.0.0.0/0` and
   *IP Protocol* TCP:
   - Destination port `80`
   - Destination port `443`

Port 22 (SSH) is already open. Don't open 3000, 8000 or 9090: those stay private.

## 4. Log in (Mac)

Replace the IP with yours:

```bash
ssh -i ~/.ssh/oracle ubuntu@140.238.1.2
```

Type `yes` the first time. Your prompt changes to `ubuntu@...`: you are now on the server.

## 5. Prepare the server (server)

Open the firewall inside Ubuntu too (Oracle's Ubuntu image blocks everything but SSH by default),
add 2 GB of swap so builds don't run out of memory, and install Docker:

```bash
sudo iptables -I INPUT -p tcp -m multiport --dports 80,443 -j ACCEPT
sudo iptables -I INPUT -p udp --dport 443 -j ACCEPT
sudo netfilter-persistent save

sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker ubuntu
exit
```

That last `exit` logs you out so the Docker group takes effect. Log back in with the step 4 command.

## 6. Get the code (server)

The repo is private, so give the server a read-only *deploy key*:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/github -N ""
cat ~/.ssh/github.pub
```

On GitHub, open the repo's **Settings → Deploy keys → Add deploy key**, paste the line, leave
*Allow write access* off, and save. Then, on the server:

```bash
git clone -c core.sshCommand="ssh -i ~/.ssh/github -o StrictHostKeyChecking=accept-new" \
  git@github.com:dhruvvdave/llm-gateway.git
cd llm-gateway
git config core.sshCommand "ssh -i ~/.ssh/github"
```

## 7. Configure (server)

```bash
cp .env.example .env
chmod 600 .env
echo "Your access key: $(openssl rand -hex 24)"
echo "Your address:    $(curl -s https://ifconfig.me | tr . -).sslip.io"
nano .env
```

Fill in `.env` (arrow keys to move; **Ctrl+O, Enter** saves; **Ctrl+X** quits):

```bash
GROQ_API_KEY=<same free keys as on your Mac>
GEMINI_API_KEY=<...>
OPENROUTER_API_KEY=<...>
ROUTING_POLICY=rules

GATEWAY_API_KEYS=<the access key printed above>
DOMAIN=<the address printed above, e.g. 140-238-1-2.sslip.io>
GRAFANA_ADMIN_PASSWORD=<any long password>
```

Replace each `<...>` including the angle brackets, and keep comments off these lines.
`GRAFANA_ADMIN_PASSWORD` is only needed on A1; on the micro box leave it out.

On the **E2.1.Micro** fallback, also add this line, which turns the local model off:

```bash
OLLAMA_BASE_URL=
```

`sslip.io` is a free service that turns `140-238-1-2.sslip.io` into your IP, so Caddy can get a real
HTTPS certificate without you buying a domain.

## 8. Start it (server)

**A1** (everything):

```bash
docker compose -f docker-compose.prod.yml --profile local-model --profile monitoring up -d --build
docker compose -f docker-compose.prod.yml --profile local-model run --rm ollama-pull
```

**E2.1.Micro** (gateway and HTTPS only; the build takes a few minutes on this size):

```bash
docker compose -f docker-compose.prod.yml up -d --build
```

Check that everything is up (all should say `Up` or `healthy`):

```bash
docker compose -f docker-compose.prod.yml ps
```

## 9. Try it (Mac)

```bash
curl https://140-238-1-2.sslip.io/health
```

should print `{"status":"ok"}`. Open `https://140-238-1-2.sslip.io` in a browser, paste the access key
once, and chat. From code, use the key like any OpenAI key:

```python
from openai import OpenAI
client = OpenAI(base_url="https://140-238-1-2.sslip.io/v1", api_key="<access key>")
```

To run the eval against the server instead of your laptop:

```bash
GATEWAY_API_KEY=<access key> python evals/run_eval.py --gateway https://140-238-1-2.sslip.io --limit 50 --sleep 2.5
```

## 10. Grafana and Prometheus (Mac, A1 only)

They only listen on the server itself. Open an SSH tunnel, leave that window open, and browse:

```bash
ssh -i ~/.ssh/oracle -L 3000:localhost:3000 -L 9090:localhost:9090 ubuntu@140.238.1.2
```

Grafana is then at http://localhost:3000 (user `admin`, the password from `.env`), Prometheus at
http://localhost:9090.

## Updating

```bash
cd ~/llm-gateway && git pull
docker compose -f docker-compose.prod.yml --profile local-model --profile monitoring up -d --build
```

(On the micro box, leave out the two `--profile` flags.)

## Keys and limits

- **Add or change keys**: edit `GATEWAY_API_KEYS` in `.env` (comma-separated, each at least 16 characters),
  then run the start command again. Old keys stop working immediately.
- **Rate limit**: 20 chat requests per minute per key by default. Set `GATEWAY_RATE_LIMIT_RPM` in `.env`
  to change it. This protects the free-tier quotas behind the gateway if a key leaks.
- **Daily budget**: set `GATEWAY_KEY_DAILY_BUDGET_USD` in `.env` (e.g. `0.05`) to cap what each key can spend
  per day, counted at paid prices. A key over budget gets a 429 until midnight UTC (7 PM Toronto in winter).
- **Who used what**: `curl -H "Authorization: Bearer <a key>" https://<your domain>/admin/usage` lists each
  key's requests and spend over the last 24 hours (add `?hours=168` for a week).
- **Restarts don't cut requests off**: on `docker compose up -d` or a reboot, the gateway stops taking new
  requests and gives the ones in flight up to 50 s to finish (`stop_grace_period: 60s`; Docker's default
  of 10 s used to kill any LLM call still running).
- **Request log size**: every request adds a row to `data/requests.db` (about 100 MB per 900,000 requests).
  Set `GATEWAY_LOG_RETENTION_DAYS=30` in `.env` to keep only the last 30 days.
- **Redis** comes up with the gateway and holds the rate limits, provider quotas, breakers and cache, so
  they survive a gateway restart (today's free-tier counts included). It uses about 6 MB of RAM, isn't
  reachable from outside, and if it stops the gateway keeps working on in-memory state.
- **Both cores** (A1 with 2 OCPUs): add `GATEWAY_WORKERS=2` to `.env` and run the start command again. The
  two gateway processes share every limit through Redis. On 1 OCPU or the micro box, leave it at 1.
- The gateway refuses to start without `GATEWAY_API_KEYS` in this setup, so it can't come up open by mistake.

## Keeping the server

Oracle may reclaim an Always Free instance that looks idle for 7 days: CPU at the 95th percentile, network
and (on A1) memory all under 20%. A personal gateway can look exactly like that. Check memory with
`free -h`; on A1 the local model and Grafana use part of the 12 GB. Oracle's page linked at the top has the
current rule. Some people avoid reclamation by upgrading the account to Pay As You Go, which keeps Always
Free resources free but puts a card on file that could be charged if you create anything outside the free
limits; check Oracle's current terms before you rely on that.

## When something goes wrong

| Symptom | Fix |
|---|---|
| Browser can't connect at all | Ports 80/443 are closed in step 3 or step 5. Do both. |
| Certificate error | Same as above (Caddy needs port 80 to prove the domain). Then `docker compose -f docker-compose.prod.yml logs caddy`. If sslip.io hit a certificate rate limit, get a free subdomain from duckdns.org, point it at your IP, and put it in `DOMAIN`. |
| `gateway` keeps restarting | `docker compose -f docker-compose.prod.yml logs gateway`. "refusing to start open" means `GATEWAY_API_KEYS` is empty or a key is shorter than 16 characters. |
| Replies say no model could answer | The provider keys in `.env` are missing or wrong; `curl -H "authorization: Bearer <key>" https://<domain>/admin/status` shows which providers are configured. |
| Build killed / out of memory on the micro box | Check that swap is on with `free -h` (step 5). |
