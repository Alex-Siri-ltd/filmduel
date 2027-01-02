# Privacy and Consent

## Purpose

FilmDuel processes viewing preferences, which are personal data. It asks for informed consent before collecting any, tells users exactly what it keeps and for how long, and lets them take their data out or erase it at any time.

## Requirements

### Requirement: Consent to the current policy version gates data collection

After sign-in, a user SHALL accept the current privacy policy version before any provider data is imported or any data about them is recorded — swipes, duels, tournaments (creating, playing, abandoning), suggestion responses (dismiss, watchlist, seen), manual syncs and feedback reports; such requests from a user without consent SHALL be refused with "Privacy policy consent required".

#### Scenario: First sign-in
- GIVEN a newly signed-in user who has not consented
- WHEN they open the app
- THEN they are asked to accept the privacy policy before anything else
- AND no library import has started

#### Scenario: Duel without consent
- GIVEN a user who has not accepted the current policy
- WHEN they submit a duel
- THEN the request is refused with "Privacy policy consent required"

### Requirement: Library reads need current consent

Requests for a duel pair, rankings, ranking stats, the Letterboxd export, or tournaments (the list, a bracket, the next match, and the genre and pool-size helpers) SHALL be refused with "Privacy policy consent required" unless the user has accepted the current privacy policy version. The user's own data export, account deletion and access to their own feedback reports SHALL NOT depend on consent.

#### Scenario: Pair requested after withdrawal
- GIVEN a user who has withdrawn consent
- WHEN they request a duel pair
- THEN the request is refused with "Privacy policy consent required"

#### Scenario: Rankings requested under an outdated policy version
- GIVEN a user who accepted an earlier policy version
- WHEN they request their rankings
- THEN the request is refused with "Privacy policy consent required"

### Requirement: Consent is recorded per policy version

Accepting the privacy policy SHALL record the version and time. Consent to an unknown version SHALL be refused. When the policy version changes, the user SHALL be asked to consent again.

#### Scenario: Policy updated
- GIVEN a user who accepted version 2.0
- WHEN the current version becomes 2.1
- THEN the user is asked to consent again before continuing

#### Scenario: Unknown version
- GIVEN a consent request naming a policy version that does not exist
- WHEN it is submitted
- THEN it is refused

### Requirement: Users can withdraw consent

A signed-in user SHALL be able to withdraw consent from the settings panel. Withdrawal SHALL revoke consent entirely, leaving the user as one who never consented: requests that need consent are refused, sign-in does not re-sync their provider library, and the app shows the consent screen until they accept again. The consent screen SHALL still offer the data export and account deletion.

#### Scenario: Consent withdrawn
- GIVEN a user who has accepted the current policy
- WHEN they withdraw consent
- THEN their next duel is refused with "Privacy policy consent required"
- AND they are asked to accept the privacy policy before continuing

#### Scenario: Erasure after withdrawal
- GIVEN a user who has withdrawn consent
- WHEN they delete their account from the consent screen
- THEN their account is deleted

### Requirement: Destructive account actions need confirmation

Choosing to delete the account or withdraw consent SHALL first show what will happen, and SHALL act only after a second, explicit confirmation. The user SHALL be able to cancel instead.

#### Scenario: Deletion cancelled
- GIVEN a user who chose to delete their account and sees the warning
- WHEN they cancel
- THEN nothing is deleted

### Requirement: The policy names a private contact for data requests

The privacy policy SHALL name a private email address for access, export, deletion and consent-withdrawal requests, so that no data request has to be made in public.

#### Scenario: Private request channel
- GIVEN a user who wants to make a data request
- WHEN they read the privacy policy
- THEN it gives an email address for the request

### Requirement: The policy is public and complete

The privacy policy SHALL be readable at /privacy without a session and without consent, and SHALL be linked from the sign-in page and the settings panel. It SHALL disclose the retention period of each kind of data the system keeps, and the consent prompt SHALL itemise, per AI feature, the film fields sent to the AI gateway, the candidate cap and the vendor, stating that raw ELO scores and account identifiers are never sent.

#### Scenario: Signed-out reader
- GIVEN a visitor with no session
- WHEN they open /privacy
- THEN the full policy is shown

#### Scenario: Retention is disclosed
- GIVEN duels are purged after 180 days
- WHEN a user reads the privacy policy
- THEN it states that duel history is kept for 180 days

### Requirement: The policy names every recipient and write-back

The privacy policy SHALL name every service that receives personal data — the sign-in providers, hosting, error tracking and the AI gateway — and SHALL describe every change the system makes to a user's provider account.

#### Scenario: Hosting disclosed
- GIVEN the application and database run on third-party hosting
- WHEN a user reads the privacy policy
- THEN it names those hosting providers

