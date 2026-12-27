# Azure Entra ID Integration with Keycloak

Complete guide for enabling "Sign in with Microsoft" using Azure Entra ID (formerly Azure Active Directory) as an identity provider in Keycloak.

## Overview

This integration allows users to:
- Sign in with their Microsoft/Azure accounts
- Use existing organizational identities
- Leverage Azure's security features (conditional access, MFA, etc.)
- Automatically provision users from Azure into your services

## Prerequisites

- Azure account with Entra ID (formerly Azure AD) access
- Keycloak running at https://auth.vishnefske.com
- Admin access to both Azure Portal and Keycloak

## Part 1: Azure Entra ID Configuration

### Step 1: Register Application in Azure

1. **Login to Azure Portal**
   - Go to: https://portal.azure.com
   - Sign in with your Azure account

2. **Navigate to App Registrations**
   - Search for "Azure Active Directory" or "Microsoft Entra ID"
   - Click "App registrations" in the left menu
   - Click "+ New registration"

3. **Register the Application**
   - **Name**: `Keycloak - vishnefske.com`
   - **Supported account types**: Choose one:
     - "Accounts in this organizational directory only" (Single tenant - for your org only)
     - "Accounts in any organizational directory" (Multi-tenant - any Azure AD org)
     - "Accounts in any organizational directory and personal Microsoft accounts" (includes personal @outlook.com, @hotmail.com)
   - **Redirect URI**:
     - Platform: `Web`
     - URI: `https://auth.vishnefske.com/realms/vishnefske/broker/azure/endpoint`
   - Click **Register**

4. **Note Down Key Information**
   After registration, you'll see the app overview. Copy these values:

   ```
   Application (client) ID: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
   Directory (tenant) ID: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
   ```

   Save these values - you'll need them for Keycloak configuration.

### Step 2: Create Client Secret

1. **Go to Certificates & secrets**
   - In your app registration, click "Certificates & secrets" in the left menu
   - Click "+ New client secret"

2. **Create Secret**
   - **Description**: `Keycloak Integration`
   - **Expires**: Choose duration (recommended: 24 months)
   - Click **Add**

3. **Copy the Secret Value**
   - **IMPORTANT**: Copy the **Value** immediately (not the Secret ID)
   - This is shown only once - if you lose it, you'll need to create a new secret

   ```
   Secret Value: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
   ```

### Step 3: Configure API Permissions

1. **Go to API permissions**
   - In your app registration, click "API permissions"
   - The following permission should already be added by default:
     - `User.Read` (Microsoft Graph)

2. **Add Additional Permissions** (if needed)
   - Click "+ Add a permission"
   - Select "Microsoft Graph"
   - Select "Delegated permissions"
   - Add these permissions:
     - `User.Read` (usually already present)
     - `email`
     - `openid`
     - `profile`
   - Click "Add permissions"

3. **Grant Admin Consent** (if using organizational directory)
   - Click "Grant admin consent for [Your Organization]"
   - Click "Yes" to confirm
   - All permissions should now show green checkmarks

### Step 4: Configure Token Configuration (Optional but Recommended)

1. **Go to Token configuration**
   - Click "Token configuration" in the left menu
   - Click "+ Add optional claim"

2. **Add ID Token Claims**
   - Token type: `ID`
   - Select these claims:
     - `email`
     - `family_name`
     - `given_name`
     - `upn` (User Principal Name)
   - Check "Turn on the Microsoft Graph profile permission"
   - Click "Add"

3. **Add Access Token Claims** (same as above)
   - Token type: `Access`
   - Add the same claims

### Step 5: Note Your Endpoint Information

Azure Entra ID endpoints follow this pattern:

**For Single Tenant:**
- Authorization URL: `https://login.microsoftonline.com/{tenant-id}/oauth2/v2.0/authorize`
- Token URL: `https://login.microsoftonline.com/{tenant-id}/oauth2/v2.0/token`
- Logout URL: `https://login.microsoftonline.com/{tenant-id}/oauth2/v2.0/logout`

