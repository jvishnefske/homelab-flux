# Azure Entra ID Quick Start Guide

Quick reference for adding "Sign in with Microsoft" to Keycloak.

## Step 1: Azure Portal Setup (5 minutes)

1. **Go to Azure Portal**: https://portal.azure.com
2. **Navigate to**: Azure Active Directory → App registrations → New registration
3. **Fill in**:
   - Name: `Keycloak - vishnefske.com`
   - Account types: Choose based on your needs
   - Redirect URI: `https://auth.vishnefske.com/realms/vishnefske/broker/azure/endpoint`
4. **Click Register**

5. **Copy these values** (you'll need them):
   ```
   Application (client) ID: ________________
   Directory (tenant) ID: ________________
   ```

6. **Create Client Secret**:
   - Go to: Certificates & secrets → New client secret
   - Description: `Keycloak Integration`
   - Copy the **Value** (shown only once!):
   ```
   Client Secret: ________________
   ```

7. **Grant Permissions**:
   - Go to: API permissions → Grant admin consent
   - Click "Yes"

## Step 2: Configure Keycloak (2 options)

### Option A: Via Web UI (Recommended)

1. Login to https://auth.vishnefske.com
2. Select "vishnefske" realm
3. Identity Providers → Add provider → OpenID Connect v1.0
4. Configure:
   - **Alias**: `azure`
   - **Display Name**: `Sign in with Microsoft`
   - **Discovery Endpoint**: `https://login.microsoftonline.com/{tenant-id}/v2.0/.well-known/openid-configuration`
   - **Client ID**: Your Application ID from Azure
   - **Client Secret**: Your Client Secret from Azure
   - **Default Scopes**: `openid profile email`
5. Save

### Option B: Via Configuration Files (GitOps)

1. **Edit `.env`** - Uncomment and fill in:
   ```bash
   AZURE_TENANT_ID=your-tenant-id
   AZURE_CLIENT_ID=your-client-id
   AZURE_CLIENT_SECRET=your-client-secret
   ```

2. **Add to realm JSON** - Copy from `keycloak-azure-snippet.json`:
   ```bash
   # Fix permissions first
   sudo chown -R $USER:$USER /home/j/vishnefske.com/services/keycloak
   
   # Edit the realm JSON
   nano /home/j/vishnefske.com/services/keycloak/imports/vishnefske-realm.json
   ```
   
   Add the `identityProviders` and `identityProviderMappers` sections from the snippet file.

3. **Restart Keycloak**:
   ```bash
   cd /home/j/vishnefske.com/services
   docker-compose restart keycloak
   ```

## Step 3: Test (2 minutes)

1. Open incognito browser
2. Go to: https://auth.vishnefske.com/realms/vishnefske/account
3. Click "Sign in with Microsoft"
4. Login with your Azure credentials
5. ✅ Success!

## Common Issues

**"Invalid redirect_uri"**
- Check redirect URI is exact: `https://auth.vishnefske.com/realms/vishnefske/broker/azure/endpoint`
- Verify alias is `azure` in Keycloak

**"AADSTS50011: Reply URL does not match"**
- Ensure no trailing slashes in redirect URI
- Check case sensitivity

**Email not syncing**
- Verify API permissions include `email` scope
- Check admin consent was granted

## File Reference

- Detailed guide: `AZURE_ENTRA_SETUP.md`
- Configuration snippet: `keycloak-azure-snippet.json`
- Environment variables: `.env`
- Docker config: `docker-compose.yml`

## Need Help?

See the comprehensive guide: `AZURE_ENTRA_SETUP.md`
