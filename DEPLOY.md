# Deploy on Jetson Orin Nano

## 1. Copy project

```bash
scp -r irrigation-server/ sama@<jetson-ip>:~/
```

## 2. Create virtual environment

```bash
cd ~/irrigation-server
python3 -m venv irrigation-env
source irrigation-env/bin/activate
pip install -r requirements.txt
```

## 3. Configure

Edit `app/config.py`:
```python
ESP_BASE_URL = "http://192.168.31.XXX"   # your ESP's IP
LAT = 13.0827
LON = 80.2707
WATERING_HOUR = 6
MAX_DURATION  = 300
```

## 4. Create required directories

```bash
mkdir -p logs data
```

## 5. Test run

```bash
source irrigation-env/bin/activate
uvicorn app.main:app --host 0.0.0.0 --port 8001
```

Open: `http://<jetson-ip>:8001/dashboard`

## 6. Install as systemd service (auto-start on boot)

```bash
sudo cp irrigation.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable irrigation
sudo systemctl start irrigation
```

## 7. Check service status

```bash
sudo systemctl status irrigation
journalctl -u irrigation -f          # live logs
```

## 8. Update deployed service

```bash
# after copying new files:
sudo systemctl restart irrigation
```

---

## 9. Expose publicly via Cloudflare Tunnel (optional)

The dashboard runs on the local network by default. To access it from anywhere, use a Cloudflare Tunnel — free, no port-forwarding or static IP needed.

### Prerequisites

Install `cloudflared` on the Jetson:

```bash
# ARM64 Jetson
wget https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64.deb
sudo dpkg -i cloudflared-linux-arm64.deb
```

### Option A: Quick tunnel (temporary URL, no account needed)

Gives a random `trycloudflare.com` URL — useful for testing.

```bash
cd ~/irrigation-server
chmod +x scripts/start-quick-tunnel.sh
./scripts/start-quick-tunnel.sh
```

`cloudflared` will print a URL like `https://random-name.trycloudflare.com`. Open it in a browser. The URL changes every time you restart.

### Option B: Named tunnel (permanent URL, free Cloudflare account)

1. Create a tunnel at [dash.cloudflare.com](https://dash.cloudflare.com) → Zero Trust → Tunnels → Create tunnel
2. Copy the tunnel token
3. Set up credentials:

```bash
cd ~/irrigation-server
cp .env.public.example .env.public
```

Edit `.env.public`:
```dotenv
DASHBOARD_USER=admin
DASHBOARD_PASSWORD=your-strong-password
CLOUDFLARED_TUNNEL_TOKEN=eyJ...paste-token-here
```

4. Enable HTTP Basic Auth on the server by exporting the same vars in the systemd service. Add to `irrigation.service` under `[Service]`:

```ini
EnvironmentFile=-/home/sama/irrigation-server/.env.public
```

5. Install and start the tunnel service:

```bash
sudo cp cloudflared-tunnel.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable cloudflared-tunnel
sudo systemctl start cloudflared-tunnel
```

6. Check status:

```bash
sudo systemctl status cloudflared-tunnel
journalctl -u cloudflared-tunnel -f
```

> **Security note:** Always set `DASHBOARD_USER` and `DASHBOARD_PASSWORD` before exposing the server publicly. When both env vars are set, every route requires HTTP Basic Auth.

---

## API reference

| Endpoint | Description |
|---|---|
| `GET /dashboard` | Web UI |
| `GET /api/weather` | Current weather |
| `GET /api/forecast` | Next 12h precipitation |
| `GET /api/decision` | Temp + duration + skip reason + cooldown |
| `GET /api/water` | Trigger manual watering |
| `GET /api/stop` | Stop watering |
| `GET /api/status` | ESP relay status |
| `GET /api/history?limit=50` | Watering event log (SQLite) |

---

## Safety notes

- Watchdog auto-stops ESP after `MAX_DURATION + 30s` even if server crashes
- Cooldown: 30 min between cycles (prevents accidental double-watering)
- Rain skip: automatically skips if >2mm forecast or >60% probability
- On startup: always sends stop to ESP to clear stuck relay from prior crash
- `MAX_DURATION` hard-capped at ESP client level — cannot be overridden by API
