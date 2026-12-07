# Deployment

## Environments

| Environment | What runs | When |
|---|---|---|
| Local | Docker Compose for PostgreSQL, Redis, MinIO; API, worker and web on the host | From Sprint 1 |
| Staging | Containerized web, API and worker; PostgreSQL and Redis; Caddy for TLS; separate keys | From Sprint 7 (KAN-113) |
| Release candidate | Tagged build on staging with runbook and tested rollback | 26 Feb 2027 (KAN-136) |

## Pipeline

```mermaid
flowchart LR
  J[Jira story KAN-123] --> B[branch feature/KAN-123-name]
  B --> PR[PR 'KAN-123: ...']
  PR --> CI[CI: lint, types, unit, integration]
  CI --> RV[1 review, 2 for data model]
  RV --> M[squash-merge to main]
  M --> S[auto-deploy to staging]
  S --> SM[smoke + benchmark checks]
```

## Secrets

- API keys hashed with argon2 and shown once.
- Provider secrets encrypted at rest (Fernet, master key from the environment) and never returned.
- Staging uses its own keys. Nothing secret is committed.

## Console authentication

The project and API key management routes accept an Auth0 **API access token**
as `Authorization: Bearer <access-token>`. The backend validates the RS256
signature against the issuer's JWKS and checks the issuer, API audience, expiry
and user subject. The verified `sub` is the project's `owner_user_id`. Route
authorization uses project ownership. Ingestion uses its own project API keys.

Set both values in the backend environment or the root `.env`:

| Setting | Value |
|---|---|
| `AUTH0_ISSUER` | The exact HTTPS tenant or custom domain from `iss`, including its trailing slash. |
| `AUTH0_AUDIENCE` | The custom API Identifier configured in Auth0. |

Management responds with:

- `503` when either setting is missing, or when verification needs the signing
  keys and the issuer's JWKS is unreachable or returns unusable key data.
- `401` for missing or invalid credentials, including a token signed with a key
  ID that the issuer's usable key set does not contain.
- `404` for projects or keys outside the caller's ownership.

Token times (`exp`, `nbf`, `iat`) tolerate 30 seconds of clock skew. The JWKS is
cached for 5 minutes. A token with an unknown key ID triggers at most one JWKS
refresh every 30 seconds, so rotated keys are picked up without letting forged
key IDs flood the issuer. This relies on PyJWT 2.15.1 or later.

Register a custom API with RS256 in Auth0 and a Regular Web Application for the
Next.js console. Register the console's callback and logout URLs, grant the
console application user access to the API, and deny machine-to-machine and
agent access to that API. Use the default Auth0 access token profile. See
[Auth0 API access policies](https://auth0.com/blog/developers-guide-api-access-policies-auth0/).

When wiring console sign-in, pass the API Identifier as
`authorizationParameters.audience` in the Auth0 Next.js SDK's login configuration.
After login, obtain the API access token with the SDK's server-side
`getAccessToken()` and forward it as the Bearer token on management requests.
Use an audience distinct from the console client ID. The console session stub
still needs to be replaced with the Auth0 session. See the
[Auth0 Next.js quickstart](https://auth0.com/docs/quickstart/webapp/nextjs) and
[SDK audience configuration](https://github.com/auth0/nextjs-auth0/blob/main/V4_MIGRATION_GUIDE.md).

## Documentation site

This site is built with MkDocs Material and published to GitHub Pages by `.github/workflows/docs.yml` on every push to `main` that touches `docs/` or `mkdocs.yml`.

One-time setup: **Settings → Pages → Build and deployment → Source: GitHub Actions**.

## Runbook

The staging runbook (deploy, rollback, rotate keys, restore database) is written in Sprint 7 and linked here.
