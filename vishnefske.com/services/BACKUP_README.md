# Backup and Restore Strategy

This directory contains scripts and configuration for backing up and restoring all services and databases.

## Overview

The backup strategy includes:
- **PostgreSQL database dumps** for all service databases (Keycloak, Gitea, Gerrit, Nextcloud)
- **Docker volume backups** for persistent data
- **Automated cleanup** of old backups
- **Health checks** to ensure services are running properly

## Files

- `backup.sh` - Main backup script
- `restore.sh` - Main restore script
- `init-databases.sh` - Database initialization script (runs on first PostgreSQL startup)
- `docker-compose.yml` - Service definitions with health checks

## Quick Start

### Manual Backup

```bash
# Full backup (databases + volumes)
./backup.sh full

# Databases only
./backup.sh db-only

# Volumes only
./backup.sh volumes-only
```

### Manual Restore

```bash
# Full restore
./restore.sh /home/j/backups/services/20250119_120000 full

# Databases only
./restore.sh /home/j/backups/services/20250119_120000 db-only

# Volumes only
./restore.sh /home/j/backups/services/20250119_120000 volumes-only
```

## Configuration

### Environment Variables

Create a `.env` file or export these variables:

```bash
# Backup location (default: /home/j/backups/services)
export BACKUP_DIR="/path/to/backups"

# Backup retention in days (default: 30)
export RETENTION_DAYS=30

# PostgreSQL credentials (should match docker-compose.yml)
export POSTGRES_ROOT_USER=root
export POSTGRES_ROOT_PASSWORD=yourpassword
```

## Automated Backups

### Using Cron

Add to your crontab (`crontab -e`):

```bash
# Daily backup at 2 AM
0 2 * * * cd /home/j/vishnefske.com/services && ./backup.sh full >> /var/log/services-backup.log 2>&1

# Weekly full backup on Sunday at 3 AM
0 3 * * 0 cd /home/j/vishnefske.com/services && ./backup.sh full >> /var/log/services-backup.log 2>&1
```

### Using Systemd Timer

Create `/etc/systemd/system/services-backup.service`:

```ini
[Unit]
Description=Services Backup
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
User=j
WorkingDirectory=/home/j/vishnefske.com/services
ExecStart=/home/j/vishnefske.com/services/backup.sh full
Environment="BACKUP_DIR=/home/j/backups/services"
Environment="RETENTION_DAYS=30"
```

Create `/etc/systemd/system/services-backup.timer`:

```ini
[Unit]
Description=Services Backup Timer
Requires=services-backup.service

[Timer]
OnCalendar=daily
OnCalendar=02:00
Persistent=true

[Install]
WantedBy=timers.target
```

Enable and start the timer:

```bash
sudo systemctl daemon-reload
sudo systemctl enable services-backup.timer
sudo systemctl start services-backup.timer

# Check timer status
sudo systemctl status services-backup.timer
sudo systemctl list-timers
```

## Health Checks

All services now include health checks:

### PostgreSQL
- **Check**: `pg_isready` command
- **Interval**: 10s
- **Start period**: 30s

### Keycloak
- **Check**: HTTP GET to `/health/ready`
- **Interval**: 30s
- **Start period**: 60s

### Gitea
- **Check**: HTTP GET to `/api/healthz`
- **Interval**: 30s
- **Start period**: 60s

### Gerrit
- **Check**: HTTP GET to `/`
- **Interval**: 30s
- **Start period**: 90s

### View Health Status

```bash
# Check health of all services
docker ps

# Check specific service health
docker inspect --format='{{json .State.Health}}' keycloak | jq

# View health check logs
docker logs keycloak | grep health
```

## Backup Storage Recommendations

### Local Storage
- Store backups on a separate disk/partition from the Docker volumes
- Use at least 2x the size of your total volume data

### Remote Storage

**Option 1: Rsync to Remote Server**
```bash
# Add to backup.sh or run after backup
rsync -avz --delete /home/j/backups/services/ user@backup-server:/backups/services/
```

**Option 2: Cloud Storage (AWS S3)**
```bash
# Install AWS CLI
sudo apt install awscli

# Configure credentials
aws configure

# Sync to S3
aws s3 sync /home/j/backups/services/ s3://your-backup-bucket/services/
```

