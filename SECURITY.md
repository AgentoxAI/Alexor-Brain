# Security Policy

## Supported Versions

We release patches for security vulnerabilities in the following versions:

| Version | Supported          |
| ------- | ------------------ |
| 1.0.x   | :white_check_mark: |

## Reporting a Vulnerability

We take the security of Agentox's Alexor seriously. If you believe you have found a security vulnerability, please report it to us as described below.

### Where to Report

**Please do NOT report security vulnerabilities through public GitHub issues.**

Instead, please report them via email to: **hello@agentox.ai**

You should receive a response within 48 hours. If for some reason you do not, please follow up via email to ensure we received your original message.

### What to Include

Please include the following information in your report:

- Type of issue (e.g., buffer overflow, SQL injection, cross-site scripting, etc.)
- Full paths of source file(s) related to the manifestation of the issue
- The location of the affected source code (tag/branch/commit or direct URL)
- Any special configuration required to reproduce the issue
- Step-by-step instructions to reproduce the issue
- Proof-of-concept or exploit code (if possible)
- Impact of the issue, including how an attacker might exploit it

### What to Expect

- We will acknowledge receipt of your vulnerability report within 48 hours
- We will send you regular updates about our progress
- We will notify you when the vulnerability is fixed
- We may ask for additional information or guidance

## Security Best Practices for Deployment

### Environment Variables

**Never commit sensitive credentials to version control.** Always use environment variables for:

- API keys (OpenAI, LiveKit, Cloudinary, Qdrant, Zoho)
- Database credentials
- SMTP credentials
- OAuth client secrets
- Agent passkeys

### Required Security Configuration

1. **Change Default Values**: Update all placeholder values in `.env.local`:
   ```bash
   # ❌ DON'T use defaults
   SECRET_KEY=your-secret-key-change-in-production
   
   # ✅ DO generate secure values
   SECRET_KEY=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')
   ```

2. **Database Security**:
   - Use SSL/TLS for database connections (`sslmode=require`)
   - Use strong passwords for database users
   - Restrict database access to specific IP addresses

3. **API Security**:
   - Enable CORS only for trusted domains in production
   - Use HTTPS for all production deployments
   - Implement rate limiting for public endpoints

4. **File Permissions**:
   ```bash
   chmod 600 .env.local
   chmod 600 credentials.json
   ```

### Production Deployment Checklist

- [ ] All environment variables are set with production values
- [ ] `DEBUG` mode is disabled (`PYTHONDEBUG=False`)
- [ ] Database uses SSL connections
- [ ] HTTPS is enabled with valid SSL certificates
- [ ] CORS is configured for production domains only
- [ ] Rate limiting is enabled
- [ ] Logging is configured (but doesn't log sensitive data)
- [ ] Regular security updates are scheduled
- [ ] Backup strategy is in place
- [ ] Monitoring and alerting are configured

### Dependencies

Keep dependencies up to date to avoid known vulnerabilities:

```bash
pip install --upgrade pip
pip install --upgrade -r requirements.txt
```

Consider using tools like:
- `safety check` - Check for known security vulnerabilities
- `bandit` - Python security linter
- GitHub Dependabot - Automated dependency updates

### Secrets Management

For production deployments, consider using:
- **AWS Secrets Manager**
- **HashiCorp Vault**
- **Google Cloud Secret Manager**
- **Azure Key Vault**

### Network Security

- Use a reverse proxy (Nginx/Apache) in front of the Flask application
- Implement firewall rules to restrict access
- Use VPN for administrative access
- Enable DDoS protection

## Known Security Considerations

### 1. Password Reset Tokens
Password reset tokens expire after 1 hour. Ensure your `FRONTEND_URL` environment variable is set correctly to generate valid reset links.

### 2. Session Management
Session tokens are stored in the database and expire after 1 hour. Consider implementing:
- Token rotation
- Refresh tokens for longer sessions
- Device fingerprinting

### 3. File Uploads
File uploads are handled through Cloudinary. Ensure:
- File type validation is enabled
- File size limits are enforced
- Uploaded files are scanned for malware

### 4. API Rate Limiting
Implement rate limiting to prevent abuse:
```python
from flask_limiter import Limiter
limiter = Limiter(app, key_func=get_remote_address)
```

## Disclosure Policy

When we receive a security bug report, we will:

1. Confirm the problem and determine affected versions
2. Audit code to find any similar problems
3. Prepare fixes for all supported versions
4. Release new security fix versions as soon as possible

## Comments on This Policy

If you have suggestions on how this process could be improved, please submit a pull request or open an issue.

---

**Last Updated**: February 17, 2026
