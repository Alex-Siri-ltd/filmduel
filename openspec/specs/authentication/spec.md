# Authentication

## Purpose

FilmDuel builds on the watch history and ratings a user already keeps with a tracking service, so signing in with that service is the only way in. There is no separate FilmDuel account to create, and sessions are short-lived, revocable and never expose provider credentials.

## Requirements

### Requirement: Sign in with Trakt

A user SHALL sign in with their Trakt account through the OAuth2 Authorization Code flow with PKCE and a random state value. A callback whose state does not match the one issued SHALL be rejected. A successful callback SHALL create or update the user and start a session, then return the user to the app. The user SHALL be identified by Trakt's immutable account id, never by the username or slug, which can change.

#### Scenario: First sign-in
- GIVEN a visitor with a Trakt account and no FilmDuel user
- WHEN they sign in with Trakt and approve access
- THEN a FilmDuel user is created for that Trakt account
- AND they arrive in the app with an active session

#### Scenario: Forged callback
- GIVEN a sign-in was started with state S
- WHEN the callback arrives carrying a different state
- THEN the sign-in is refused and no session is created

#### Scenario: Renamed Trakt account
- GIVEN a FilmDuel user whose Trakt username was later changed, and a different person who has since taken the old username
- WHEN each signs in with Trakt
- THEN the original owner reaches their existing account
- AND the other person does not

### Requirement: Legacy Trakt accounts are adopted only on proof

When a Trakt sign-in matches no account by immutable id but matches, by slug, an account with no immutable id recorded, it SHALL be attached to that account only if the account's own stored token resolves to the same immutable id. If it does not, the user SHALL get a separate account and the old one SHALL lose the slug. An admin account SHALL never be adopted this way.

#### Scenario: Owner returns
- GIVEN a legacy account whose stored token resolves to Trakt id T
- WHEN Trakt id T signs in with the account's slug
- THEN they reach that account and it is bound to T

#### Scenario: Slug reused by someone else
- GIVEN a legacy account whose stored token resolves to Trakt id T
- WHEN a different Trakt id signs in with the same slug
- THEN they get a separate account and cannot reach the legacy account

### Requirement: An unanswered ownership check changes no account

When Trakt temporarily cannot answer the ownership check for a legacy account, the sign-in SHALL fail with a message to try again and no account SHALL be created. The legacy account SHALL keep its slug and any token renewed during the check, so that a later sign-in can still prove ownership.

#### Scenario: Trakt fails while ownership is checked
- GIVEN a legacy account whose stored token resolves to Trakt id T
- WHEN Trakt id T signs in with the account's slug and Trakt times out or returns a server error during the check
- THEN the sign-in fails and they are told to try again
- AND once Trakt responds normally, their next sign-in reaches the legacy account

### Requirement: Legacy Trakt accounts can be bound in bulk

A repeatable operator script SHALL process the legacy accounts that still have a slug and no immutable Trakt id. Where no resolved id already belongs to another account, it SHALL record the id of each account whose stored token resolves to one, and SHALL remove the slug from each account that has no stored token or whose token no longer works, so that it can never be adopted by slug.

#### Scenario: Legacy account without a token
- GIVEN a legacy account with a slug and no stored Trakt token
- WHEN the script completes
- THEN the account loses its slug and a later sign-in with that slug does not reach it

### Requirement: Sign in with SIMKL as an optional provider

While a SIMKL application is configured, a user SHALL be able to sign in with SIMKL instead of, or in addition to, Trakt, through the same flow and protections. A user who signed in only with SIMKL SHALL have no Trakt identity. When no SIMKL application is configured, SIMKL sign-in SHALL NOT be offered.

#### Scenario: SIMKL-only user
- GIVEN SIMKL is configured
- WHEN a visitor signs in with SIMKL only
- THEN a user exists with a SIMKL identity and no Trakt identity

#### Scenario: SIMKL not configured
- GIVEN no SIMKL application is configured
- WHEN a visitor requests SIMKL sign-in
- THEN the request is refused

### Requirement: Sessions are bounded and sliding

A session SHALL be carried in an httpOnly cookie holding a signed token. Each token SHALL be valid for at most 72 hours, SHALL be re-issued at most once per 12 hours of activity, and no session SHALL outlive 30 days from the original sign-in regardless of activity.

#### Scenario: Active user
- GIVEN a session whose token was issued 13 hours ago
- WHEN the user makes a request
- THEN a fresh session cookie is issued carrying the original sign-in time

#### Scenario: Thirty-day cap
- GIVEN a session whose original sign-in was 31 days ago
- WHEN the user makes a request
- THEN the request is rejected as unauthenticated and the cookie is cleared

### Requirement: Smoke-test sessions have restricted privileges

When a smoke-test key is configured, sessions signed with it SHALL authenticate only the smoke user, SHALL be refused admin access, SHALL never be renewed, SHALL have a bounded lifetime (at most 72 hours, non-future issue time, matching original issue time), and SHALL NOT use linked provider tokens except for upstream revocation on account deletion, stamping no pool-import status on consent. Startup SHALL fail if only one setting is set or the key equals the session-signing key.

#### Scenario: Another user's id
- GIVEN a session signed with the smoke-test key and naming a user other than the smoke user
- WHEN it is used
- THEN the request is rejected as an invalid session

#### Scenario: Admin route
- GIVEN a smoke-test session for a smoke user who is an admin
- WHEN it requests an admin tool
- THEN the request is refused with "Admin access required"

#### Scenario: Over-long smoke-test session
- GIVEN a session signed with the smoke-test key whose expiry is more than 72 hours after its issue time
- WHEN it is used
- THEN the request is rejected as an invalid session

#### Scenario: Linked provider tokens are withheld
- GIVEN a smoke user with a linked Trakt account
- WHEN a smoke-test session starts a sync or pool import
- THEN nothing is sent to Trakt with the user's token, the stored token is unchanged, and any stored pool-import status is left unchanged

#### Scenario: First consent stamps no pool-import status
- GIVEN a smoke user who has never consented
- WHEN a smoke-test session records their first consent
- THEN no pool import starts and no pool-import status is stamped
- AND if consent is later withdrawn with no recorded data, the daily purge treats the account as never consented

#### Scenario: Account deletion still revokes provider tokens
- GIVEN a smoke user with a linked Trakt account
- WHEN a smoke-test session deletes the account
- THEN the stored Trakt token is revoked upstream before the account is deleted without exposing the token to the session

### Requirement: Logout revokes every session

Logging out SHALL invalidate every session the user holds on any device, not only the current cookie.

#### Scenario: Logout on one device
- GIVEN a user signed in on a phone and a laptop
- WHEN they log out on the laptop
- THEN the phone's next request is rejected as a revoked session

### Requirement: Provider tokens are protected and kept fresh

Provider access and refresh tokens SHALL be encrypted at rest with a key independent of the session-signing key, and SHALL never appear in any API response. Before calling Trakt, the system SHALL refresh a token that expires within one hour and persist the result. Concurrent refreshes for one user SHALL NOT race.

#### Scenario: Token about to expire
- GIVEN a Trakt token expiring in 30 minutes
- WHEN the system is about to call Trakt for that user
- THEN it refreshes the token first and stores the new token and expiry

#### Scenario: Profile response
- GIVEN a user with Trakt and SIMKL tokens stored
- WHEN they request their profile
- THEN the response contains no token or token expiry under any key
