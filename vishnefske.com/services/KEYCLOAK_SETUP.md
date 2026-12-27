# Keycloak SSO Setup Guide

Complete guide for provisioning Keycloak authentication server for vishnefske.com services.

## Overview

Keycloak provides:
- **Single Sign-On (SSO)** across all services (Gitea, Gerrit, Nextcloud, Jenkins)
- **Centralized user management**
- **OAuth2/OpenID Connect** authentication
- **Multi-factor authentication (MFA/2FA)**
- **Social login** (Google, GitHub, etc.)
- **Fine-grained access control**

## Quick Start

### 1. Install the Realm Configuration

```bash
# Fix permissions (keycloak directory owned by root)
sudo chown -R $USER:$USER /home/j/vishnefske.com/services/keycloak

# Move the realm configuration file
sudo mv /tmp/vishnefske-realm.json /home/j/vishnefske.com/services/keycloak/imports/

# Verify the file
ls -l /home/j/vishnefske.com/services/keycloak/imports/
```

### 2. Configure Client Secrets

Before starting Keycloak, you need to generate secure client secrets:

```bash
# Generate random secrets
openssl rand -hex 32  # For gitea
openssl rand -hex 32  # For gerrit
openssl rand -hex 32  # For nextcloud
openssl rand -hex 32  # For jenkins
```

Edit `services/keycloak/imports/vishnefske-realm.json` and replace `**********` with the generated secrets:

```json
{
  "clientId": "gitea",
  "secret": "your-generated-secret-here"
}
```

**IMPORTANT**: Keep these secrets secure! You'll need them when configuring each service.

### 3. Configure SMTP (Optional but Recommended)

Edit `services/.env` and uncomment/configure SMTP settings:

```bash
# For Gmail (requires App Password with 2FA enabled)
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_FROM=noreply@vishnefske.com
SMTP_USER=your-email@gmail.com
SMTP_PASSWORD=your-app-password
```

**Gmail App Password Setup:**
1. Enable 2FA on your Google account
2. Go to: https://myaccount.google.com/apppasswords
3. Generate app password for "Mail"
4. Use the 16-character password in `.env`

**Alternative SMTP Providers:**
- **SendGrid**: `smtp.sendgrid.net:587`
- **Mailgun**: `smtp.mailgun.org:587`
- **Amazon SES**: `email-smtp.us-east-1.amazonaws.com:587`
- **Self-hosted**: Your mail server address

### 4. Start Keycloak

```bash
cd /home/j/vishnefske.com/services

# Start PostgreSQL first
docker-compose up -d postgres_db

# Wait for PostgreSQL to be healthy (check with docker ps)
# Then start Keycloak
docker-compose up -d keycloak

# Watch the logs to see realm import
docker logs -f keycloak
```

You should see:
```
Importing realm from file: /opt/keycloak/data/import/vishnefske-realm.json
...
Realm 'vishnefske' imported successfully
```

### 5. Access Keycloak

**Admin Console**: https://auth.vishnefske.com

**Login Credentials** (from `.env`):
- Username: `admin`
- Password: `kcadmin` (change this in `.env` before starting!)

## Pre-configured Realm Details

### Realm: `vishnefske`

**Default Users:**
1. **admin** - Full administrator access
   - Email: admin@vishnefske.com
   - Password: `Admin123!` (temporary, must change on first login)
   - Roles: admin, developer, user

2. **developer** - Developer access
   - Email: developer@vishnefske.com
   - Password: `Dev123!` (temporary, must change on first login)
   - Roles: developer, user

### Groups

- **/administrators** - Full access to all services
- **/developers** - Access to code repositories and CI/CD
- **/users** - Basic user access

### Roles

- **admin** - Administrator role
- **developer** - Developer role with code repository access
- **user** - Regular user role

### Pre-configured Clients

All clients are configured with OAuth2/OpenID Connect:

#### 1. Gitea (`git2.vishnefske.com`)
- **Client ID**: `gitea`
- **Redirect URI**: `https://git2.vishnefske.com/user/oauth2/keycloak/callback`
- **Scopes**: profile, email, roles, groups