**For Multi-Tenant:**
- Authorization URL: `https://login.microsoftonline.com/common/oauth2/v2.0/authorize`
- Token URL: `https://login.microsoftonline.com/common/oauth2/v2.0/token`
- Logout URL: `https://login.microsoftonline.com/common/oauth2/v2.0/logout`

Replace `{tenant-id}` with your Directory (tenant) ID from Step 1.

## Part 2: Keycloak Configuration

### Option A: Configure via Web UI (Recommended for First Time)

1. **Login to Keycloak Admin Console**
   - URL: https://auth.vishnefske.com
   - Login as admin

2. **Select the Vishnefske Realm**
   - Click the dropdown at top-left (currently shows "master")
   - Select "vishnefske"

3. **Add Identity Provider**
   - Click "Identity Providers" in the left menu
   - Click "Add provider" dropdown
   - Select "OpenID Connect v1.0"

4. **Configure Provider**

   **General Settings:**
   - **Alias**: `azure` (must match the redirect URI in Azure)
   - **Display Name**: `Sign in with Microsoft`
   - **Enabled**: ON

   **OpenID Connect Settings:**
   - **Discovery Endpoint**:
     - Single tenant: `https://login.microsoftonline.com/{tenant-id}/v2.0/.well-known/openid-configuration`
     - Multi-tenant: `https://login.microsoftonline.com/common/v2.0/.well-known/openid-configuration`
   - **Client ID**: Your Application (client) ID from Azure
   - **Client Secret**: Your Client Secret value from Azure

   **Advanced Settings (scroll down):**
   - **Default Scopes**: `openid profile email`
   - **Prompt**: `login` (forces user to re-authenticate)
   - **Accepts prompt=none forward from client**: OFF
   - **Validate Signatures**: ON
   - **Use JWKS URL**: ON

   **User Attribute Mapping:**
   - Click "Mappers" tab after saving
   - Add mappers for user attributes (see below)

5. **Click Save**

6. **Configure User Attribute Mappers**

   After saving the identity provider, click the "Mappers" tab and add these mappers:

   **Email Mapper:**
   - Name: `email`
   - Sync Mode Override: `import`
   - Mapper Type: `Attribute Importer`
   - Claim: `email`
   - User Attribute Name: `email`

   **First Name Mapper:**
   - Name: `firstName`
   - Sync Mode Override: `import`
   - Mapper Type: `Attribute Importer`
   - Claim: `given_name`
   - User Attribute Name: `firstName`

   **Last Name Mapper:**
   - Name: `lastName`
   - Sync Mode Override: `import`
   - Mapper Type: `Attribute Importer`
   - Claim: `family_name`
   - User Attribute Name: `lastName`

   **Username Mapper:**
   - Name: `username`
   - Sync Mode Override: `import`
   - Mapper Type: `Attribute Importer`
   - Claim: `preferred_username`
   - User Attribute Name: `username`

7. **Test the Integration**
   - Open an incognito/private browser window
   - Go to: https://auth.vishnefske.com/realms/vishnefske/account
   - You should see "Sign in with Microsoft" button
   - Click it and test the Azure login flow

### Option B: Configure via Realm JSON (GitOps)

**1. Add Azure configuration to your realm JSON:**

Add this to the `identityProviders` array in `services/keycloak/imports/vishnefske-realm.json`:

