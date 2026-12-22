# TRMNL MBTA Schedule Display

A lightweight command-line application that fetches real-time MBTA schedule data and updates TRMNL eink displays.

## Quick Start

1. **Get API Keys**:
   - MBTA API key: https://api-v3.mbta.com/
   - TRMNL webhook URL: From your TRMNL dashboard

2. **Setup**:
   ```bash
   cp .env.example .env
   # Edit .env with your API keys
   ```

3. **Verify Environment**:
   ```bash
   python scripts/verify_env.py
   ```

4. **Run**:
   ```bash
   # Test once
   python cli.py --once
   
   # Run continuously
   python cli.py
   
   # Change route
   python cli.py --route Red
   ```

## Configuration

Create `.env` file:
```ini
MBTA_API_KEY=your_mbta_api_key_here
TRMNL_WEBHOOK_URL=your_trmnl_webhook_url_here
DEBUG_MODE=false
```

Choose the route and stops in `config/config.json`:
```json
{
  "route_id": "Orange",
  "stops": ["Oak Grove", "State", "Chinatown", "Forest Hills"]
}
```
The included config also has `views`, which turn on the commute display described below.

`stops` is optional and uses MBTA stop names, in display order. Six or fewer get larger text.
Without it, the route's first 12 stops are shown. Switching route with `--route` clears it.

### Commute display

Add `views` to show when to leave for the next train you can catch, plus alerts, a live train map,
gaps between trains and car crowding:
```json
"views": [
  {"station": "Oak Grove", "toward": "Forest Hills", "walk_minutes": 15, "start": "03:00"},
  {"station": "State", "toward": "Oak Grove", "start": "15:00"}
]
```
- `start` is when a view takes over. After a view's last train, the first view of the day returns.
- `walk_minutes` sets the "leave by" times. Without it, the next train is shown instead.
- Works on the Orange, Blue and Green (`Green-B` to `Green-E`) lines. Other routes, or a config
  without `views`, show the stop board. There, `*` marks a timetable time that isn't live.

## Usage

```bash
# Run once and exit
python cli.py --once

# Run continuously (30-second intervals)
python cli.py

# Custom interval
python cli.py --interval 60

# Change route
python cli.py --route Red --once
```

## Display Template

`templates/trmnl-template.html` is built for TRMNL Framework 3.4.8 (full view). To use it, paste
its contents into your private plugin's Markup Editor. Repeat this whenever the file changes.
Paste a new version before deploying new code: it also understands the older data.

## Deploying with Docker

```bash
scripts/deploy.sh    # build and restart the container on foundry2.gemini
```

This never touches the server's `.env`. See [docs/DOCKER.md](docs/DOCKER.md) for setup, logs and health.

## Running as a Service

**Systemd Service** (Linux):
```bash
sudo cp examples/systemd-service.txt /etc/systemd/system/trmnl-mbta.service
# Edit paths in service file
sudo systemctl enable trmnl-mbta
sudo systemctl start trmnl-mbta
```

**Cron Job**:
```bash
crontab -e
# Add: */5 * * * * cd /path/to/trmnl-mbta && python cli.py --once
```

## Requirements

- Python 3.10+
- MBTA API key
- TRMNL webhook URL

## Troubleshooting

### Environment Variables Not Loading

If you see errors like "TRMNL_WEBHOOK_URL not set" even though it's in your `.env` file:

1. **Verify your environment setup**:
   ```bash
   python scripts/verify_env.py
   ```

2. **For Docker deployments**: Make sure your `.env` file is in the project root and Docker Compose is configured to load it.

3. **Check file permissions**: Ensure your `.env` file is readable.

4. **Verify .env format**: Make sure there are no spaces around the `=` sign:
   ```bash
   # Correct
   TRMNL_WEBHOOK_URL=https://api.trmnl.com/your_webhook_url
   
   # Incorrect
   TRMNL_WEBHOOK_URL = https://api.trmnl.com/your_webhook_url
   ```