**Option 3: Cloud Storage (Backblaze B2)**
```bash
# Install B2 CLI
pip install b2

# Authorize
b2 authorize-account <applicationKeyId> <applicationKey>

# Sync to B2
b2 sync /home/j/backups/services/ b2://your-bucket-name/services/
```

## Disaster Recovery

### Full System Recovery

1. **Install Docker and Docker Compose**
   ```bash
   sudo apt update
   sudo apt install docker.io docker-compose
   ```

2. **Clone repository and restore files**
   ```bash
   git clone <your-repo> vishnefske.com
   cd vishnefske.com/services
   ```

3. **Create the external network**
   ```bash
   docker network create web
   ```

4. **Copy backup to server**
   ```bash
   scp -r backup-server:/backups/services/latest /home/j/backups/services/
   ```

5. **Run restore**
   ```bash
   ./restore.sh /home/j/backups/services/latest full
   ```

6. **Start all services**
   ```bash
   docker-compose up -d
   ```

### Single Service Recovery

```bash
# Stop the service
docker-compose stop gitea

# Restore just that service's volume
docker run --rm \
  -v services_gitea_data:/volume \
  -v /home/j/backups/services/latest/volumes:/backup:ro \
  alpine tar xzf /backup/gitea_data_*.tar.gz -C /volume

# Restore just that database
gunzip -c /home/j/backups/services/latest/databases/gitea_*.sql.gz | \
  docker exec -i postgres_db psql -U root -d gitea

# Restart the service
docker-compose up -d gitea
```

## Testing Your Backups

**CRITICAL**: Always test your backups regularly!

```bash
# 1. Create a test backup
./backup.sh full

# 2. In a test environment, try restoring
./restore.sh /home/j/backups/services/<timestamp> full

# 3. Verify all services start and data is intact
docker-compose ps
curl https://auth.yourdomain.com
curl https://git2.yourdomain.com
```

## Monitoring

### Backup Success Monitoring

Add to your monitoring system (Prometheus, Grafana, etc.):

```bash
# Check last backup age
find /home/j/backups/services -maxdepth 1 -type d -name "20*" -mtime -1

# Check backup size
du -sh /home/j/backups/services/$(ls -t /home/j/backups/services | head -1)
```

### Email Notifications

Modify backup.sh to send email on completion:

```bash
# At the end of backup.sh
echo "Backup completed: $BACKUP_SIZE at $BACKUP_PATH" | \
  mail -s "Backup Success - $(hostname)" admin@yourdomain.com
```

## Troubleshooting

### Backup fails with "permission denied"
```bash
# Ensure scripts are executable
chmod +x backup.sh restore.sh init-databases.sh

# Ensure backup directory is writable
sudo chown -R $USER:$USER /home/j/backups
```

### Database restore fails
```bash
# Ensure postgres_db is running
docker-compose up -d postgres_db

# Check PostgreSQL logs
docker logs postgres_db

# Manually connect to verify
docker exec -it postgres_db psql -U root -d postgres
```

### Volume restore fails
```bash
# Check if volume exists
docker volume ls | grep services

# Check disk space
df -h

# Manually inspect volume
docker run --rm -it -v services_gitea_data:/data alpine sh
```

## Security Considerations

1. **Encrypt backups** if stored remotely:
   ```bash
   # Encrypt backup
   tar czf - /home/j/backups/services/latest | \
     openssl enc -aes-256-cbc -e -out backup.tar.gz.enc

   # Decrypt backup
   openssl enc -aes-256-cbc -d -in backup.tar.gz.enc | tar xzf -
   ```

2. **Restrict access to backup files**:
   ```bash
   chmod 600 /home/j/backups/services/*
   ```

3. **Rotate database passwords** periodically and update backups

4. **Store encryption keys separately** from backups

## Backup Checklist

- [ ] Automated daily backups configured (cron or systemd timer)
- [ ] Backups tested and verified to restore successfully
- [ ] Remote/offsite backup copy configured
- [ ] Backup monitoring and alerts configured
- [ ] Backup retention policy implemented (default: 30 days)
- [ ] Disaster recovery procedure documented and tested
- [ ] Team members know how to restore from backup
- [ ] Encryption configured for sensitive data
- [ ] Backup storage has sufficient space

## Support

For issues or questions:
1. Check Docker logs: `docker-compose logs`
2. Verify health checks: `docker ps`
3. Review backup logs in `/var/log/services-backup.log`