#### 2. Gerrit (`git.vishnefske.com`)
- **Client ID**: `gerrit`
- **Redirect URI**: `https://git.vishnefske.com/oauth`
- **Scopes**: profile, email, roles

#### 3. Nextcloud (`cloud.vishnefske.com`)
- **Client ID**: `nextcloud`
- **Redirect URI**: `https://cloud.vishnefske.com/*`
- **Scopes**: profile, email, roles

#### 4. Jenkins (`ci.vishnefske.com`)
- **Client ID**: `jenkins`
- **Redirect URI**: `https://ci.vishnefske.com/securityRealm/finishLogin`
- **Scopes**: profile, email, roles

## Integrating Services with Keycloak

### Gitea Configuration

1. Login to Gitea as admin
2. Go to: Site Administration � Authentication Sources
3. Add new source:
   - **Type**: OAuth2
   - **Provider**: OpenID Connect
   - **Client ID**: `gitea`
   - **Client Secret**: (from vishnefske-realm.json)
   - **OpenID Connect Auto Discovery URL**: `https://auth.vishnefske.com/realms/vishnefske/.well-known/openid-configuration`
   - **Additional Scopes**: `profile email groups`

Or add to Gitea's `app.ini`:
```ini
[openid]
ENABLE_OPENID_SIGNIN = true
ENABLE_OPENID_SIGNUP = true

[oauth2_client]
REGISTER_EMAIL_CONFIRM = false
ENABLE_AUTO_REGISTRATION = true
USERNAME = preferred_username
UPDATE_AVATAR = true
ACCOUNT_LINKING = login
```

### Gerrit Configuration

Add to `gerrit.config`:
```ini
[auth]
    type = OAUTH
    gitBasicAuthPolicy = HTTP

[plugin "gerrit-oauth-provider-generic-oauth"]
    client-id = gerrit
    client-secret = your-gerrit-client-secret
    authorize-url = https://auth.vishnefske.com/realms/vishnefske/protocol/openid-connect/auth
    token-url = https://auth.vishnefske.com/realms/vishnefske/protocol/openid-connect/token
    user-info-url = https://auth.vishnefske.com/realms/vishnefske/protocol/openid-connect/userinfo
    scope = openid profile email
```

### Nextcloud Configuration

Install the "Social Login" app, then configure:

1. Settings � Social Login
2. Add "Custom OpenID Connect"
   - **Provider name**: Keycloak
   - **Client ID**: `nextcloud`
   - **Client Secret**: (from vishnefske-realm.json)
   - **Authorize URL**: `https://auth.vishnefske.com/realms/vishnefske/protocol/openid-connect/auth`
   - **Token URL**: `https://auth.vishnefske.com/realms/vishnefske/protocol/openid-connect/token`
   - **User Info URL**: `https://auth.vishnefske.com/realms/vishnefske/protocol/openid-connect/userinfo`

### Jenkins Configuration

1. Install "OpenId Connect Authentication" plugin
2. Manage Jenkins � Configure Global Security
3. Security Realm: "Login with Openid Connect"
   - **Client ID**: `jenkins`
   - **Client Secret**: (from vishnefske-realm.json)
   - **Configuration Mode**: Automatic
   - **Well-known endpoint**: `https://auth.vishnefske.com/realms/vishnefske/.well-known/openid-configuration`
   - **User name field**: `preferred_username`
   - **Full name field**: `name`
   - **Email field**: `email`
   - **Groups field**: `groups`

## Managing Users

### Via Web UI

1. Login to https://auth.vishnefske.com
2. Select "vishnefske" realm
3. Users � Add User
4. Set email, first/last name
5. Credentials � Set Password (set "Temporary" to require password change)
6. Role Mappings � Assign roles
7. Groups � Join groups

### Via Realm JSON (GitOps)

Edit `services/keycloak/imports/vishnefske-realm.json`:

```json
{
  "users": [
    {
      "username": "newuser",
      "enabled": true,
      "emailVerified": false,
      "email": "newuser@vishnefske.com",
      "firstName": "New",
      "lastName": "User",
      "credentials": [
        {
          "type": "password",
          "value": "TempPassword123!",
          "temporary": true
        }
      ],
      "realmRoles": ["user"],
      "groups": ["/users"]
    }
  ]
}
```