```json
{
  "alias": "azure",
  "displayName": "Sign in with Microsoft",
  "providerId": "oidc",
  "enabled": true,
  "updateProfileFirstLoginMode": "on",
  "trustEmail": true,
  "storeToken": false,
  "addReadTokenRoleOnCreate": false,
  "authenticateByDefault": false,
  "linkOnly": false,
  "firstBrokerLoginFlowAlias": "first broker login",
  "config": {
    "clientId": "${env.AZURE_CLIENT_ID}",
    "clientSecret": "${env.AZURE_CLIENT_SECRET}",
    "tokenUrl": "https://login.microsoftonline.com/${env.AZURE_TENANT_ID}/oauth2/v2.0/token",
    "authorizationUrl": "https://login.microsoftonline.com/${env.AZURE_TENANT_ID}/oauth2/v2.0/authorize",
    "logoutUrl": "https://login.microsoftonline.com/${env.AZURE_TENANT_ID}/oauth2/v2.0/logout",
    "userInfoUrl": "https://graph.microsoft.com/oidc/userinfo",
    "issuer": "https://login.microsoftonline.com/${env.AZURE_TENANT_ID}/v2.0",
    "jwksUrl": "https://login.microsoftonline.com/${env.AZURE_TENANT_ID}/discovery/v2.0/keys",
    "validateSignature": "true",
    "useJwksUrl": "true",
    "defaultScope": "openid profile email",
    "prompt": "login",
    "backchannelSupported": "false",
    "disableUserInfo": "false",
    "acceptsPromptNoneForwardFromClient": "false",
    "syncMode": "IMPORT"
  }
}
```

**Note**: If `identityProviders` doesn't exist in your realm JSON, add it as a top-level key:

```json
{
  "realm": "vishnefske",
  "enabled": true,
  ...
  "identityProviders": [
    {
      "alias": "azure",
      ...
    }
  ],
  ...
}
```

**2. Add attribute mappers:**

Also add this `identityProviderMappers` array to your realm JSON:

```json
{
  "identityProviderMappers": [
    {
      "name": "azure-email",
      "identityProviderAlias": "azure",
      "identityProviderMapper": "oidc-user-attribute-idp-mapper",
      "config": {
        "claim": "email",
        "user.attribute": "email",
        "syncMode": "INHERIT"
      }
    },
    {
      "name": "azure-firstName",
      "identityProviderAlias": "azure",
      "identityProviderMapper": "oidc-user-attribute-idp-mapper",
      "config": {
        "claim": "given_name",
        "user.attribute": "firstName",
        "syncMode": "INHERIT"
      }
    },
    {
      "name": "azure-lastName",
      "identityProviderAlias": "azure",
      "identityProviderMapper": "oidc-user-attribute-idp-mapper",
      "config": {
        "claim": "family_name",
        "user.attribute": "lastName",
        "syncMode": "INHERIT"
      }
    },
    {
      "name": "azure-username",
      "identityProviderAlias": "azure",
      "identityProviderMapper": "oidc-username-idp-mapper",
      "config": {
        "template": "${CLAIM.email}",
        "syncMode": "INHERIT"
      }
    }
  ]
}
```

**3. Update environment variables:**

Add to `services/.env`:

```bash
# Azure Entra ID Configuration
AZURE_TENANT_ID=your-tenant-id-here
AZURE_CLIENT_ID=your-client-id-here
AZURE_CLIENT_SECRET=your-client-secret-here
```

**4. Update docker-compose.yml:**

Add Azure environment variables to the Keycloak service:

```yaml
keycloak:
  environment:
    # ... existing variables ...
    # Azure Entra ID
    AZURE_TENANT_ID: ${AZURE_TENANT_ID}
    AZURE_CLIENT_ID: ${AZURE_CLIENT_ID}
    AZURE_CLIENT_SECRET: ${AZURE_CLIENT_SECRET}
```

**5. Restart Keycloak:**

```bash
cd /home/j/vishnefske.com/services
docker-compose restart keycloak
```

## Part 3: Testing the Integration

### Test User Login Flow

1. **Open Incognito/Private Browser Window**
   - This ensures you're testing with a clean session

2. **Navigate to Keycloak Account Console**
   - URL: https://auth.vishnefske.com/realms/vishnefske/account

3. **Look for Azure Login Button**
   - You should see "Sign in with Microsoft" button
   - Click it

4. **Microsoft Login Page**
   - You'll be redirected to Microsoft login
   - Enter your Azure credentials
   - Complete any MFA if required

5. **Grant Consent** (first time only)
   - Microsoft will ask you to consent to sharing profile information
   - Click "Accept"

6. **Redirected to Keycloak**
   - You should be logged into the Keycloak account console
   - Your Azure profile information should be populated

