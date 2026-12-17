FROM python:3.11-slim

# Set working directory
WORKDIR /app

# Install Chromium and dependencies for Selenium
RUN apt-get update && apt-get install -y \
    chromium \
    chromium-driver \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY main.py sundance.py ./

# Create directory for database
RUN mkdir -p /data

# Set environment variable for database location
ENV DB_PATH=/data/sundance.db

# Run the application
CMD ["python", "main.py"]