Then restart Keycloak:
```bash
docker-compose restart keycloak
```

**Note**: Changes to existing users via JSON may not be imported. Use the web UI or Keycloak API for updates.

## Security Best Practices

### 1. Change Default Passwords

```bash
# Update .env BEFORE first start
KEYCLOAK_ADMIN_PASSWORD=<strong-random-password>
POSTGRES_ROOT_PASSWORD=<strong-random-password>
```

### 2. Enable 2FA/MFA

In Keycloak Admin Console:
1. Authentication � Required Actions
2. Enable "Configure OTP"
3. Make it default for new users

For specific users:
1. Users � Select User
2. Credentials � Configure OTP

### 3. Password Policy

Already configured in realm:
- Minimum 8 characters
- At least 1 uppercase letter
- Cannot be username
- Expires after 365 days

Customize in: Realm Settings � Security Defenses � Password Policy

### 4. Brute Force Protection

Already enabled:
- Max 5 failed login attempts
- 15-minute lockout
- Increases with repeated failures

Configure in: Realm Settings � Security Defenses � Brute Force Detection

### 5. Session Management

Default settings:
- SSO Session Idle: 30 minutes
- SSO Session Max: 10 hours
- Client Session Idle: 30 minutes
- Client Session Max: 10 hours

Customize in: Realm Settings � Sessions

### 6. Enable HTTPS in Production

Update docker-compose.yml for production:

```yaml
keycloak:
  command:
    - start  # Remove 'dev' mode
    - --import-realm
  environment:
    KC_HOSTNAME_STRICT: "true"
    KC_PROXY: edge  # Trust Traefik's SSL
    KC_HTTP_ENABLED: "true"
```

### 7. Backup Configuration

```bash
# Export realm configuration
docker exec keycloak /opt/keycloak/bin/kc.sh export \
  --dir /tmp/export \
  --realm vishnefske \
  --users realm_file

# Copy to host
docker cp keycloak:/tmp/export/vishnefske-realm.json \
  /home/j/backups/keycloak/

# Commit to Git (without sensitive data)
git add services/keycloak/imports/
git commit -m "update Keycloak realm configuration"
```

## Monitoring and Logs

### View Logs

```bash
# Real-time logs
docker logs -f keycloak

# Search for errors
docker logs keycloak 2>&1 | grep -i error

# Search for login attempts
docker logs keycloak 2>&1 | grep "LOGIN"
```

### Health Check

```bash
# Check health status
docker inspect keycloak | jq '.[0].State.Health'

# Manual health check
curl -f http://localhost:8080/health/ready
```

### Events and Audit Logs

Already enabled in realm. View in Keycloak Admin:
- Events � Login Events (user login/logout/errors)
- Events � Admin Events (configuration changes)

Export events:
1. Realm Settings � Events
2. Configure listeners (database, syslog, etc.)

## Troubleshooting

### Realm not importing

```bash
# Check file permissions
ls -l /home/j/vishnefske.com/services/keycloak/imports/

# Should see the mount inside container
docker exec keycloak ls -l /opt/keycloak/data/import/

# Check logs for import errors
docker logs keycloak | grep -i import
```

### Cannot access admin console

```bash
# Check if Keycloak is running
docker ps | grep keycloak

# Check health
docker inspect keycloak | jq '.[0].State.Health'

# Verify Traefik routing
docker logs traefik | grep keycloak

# Test direct access (from host)
curl -I http://localhost:8080
```

### SMTP not working

```bash
# Test SMTP credentials
docker exec keycloak curl -v smtp://smtp.gmail.com:587

# Check Keycloak logs for SMTP errors
docker logs keycloak | grep -i smtp

# Send test email from Keycloak
# Go to: Realm Settings � Email � Test Connection
```

### Database connection issues

```bash
# Check PostgreSQL is healthy
docker ps | grep postgres_db

# Verify database exists
docker exec postgres_db psql -U root -d postgres -c "\l" | grep keycloak

# Check Keycloak can connect
docker logs keycloak | grep -i "database"
```