7. **Check User in Keycloak**
   - In Keycloak Admin Console
   - Go to Users
   - You should see the newly created user
   - Check the "Identity Provider Links" tab to see the Azure connection

### Test Service Login (e.g., Gitea)

1. **Go to Gitea**
   - URL: https://git2.vishnefske.com

2. **Click SSO Login**
   - Should redirect to Keycloak

3. **Click "Sign in with Microsoft"**
   - Login with Azure credentials

4. **Successfully Logged In**
   - You should be logged into Gitea with your Azure identity

## Advanced Configuration

### Force Azure Login for Specific Domains

If you want to automatically redirect users with specific email domains to Azure:

1. **Create Authentication Flow**
   - Authentication → Flows
   - Copy "Browser" flow
   - Add "Identity Provider Redirector" execution

2. **Configure Redirector**
   - Alias: `azure`
   - Default Identity Provider: `azure`

3. **Set as Default**
   - Realm Settings → Security Defenses
   - Browser Flow: Select your custom flow

### Sync Azure Groups to Keycloak Roles

To map Azure AD groups to Keycloak roles:

1. **Configure Azure to Send Group Claims**
   - In Azure App Registration → Token configuration
   - Add groups claim to ID and Access tokens

2. **Add Group Mapper in Keycloak**
   - Identity Provider → azure → Mappers
   - Add mapper:
     - Name: `azure-groups`
     - Mapper Type: `Attribute Importer`
     - Claim: `groups`
     - User Attribute Name: `azure_groups`

3. **Create Role Mapper**
   - Clients → [your client] → Client Scopes → Dedicated → Mappers
   - Add mapper to transform groups to roles

### Conditional Access Policies

In Azure Entra ID, you can configure:
- MFA requirements
- Device compliance requirements
- IP address restrictions
- Risk-based access policies

These policies will automatically apply to Keycloak logins through Azure.

## Troubleshooting

### "Invalid redirect_uri" Error

**Problem**: Azure returns error about redirect URI

**Solution**:
1. Verify redirect URI in Azure exactly matches:
   ```
   https://auth.vishnefske.com/realms/vishnefske/broker/azure/endpoint
   ```
2. Check the "alias" in Keycloak matches (should be `azure`)
3. Ensure URI is added to "Web" platform, not "SPA"

### "AADSTS50011: Reply URL does not match"

**Problem**: Redirect URL mismatch

**Solution**:
1. In Azure Portal → App Registration → Authentication
2. Verify the redirect URI is exact (case-sensitive)
3. Ensure there are no trailing slashes
4. Check if you're using the correct realm name

### User Email Not Syncing

**Problem**: User created but email is missing

**Solution**:
1. Check Azure API permissions include `email` scope
2. Verify admin consent has been granted
3. Add email mapper in Keycloak (see mappers section above)
4. Check Token configuration in Azure includes email claim

### "AADSTS700016: Application not found"

**Problem**: Client ID not recognized

**Solution**:
1. Double-check the Application (client) ID in .env
2. Ensure you copied the Application ID, not Object ID
3. Verify the application is in the correct tenant

### Token Validation Fails

**Problem**: Signature validation errors

**Solution**:
1. Ensure "Validate Signatures" is enabled in Keycloak
2. Check "Use JWKS URL" is enabled
3. Verify the issuer URL matches your tenant:
   ```
   https://login.microsoftonline.com/{tenant-id}/v2.0
   ```

### Users Can't Login After Password Change

**Problem**: Azure password changed, Keycloak login fails

**Solution**:
- This is normal - Azure tokens are time-limited
- User should logout and login again
- Set appropriate session timeouts in Keycloak

### Testing Connection

Test the OpenID Connect discovery endpoint:

```bash
# Single tenant
curl https://login.microsoftonline.com/{tenant-id}/v2.0/.well-known/openid-configuration

# Multi-tenant
curl https://login.microsoftonline.com/common/v2.0/.well-known/openid-configuration
```

Should return JSON with endpoints and configuration.

## Security Considerations

