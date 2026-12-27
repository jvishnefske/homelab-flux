#!/bin/bash
set -e

# This script initializes all databases for the services
# It runs automatically when PostgreSQL container starts for the first time
# Made idempotent to avoid errors if databases/users already exist

echo "Initializing databases for all services..."

# Function to create database and user if they don't exist
create_db_and_user() {
    local db_name=$1
    local db_user=$2
    local db_pass=$3

    echo "Setting up database: $db_name with user: $db_user"

    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
        -- Create user if it doesn't exist
        DO \$\$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_user WHERE usename = '$db_user') THEN
                CREATE USER $db_user WITH PASSWORD '$db_pass';
                RAISE NOTICE 'User $db_user created';
            ELSE
                RAISE NOTICE 'User $db_user already exists';
            END IF;
        END
        \$\$;

        -- Create database if it doesn't exist
        SELECT 'CREATE DATABASE $db_name OWNER $db_user'
        WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '$db_name')\gexec

        -- Grant all privileges
        GRANT ALL PRIVILEGES ON DATABASE $db_name TO $db_user;
EOSQL
}

# Create databases for each service
create_db_and_user "${KEYCLOAK_DB_NAME:-keycloak}" "${KEYCLOAK_DB_USER:-keycloakuser}" "${KEYCLOAK_DB_PASSWORD:-kcpass}"
create_db_and_user "${GITEA_DB_NAME:-gitea}" "${GITEA_DB_USER:-gituser}" "${GITEA_DB_PASSWORD:-giteapass}"
create_db_and_user "${GERRIT_DB_NAME:-gerritdb}" "${GERRIT_DB_USER:-gerrituser}" "${GERRIT_DB_PASSWORD:-gerritpass}"
create_db_and_user "${NEXTCLOUD_DB_NAME:-nextcloud}" "${NEXTCLOUD_DB_USER:-ncuser}" "${NEXTCLOUD_DB_PASSWORD:-ncpass}"

echo "Database initialization completed successfully!"