#### Scenario: Rating write-back disclosed
- GIVEN a user who turns on rating sync
- WHEN they read the privacy policy
- THEN it states that ratings derived from their rankings are written to their provider account

### Requirement: Users can export all their data

A signed-in user SHALL be able to download, as a JSON file, every record held about them: profile, library, duels, tournaments, suggestions, swipe results, feedback reports and pool expansions. The export SHALL be built from explicit field lists that exclude provider tokens, SHALL name any section truncated by its size cap, SHALL be available whether or not the user has consented, and SHALL be limited to 10 exports per hour.

#### Scenario: Export after withdrawing consent
- GIVEN a user whose consent is not current
- WHEN they request their data export
- THEN they receive the JSON file

### Requirement: Exported feedback links to its screenshots

Each feedback report with a screenshot SHALL link to that screenshot, which the user fetches one report at a time rather than embedded in the file.

#### Scenario: Report with a screenshot
- GIVEN a user's feedback report with a stored screenshot
- WHEN they request their data export
- THEN the report links to its screenshot and the image is not in the file

### Requirement: Users can delete their account

Deleting an account SHALL make a best-effort revocation of the user's provider tokens upstream, remove the user and every record that depends on them, end the session, and be limited to 3 attempts per hour.

#### Scenario: Account deleted
- GIVEN a user with duels, tournaments and feedback
- WHEN they delete their account
- THEN none of their records remain and their session ends

### Requirement: Data is kept only as long as disclosed

A daily purge SHALL reduce duels older than their retention window (default 180 days) to a minimal history of winner, loser and date kept until account deletion; delete swipe results and suggestions past 180 days; clear stored AI tournament responses past 180 days; delete feedback reports past 365 days; and clear screenshots past 90 days. Each window SHALL be configurable, and one purge failing SHALL NOT undo the others.

#### Scenario: Old swipes purged
- GIVEN a swipe result recorded 200 days ago
- WHEN the daily purge runs
- THEN that swipe result no longer exists

### Requirement: Retention settings cannot exceed what users are told

The service SHALL refuse to start when a configurable retention window is longer than the period the privacy policy discloses for it. A shorter window SHALL be accepted unless it is below that window's own minimum.

#### Scenario: Window too long
- GIVEN duel retention configured as 365 days while the policy discloses 180
- WHEN the service starts
- THEN it refuses to start

### Requirement: Idle sign-ins do not keep provider tokens

The same daily purge SHALL delete accounts that never consented, recorded nothing and have not signed in for 7 days, and SHALL clear the provider tokens of any account with no sign-in for 90 days while keeping the account and its data. Both SHALL request upstream revocation of the tokens they remove (best effort). Each window SHALL be configurable, and the token window SHALL exceed the maximum session lifetime.

#### Scenario: Abandoned sign-up purged
- GIVEN a user who signed in 8 days ago, never consented and recorded nothing
- WHEN the daily purge runs
- THEN the account no longer exists and revocation of its provider token was requested

#### Scenario: Dormant tokens cleared
- GIVEN a consented user who last signed in 100 days ago
- WHEN the daily purge runs
- THEN their provider tokens are gone and their rankings remain

#### Scenario: Unmatched legacy Trakt account keeps its token
- GIVEN a Trakt account not yet matched to its immutable Trakt id, last signed in 100 days ago
- WHEN the daily purge runs
- THEN its Trakt token is kept, so its next sign-in can prove the account is theirs

### Requirement: Preference data stays out of logs and error reports

Log lines that pair a user with preference data (film ids, duel or swipe outcomes, ratings, taste profiles) SHALL be emitted only at debug level. Error reports SHALL carry no default personal data, and variables whose names suggest tokens, secrets or codes SHALL be filtered from them.

#### Scenario: Duel logged in production
- GIVEN production logging at INFO
- WHEN a user submits a duel
- THEN no log line at INFO or above names both the user and the films

### Requirement: Identifiers are redacted from service logs and error text

UUIDs, including user ids, SHALL be removed from every log line the running web service writes and from the message and exception text of error reports, along with the query strings and provider account names of URLs in that text. In an error report's URL fields (request URLs, outgoing-call URLs and breadcrumb URLs), query strings, fragments, provider account names and UUIDs SHALL be removed, and the `Referer` request header SHALL be removed from reported events and spans.

#### Scenario: Failed provider request
- GIVEN a request to a user's Trakt watch history that fails
- WHEN the error is logged and reported
- THEN neither the log line nor the report's message and exception text contains the user's id
- AND the Trakt URL appears in both without the account name or query string

### Requirement: Access logs record a trusted client address

On Railway, access logs SHALL record the client address its edge vouches for, or "unknown", never one the client supplied.

#### Scenario: Forged client address
- GIVEN a request on Railway with a forged X-Forwarded-For header
- WHEN its access log line is written
- THEN the line shows the address Railway's edge saw, not the forged one
