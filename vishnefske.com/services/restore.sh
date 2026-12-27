#!/bin/bash
# pipefail as well as -e: the restores are `gunzip -c | psql`, and psql
# exits 0 on a truncated stream. Without it a corrupt archive restored
# nothing and the script reported success.
set -eo pipefail

# Restore script for Docker volumes and PostgreSQL databases
# Usage: ./restore.sh <backup_directory> [full|db-only|volumes-only]

COMPOSE_FILE="/home/j/vishnefske.com/services/docker-compose.yml"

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

# Check if backup directory is provided
if [ -z "$1" ]; then
    log_error "Usage: $0 <backup_directory> [full|db-only|volumes-only]"
    exit 1
fi

BACKUP_PATH="$1"
RESTORE_TYPE="${2:-full}"

# Verify backup directory exists
if [ ! -d "$BACKUP_PATH" ]; then
    log_error "Backup directory does not exist: $BACKUP_PATH"
    exit 1
fi

log_info "Starting restore from: $BACKUP_PATH"
log_info "Restore type: $RESTORE_TYPE"

# Display manifest if it exists
if [ -f "$BACKUP_PATH/manifest.txt" ]; then
    log_info "Backup manifest:"
    cat "$BACKUP_PATH/manifest.txt"
    echo ""
fi

# Confirmation prompt
read -r -p "Are you sure you want to restore? This will overwrite existing data! (yes/no): " confirm
if [ "$confirm" != "yes" ]; then
    log_warn "Restore cancelled by user"
    exit 0
fi

restore_databases() {
    log_info "Starting database restore..."

    # `docker exec` runs inside the container, so psql reaches PostgreSQL over
    # its local socket and authenticates as the peer: no password is involved.
    # Passing one would only put it in the host's process list.
    POSTGRES_USER="${POSTGRES_ROOT_USER:-root}"

    # Check if postgres_db container is running
    if ! docker ps | grep -q postgres_db; then
        log_error "postgres_db container is not running. Start it first with: docker-compose up -d postgres_db"
        return 1
    fi

    # Restore globals first (users, roles)
    GLOBALS_FILE=$(find "$BACKUP_PATH/databases" -name "globals_*.sql.gz" | head -n 1)
    if [ -n "$GLOBALS_FILE" ]; then
        log_info "Restoring PostgreSQL globals..."
        gunzip -c "$GLOBALS_FILE" | docker exec -i postgres_db psql -U "$POSTGRES_USER" -d postgres
        log_info "Globals restored successfully"
    fi

    # List of databases to restore
    databases=("keycloak" "gitea" "gerritdb" "nextcloud")

    for db in "${databases[@]}"; do
        DB_FILE=$(find "$BACKUP_PATH/databases" -name "${db}_*.sql.gz" | head -n 1)

        if [ -z "$DB_FILE" ]; then
            log_warn "No backup file found for database: $db"
            continue
        fi

        log_info "Restoring database: $db from $DB_FILE"

        # Drop and recreate the database
        docker exec postgres_db psql -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE IF EXISTS $db;"
        docker exec postgres_db psql -U "$POSTGRES_USER" -d postgres -c "CREATE DATABASE $db;"

        # Restore the database
        if gunzip -c "$DB_FILE" | docker exec -i postgres_db psql -U "$POSTGRES_USER" -d "$db"; then
            log_info "Database $db restored successfully"
        else
            log_error "Failed to restore database $db"
            return 1
        fi
    done

    log_info "Database restore completed"
}

restore_volumes() {
    log_info "Starting volume restore..."

    # Stop all services except postgres_db to safely restore volumes
    log_warn "Stopping services to safely restore volumes..."
    docker-compose -f "$COMPOSE_FILE" stop keycloak gitea gerrit

    # List of volumes to restore
    volumes=("jenkins_data" "gerrit_data" "gitea_data" "nextcloud_data" "keycloak_data" "postgres_data")

    for volume in "${volumes[@]}"; do
        VOLUME_FILE=$(find "$BACKUP_PATH/volumes" -name "${volume}_*.tar.gz" | head -n 1)

        if [ -z "$VOLUME_FILE" ]; then
            log_warn "No backup file found for volume: $volume"
            continue
        fi

        log_info "Restoring volume: $volume from $VOLUME_FILE"

        # Check if volume exists
        if ! docker volume ls | grep -q "services_${volume}"; then
            log_info "Creating volume: services_${volume}"
            docker volume create "services_${volume}"
        fi

        # Clear existing volume data and restore
        if docker run --rm \
            -v "services_${volume}:/volume" \
            -v "$BACKUP_PATH/volumes:/backup:ro" \
            alpine sh -c "rm -rf /volume/* /volume/..?* /volume/.[!.]* 2>/dev/null || true; tar xzf /backup/$(basename "$VOLUME_FILE") -C /volume"; then
            log_info "Volume $volume restored successfully"
        else
            log_error "Failed to restore volume $volume"
            return 1
        fi
    done

    log_info "Volume restore completed"
    log_info "Restarting services..."
    docker-compose -f "$COMPOSE_FILE" up -d
}

# Main restore logic
case "$RESTORE_TYPE" in
    full)
        restore_volumes
        restore_databases
        ;;
    db-only)
        restore_databases
        ;;
    volumes-only)
        restore_volumes
        ;;
    *)
        log_error "Invalid restore type. Use: full, db-only, or volumes-only"
        exit 1
        ;;
esac

log_info "Restore completed successfully!"
log_info "It's recommended to restart all services: docker-compose -f $COMPOSE_FILE restart"
