#!/bin/bash
# pipefail as well as -e: every dump here is piped into gzip, and gzip
# succeeds on a failed dump's empty input. Without it a broken pg_dump
# wrote a valid, empty .sql.gz and the script reported success.
set -eo pipefail

# Backup script for Docker volumes and PostgreSQL databases
# Usage: ./backup.sh [full|db-only|volumes-only]

BACKUP_DIR="${BACKUP_DIR:-/home/j/backups/services}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_PATH="$BACKUP_DIR/$TIMESTAMP"
COMPOSE_FILE="/home/j/vishnefske.com/services/docker-compose.yml"
RETENTION_DAYS="${RETENTION_DAYS:-30}"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

log_info() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# Ensure backup directory exists
mkdir -p "$BACKUP_PATH"

backup_databases() {
    log_info "Starting database backup..."

    # Create database backup directory
    mkdir -p "$BACKUP_PATH/databases"

    # `docker exec` runs inside the container, so pg_dump reaches PostgreSQL
    # over its local socket and authenticates as the peer: no password is
    # involved. Passing one would only put it in the host's process list.
    POSTGRES_USER="${POSTGRES_ROOT_USER:-root}"

    # List of databases to backup
    databases=("keycloak" "gitea" "gerritdb" "nextcloud")

    for db in "${databases[@]}"; do
        log_info "Backing up database: $db"
        if docker exec postgres_db pg_dump -U "$POSTGRES_USER" "$db" | gzip > "$BACKUP_PATH/databases/${db}_${TIMESTAMP}.sql.gz"; then
            log_info "Database $db backed up successfully"
        else
            log_error "Failed to backup database $db"
            return 1
        fi
    done

    # Also backup all users and roles
    log_info "Backing up PostgreSQL globals (users, roles)..."
    docker exec postgres_db pg_dumpall -U "$POSTGRES_USER" --globals-only | gzip > "$BACKUP_PATH/databases/globals_${TIMESTAMP}.sql.gz"

    log_info "Database backup completed"
}

backup_volumes() {
    log_info "Starting volume backup..."

    # Create volumes backup directory
    mkdir -p "$BACKUP_PATH/volumes"

    # List of volumes to backup
    volumes=("jenkins_data" "gerrit_data" "gitea_data" "nextcloud_data" "keycloak_data" "postgres_data")

    for volume in "${volumes[@]}"; do
        log_info "Backing up volume: $volume"

        # Use a temporary container to create a tarball of the volume
        if docker run --rm \
            -v "services_${volume}:/volume:ro" \
            -v "$BACKUP_PATH/volumes:/backup" \
            alpine tar czf "/backup/${volume}_${TIMESTAMP}.tar.gz" -C /volume .; then
            log_info "Volume $volume backed up successfully"
        else
            log_error "Failed to backup volume $volume"
            return 1
        fi
    done

    log_info "Volume backup completed"
}

cleanup_old_backups() {
    log_info "Cleaning up backups older than $RETENTION_DAYS days..."

    find "$BACKUP_DIR" -type d -mtime "+$RETENTION_DAYS" -exec rm -rf {} + 2>/dev/null || true

    log_info "Cleanup completed"
}

# Main backup logic
BACKUP_TYPE="${1:-full}"

log_info "Starting backup (type: $BACKUP_TYPE)"
log_info "Backup location: $BACKUP_PATH"

case "$BACKUP_TYPE" in
    full)
        backup_databases
        backup_volumes
        ;;
    db-only)
        backup_databases
        ;;
    volumes-only)
        backup_volumes
        ;;
    *)
        log_error "Invalid backup type. Use: full, db-only, or volumes-only"
        exit 1
        ;;
esac

# Create a manifest file
cat > "$BACKUP_PATH/manifest.txt" <<EOF
Backup created: $(date)
Backup type: $BACKUP_TYPE
Hostname: $(hostname)
Docker Compose file: $COMPOSE_FILE

Contents:
$(ls -lh "$BACKUP_PATH")
EOF

cleanup_old_backups

# Calculate backup size
BACKUP_SIZE=$(du -sh "$BACKUP_PATH" | cut -f1)
log_info "Backup completed successfully!"
log_info "Total backup size: $BACKUP_SIZE"
log_info "Location: $BACKUP_PATH"