### Client authentication failing

1. Verify client secret matches in both Keycloak and the service
2. Check redirect URIs are exact matches
3. Verify realm name is correct: `vishnefske`
4. Check logs in both Keycloak and the service

## Advanced Configuration

### Adding Social Login

#### Google Login

1. Create OAuth credentials: https://console.cloud.google.com/apis/credentials
2. In Keycloak: Identity Providers � Google
3. Add Client ID and Secret from Google
4. Configure authorized redirect URI: `https://auth.vishnefske.com/realms/vishnefske/broker/google/endpoint`

#### GitHub Login

1. Create OAuth App: https://github.com/settings/developers
2. In Keycloak: Identity Providers � GitHub
3. Add Client ID and Secret from GitHub
4. Configure authorization callback URL: `https://auth.vishnefske.com/realms/vishnefske/broker/github/endpoint`

#### Azure/Microsoft Login (Entra ID)

For "Sign in with Microsoft" using Azure Entra ID:

**See comprehensive guide**: `AZURE_ENTRA_SETUP.md`
**Quick start**: `AZURE_QUICKSTART.md`
**Configuration snippet**: `keycloak-azure-snippet.json`

**Quick summary**:
1. Register app in Azure Portal: https://portal.azure.com
2. Get Application ID, Tenant ID, and Client Secret
3. Configure in Keycloak: Identity Providers � OpenID Connect
4. Set discovery endpoint: `https://login.microsoftonline.com/{tenant-id}/v2.0/.well-known/openid-configuration`
5. Add to `.env`: `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`

### Custom Themes

Create custom theme directory:
```bash
mkdir -p services/keycloak/themes/vishnefske/{login,account,email}
```

Mount in docker-compose.yml:
```yaml
volumes:
  - ./keycloak/themes:/opt/keycloak/themes:z
```

Set in realm: Realm Settings � Themes

### User Federation (LDAP/Active Directory)

1. User Federation � Add provider � ldap
2. Configure connection settings
3. Map attributes (username, email, first/last name)
4. Sync users

### Fine-grained Authorization

For advanced role-based access control:
1. Clients � Select client � Authorization
2. Enable authorization
3. Create resources, scopes, and policies
4. Define permissions

## API Access

### Get Access Token

```bash
curl -X POST "https://auth.vishnefske.com/realms/vishnefske/protocol/openid-connect/token" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "username=admin" \
  -d "password=Admin123!" \
  -d "grant_type=password" \
  -d "client_id=admin-cli"
```

### Create User via API

```bash
# Get admin token first
TOKEN=$(curl -s -X POST "https://auth.vishnefske.com/realms/vishnefske/protocol/openid-connect/token" \
  -d "username=admin" \
  -d "password=Admin123!" \
  -d "grant_type=password" \
  -d "client_id=admin-cli" | jq -r '.access_token')

# Create user
curl -X POST "https://auth.vishnefske.com/admin/realms/vishnefske/users" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "username": "newuser",
    "email": "newuser@vishnefske.com",
    "enabled": true,
    "firstName": "New",
    "lastName": "User",
    "credentials": [{
      "type": "password",
      "value": "TempPass123!",
      "temporary": true
    }]
  }'
```

## Production Deployment Checklist

- [ ] Change all default passwords in `.env`
- [ ] Generate and configure secure client secrets
- [ ] Configure SMTP for email verification
- [ ] Enable 2FA for admin accounts
- [ ] Switch from `start-dev` to `start` mode
- [ ] Configure backup strategy (see BACKUP_README.md)
- [ ] Set up monitoring and alerts
- [ ] Review and customize password policy
- [ ] Configure session timeouts
- [ ] Enable and review audit logs
- [ ] Test all service integrations
- [ ] Document service-specific client secrets securely
- [ ] Configure realm backup exports

## References

- Keycloak Documentation: https://www.keycloak.org/documentation
- OpenID Connect Spec: https://openid.net/connect/
- OAuth 2.0 Spec: https://oauth.net/2/
- Keycloak Admin API: https://www.keycloak.org/docs-api/latest/rest-api/
