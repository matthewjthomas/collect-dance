# Sundance Collection Sync

Docker container that automatically syncs Sundance Film Festival movies from IMDB lists to Radarr and creates organized Plex collections.

## Features

- 🎬 Scrapes IMDB Sundance Film Festival lists
- 💾 Stores movie data in SQLite database
- 📥 Automatically adds movies to Radarr
- 📚 Creates Plex collections organized by year and category (e.g., "Sundance 2026 - Documentary")
- 🔄 Tracks sync status to avoid duplicates
- ⏰ Built-in scheduler - runs continuously with configurable sync time
- 🐳 Fully containerized with Docker

## Quick Start

### Option 1: Using Pre-built Image from GitHub Container Registry

```bash
# Pull the latest image
docker pull ghcr.io/YOUR_USERNAME/collect-dance:latest

# Run with required volume mount
docker run -d \
  --name sundance-sync \
  -v /path/to/your/data:/data \
  -e IMDB_LISTS="https://www.imdb.com/list/ls4152098384/" \
  -e RADARR_URL="http://radarr:7878" \
  -e RADARR_API_KEY="your_key" \
  -e PLEX_URL="http://plex:32400" \
  -e PLEX_TOKEN="your_token" \
  ghcr.io/matthewjthomas/collect-dance:latest
```

**Note:** If the repository is public, the container image will also be public by default. You can make it private in GitHub Package settings.

### Option 2: Build from Source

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
    
    volumes:
      # REQUIRED: Specify where to store the database
      - /path/to/your/data:/data  # Change this to your desired path
```

### 2. Build and Run

```bash
# Build the container
docker-compose build

# Run in background (container stays running, syncs daily at 3 AM)
docker-compose up -d

# View logs
docker-compose logs -f sundance-sync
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

#### Optional - Scheduling

- `RUN_ONCE`: Set to `true` to run once and exit (default: `false` - runs continuously)
- `SYNC_TIME`: Time to run daily sync in 24-hour format (default: `03:00` for 3 AM)
- `RUN_ON_STARTUP`: Run sync immediately when container starts (default: `true`)

### Getting Your Plex Token

1. Sign in to Plex Web App
2. Open any media item
3. Click "..." → "Get Info" → "View XML"
4. Look for `X-Plex-Token` in the URL

Or use this URL (while signed in): `https://plex.tv/api/v2/user` and look for the `authToken` field.

### Finding Your Radarr Quality Profile ID

**Option 1: Via Radarr UI**
1. Go to Radarr → Settings → Profiles
2. The profiles are listed in order starting from ID 1
3. Count from the top: First profile = ID 1, Second = ID 2, etc.
4. Note: The **default is profile ID 1 (Any)** if not specified

**Option 2: Via API (Recommended for accuracy)**
```bash
curl -X GET "http://your-radarr-url:7878/api/v3/qualityprofile" \
  -H "X-Api-Key: your_radarr_api_key"
```

The response will show all profiles. Look for the `"id"` field **at the bottom** of each profile object (not the nested quality IDs):
```json
[
  {
    "name": "Any",
    "upgradeAllowed": true,
    ...
    "id": 1
  },
  {
    "name": "2160p-1080p - Non English",
    "upgradeAllowed": true,
    ...
    "id": 9
  }
]
```

Use the `id` value at the bottom of the profile object. For example, for "2160p-1080p - Non English" with `"id": 9`, set `RADARR_QUALITY_PROFILE_ID=9`.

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

By default, the container runs continuously and syncs **daily at 3 AM**. The container stays up and automatically runs the sync at the configured time.

### Changing the Sync Time

Set the `SYNC_TIME` environment variable in your docker-compose.yml:

```yaml
environment:
  - SYNC_TIME=02:30  # Run at 2:30 AM
  # or
  - SYNC_TIME=14:00  # Run at 2:00 PM
```

### Run Once and Exit

For manual runs or if you prefer external scheduling (cron):

```yaml
environment:
  - RUN_ONCE=true
```

Or from command line:
```bash
docker-compose run -e RUN_ONCE=true sundance-sync
```

### Disable Startup Run

By default, the sync runs immediately when the container starts, then waits for the scheduled time. To disable this:

```yaml
environment:
  - RUN_ON_STARTUP=false
```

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
export RUN_ONCE=true  # For development, run once

# Run
python main.py
```

### Volume Mounts (Required)

The container requires a volume mount to persist the SQLite database between runs:

```yaml
volumes:
  - /path/to/your/data:/data
```

The database file will be stored at `/data/sundance.db` inside the container. You **must** specify a host path to persist this data.

**Examples:**

```bash
# Docker run
docker run -v /home/user/sundance-data:/data ...

# Docker Compose
volumes:
  - /home/user/sundance-data:/data
  # or use a named volume
  - sundance-data:/data

# For named volumes, add at the bottom of docker-compose.yml:
volumes:
  sundance-data:
```

## GitHub Container Registry

This project includes a GitHub Action that automatically builds and publishes multi-platform Docker images (amd64 and arm64) to GitHub Container Registry.

### Image Visibility

- **Public Repository**: Container images are public by default
- **Private Repository**: Container images are private by default
- You can change package visibility in: Repository → Packages → Package settings

### Building Images

Images are automatically built on:
- Push to `main` or `master` branch
- New version tags (e.g., `v1.0.0`)
- Manual workflow dispatch

### Supported Platforms

- `linux/amd64` (x86_64)
- `linux/arm64` (ARM64/aarch64)

### Using the Pre-built Image

```bash
# Pull latest
docker pull ghcr.io/matthewjthomas/collect-dance:latest

# Pull specific version
docker pull ghcr.io/matthewjthomas/collect-dance:v1.0.0
```

## License

MIT License - see [LICENSE](LICENSE) file

## Contributing

Contributions welcome! Please open an issue or submit a pull request.

## Support

For issues or questions:
1. Check the troubleshooting section above
2. Review logs: `docker-compose logs`
3. Open an issue on GitHub
