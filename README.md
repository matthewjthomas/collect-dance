# Sundance Collection Sync

Docker container that automatically syncs Sundance Film Festival movies from IMDB lists to Radarr and creates organized Plex collections.

## Features

- 🎬 Scrapes IMDB Sundance Film Festival lists
- 💾 Stores movie data in SQLite database
- 📥 Automatically adds movies to Radarr
- 📚 Creates Plex collections organized by year and category (e.g., "Sundance 2026 - Documentary")
- 🔄 Tracks sync status to avoid duplicates
- 🐳 Fully containerized with Docker

## Quick Start

### 1. Clone and Configure

```bash
cd collect-dance
cp docker-compose.yml docker-compose.override.yml
```

Edit `docker-compose.override.yml` with your settings:

```yaml
version: '3.8'

services:
  sundance-sync:
    environment:
      # Required: Comma-separated IMDB list URLs
      - IMDB_LISTS=https://www.imdb.com/list/ls4152098384/,https://www.imdb.com/list/ls123456789/
      
      # Radarr settings
      - RADARR_URL=http://your-radarr-url:7878
      - RADARR_API_KEY=your_radarr_api_key
      # - RADARR_ROOT_FOLDER=/movies  # Optional, defaults to /movies
      # - RADARR_QUALITY_PROFILE_ID=1  # Optional, defaults to 1
      
      # Plex settings
      - PLEX_URL=http://your-plex-url:32400
      - PLEX_TOKEN=your_plex_token
```

### 2. Build and Run

```bash
# Build the container
docker-compose build

# Run once
docker-compose up

# Or run in background
docker-compose up -d
```

## Configuration

### Environment Variables

#### Required

- **`IMDB_LISTS`**: Comma-separated list of IMDB list URLs to scrape
  - Example: `https://www.imdb.com/list/ls4152098384/,https://www.imdb.com/list/ls123456789/`

#### Optional - Radarr

- **`RADARR_URL`**: Your Radarr instance URL (e.g., `http://radarr:7878`)
- **`RADARR_API_KEY`**: Your Radarr API key (found in Settings → General)
- `RADARR_ROOT_FOLDER`: Root folder path in Radarr (optional, defaults to `/movies`)
- `RADARR_QUALITY_PROFILE_ID`: Quality profile ID to use (optional, defaults to `1`)

#### Optional - Plex

- **`PLEX_URL`**: Your Plex server URL (e.g., `http://plex:32400`)
- **`PLEX_TOKEN`**: Your Plex authentication token

### Getting Your Plex Token

1. Sign in to Plex Web App
2. Open any media item
3. Click "..." → "Get Info" → "View XML"
4. Look for `X-Plex-Token` in the URL

Or use this URL (while signed in): `https://plex.tv/api/v2/user` and look for the `authToken` field.

### Finding Your Radarr Quality Profile ID

**Option 1: Via Radarr UI**
1. Go to Radarr → Settings → Profiles
2. The profiles are listed in order (1, 2, 3, etc.)
3. First profile = ID 1, Second = ID 2, etc.

**Option 2: Via API**
```bash
curl -X GET "http://your-radarr-url:7878/api/v3/qualityprofile" \
  -H "X-Api-Key: your_radarr_api_key"
```

The response will show all profiles with their IDs and names.

### Finding IMDB Lists

Sundance Film Festival lists typically follow this format:
- 2026: `https://www.imdb.com/list/ls4152098384/`
- Look for official Sundance lists on IMDB each year

## How It Works

1. **Scraping**: Fetches movie data from IMDB lists
2. **Storage**: Saves movies to local SQLite database with category and year
3. **Radarr Sync**: Adds movies to Radarr for automatic downloading
4. **Plex Collections**: Creates collections named "Sundance YEAR - Category"

### Collection Format

Collections are automatically named based on the list content:
- `Sundance 2026 - Documentary`
- `Sundance 2026 - Premieres`
- `Sundance 2026 - Midnight`
- `Sundance 2026 - Competition`
- etc.

## Scheduling

### Option 1: Cron Job

Add to your crontab:
```bash
# Run daily at 3 AM
0 3 * * * cd /path/to/collect-dance && docker-compose up
```

### Option 2: Systemd Timer (Linux)

Create `/etc/systemd/system/sundance-sync.timer`:
```ini
[Unit]
Description=Sundance Collection Sync Timer

[Timer]
OnCalendar=daily
Persistent=true

[Install]
WantedBy=timers.target
```

### Option 3: Scheduled Docker Compose

Use the included `docker-compose.scheduled.yml` with Ofelia scheduler:

```bash
docker-compose -f docker-compose.scheduled.yml up -d
```

This runs the sync automatically every day at midnight.

## Database Schema

The SQLite database (`sundance.db`) contains:

### `movies` table
- `imdb_id`: Unique IMDB identifier
- `title`: Movie title
- `year`: Release year
- `category`: Festival category (Documentary, Premieres, etc.)
- `festival_year`: Year of the Sundance festival
- `radarr_id`: ID in Radarr (if added)
- `added_to_radarr`: Boolean flag
- `added_to_plex`: Boolean flag
- Timestamps for tracking

### `collections` table
- Festival year and category combinations
- Plex collection IDs

### `sync_log` table
- Sync history and error tracking

## Troubleshooting

### Movies not appearing in Radarr
- Verify `RADARR_URL` and `RADARR_API_KEY` are correct
- Check Radarr logs for API errors
- Ensure root folder path exists in Radarr

### Plex collections not created
- Verify `PLEX_URL` and `PLEX_TOKEN` are correct
- Ensure movies exist in your Plex library first
- Collections are created after movies are in Plex

### No movies found
- Verify IMDB list URLs are correct and accessible
- IMDB may have changed their HTML structure (check logs)
- Some lists may be private or require authentication

### Check logs
```bash
docker-compose logs sundance-sync
```

## Development

### Local Setup

```bash
# Create virtual environment
python3 -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Set environment variables
export IMDB_LISTS="https://www.imdb.com/list/ls4152098384/"
export RADARR_URL="http://localhost:7878"
export RADARR_API_KEY="your_key"
export PLEX_URL="http://localhost:32400"
export PLEX_TOKEN="your_token"

# Run
python main.py
```

### Database Location

By default, the database is stored in `/data/sundance.db` inside the container, mounted to `./data/` on your host.

## License

MIT License - see [LICENSE](LICENSE) file

## Contributing

Contributions welcome! Please open an issue or submit a pull request.

## Support

For issues or questions:
1. Check the troubleshooting section above
2. Review logs: `docker-compose logs`
3. Open an issue on GitHub