### 1. Use Single Tenant When Possible
- More secure than multi-tenant
- Only your organization can login
- Better audit trail

### 2. Enable Token Validation
- Always validate signatures
- Use JWKS URL for key rotation
- Set appropriate token lifetimes

### 3. Configure Conditional Access
- Require MFA for sensitive services
- Restrict by location/IP
- Require compliant devices

### 4. Review Permissions Regularly
- Only grant necessary API permissions
- Review which claims are shared
- Audit admin consent grants

### 5. Rotate Client Secrets
- Set expiration (12-24 months)
- Rotate before expiration
- Update .env and restart Keycloak

### 6. Monitor Azure AD Logs
- Review sign-in logs in Azure Portal
- Check for unusual activity
- Set up alerts for suspicious logins

### 7. Use Federated Logout
- Logging out of Keycloak should logout of Azure
- Configure logout URL properly
- Test the full logout flow

## Export Configuration for GitOps

After configuring via UI, export the identity provider config:

```bash
# Export realm including identity providers
docker exec keycloak /opt/keycloak/bin/kc.sh export \
  --dir /tmp/export \
  --realm vishnefske \
  --users skip

# Copy to host
docker cp keycloak:/tmp/export/vishnefske-realm.json /home/j/backups/

# Extract just the identity provider configuration
cat /home/j/backups/vishnefske-realm.json | \
  jq '.identityProviders[] | select(.alias == "azure")' > azure-idp.json
```

## Multi-Tenant vs Single Tenant

### Single Tenant (Recommended for Organizations)
**Use when:** Only your organization's users should login

**Configuration:**
- Tenant ID: Your specific tenant ID
- Account types: "Accounts in this organizational directory only"
- More secure and controlled

### Multi-Tenant (For Public Services)
**Use when:** Any Microsoft account should be able to login

**Configuration:**
- Tenant ID: `common`
- Account types: "Accounts in any organizational directory and personal Microsoft accounts"
- Less restrictive

### Multiple Azure Instances

To support multiple Azure tenants (e.g., for partner organizations):

1. Create separate identity providers in Keycloak:
   - `azure-org1`, `azure-org2`, etc.
2. Each with different tenant IDs
3. Users will see multiple "Sign in with [Organization]" buttons

## Quick Reference

### Azure Portal URLs
- App Registrations: https://portal.azure.com/#blade/Microsoft_AAD_IAM/ActiveDirectoryMenuBlade/RegisteredApps
- Entra ID Overview: https://portal.azure.com/#blade/Microsoft_AAD_IAM/ActiveDirectoryMenuBlade/Overview

### Keycloak URLs
- Admin Console: https://auth.vishnefske.com
- Realm Account: https://auth.vishnefske.com/realms/vishnefske/account
- Identity Providers: https://auth.vishnefske.com/admin/master/console/#/vishnefske/identity-providers

### Important Values
```bash
# From Azure
Application (client) ID: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
Directory (tenant) ID: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
Client Secret: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# For Keycloak
Redirect URI: https://auth.vishnefske.com/realms/vishnefske/broker/azure/endpoint
Provider Alias: azure
```

## Next Steps

After configuring Azure Entra ID:

1.  Test the login flow end-to-end
2.  Configure attribute mappers for proper user info sync
3.  Set up group/role mappings if needed
4.  Configure conditional access policies in Azure
5.  Export configuration to realm JSON for GitOps
6.  Document client secret location securely
7.  Set calendar reminder for secret rotation
8.  Test logout flow
9.  Configure session timeouts
10.  Train users on the new login method

## Support and Resources

- **Azure Entra ID Documentation**: https://learn.microsoft.com/en-us/azure/active-directory/
- **Keycloak Identity Brokering**: https://www.keycloak.org/docs/latest/server_admin/#_identity_broker
- **Microsoft Identity Platform**: https://learn.microsoft.com/en-us/azure/active-directory/develop/
- **OAuth 2.0 in Azure AD**: https://learn.microsoft.com/en-us/azure/active-directory/develop/v2-oauth2-auth-code-flow
