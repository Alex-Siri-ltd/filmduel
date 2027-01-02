# Security Notes

Security risks the project has reviewed and accepted, and why.

## Accepted risks

### SEC-018: Logging out ends every session (LOW)

- **What can happen:** logging out on one device signs the user out on every device. Anyone able to use one of the user's sessions can therefore end all of them.
- **What bounds the worst case:** logging out can only end access, never grant it, and it affects only that user's own sessions. No data is exposed. The cost is that the user has to sign in again.
- **Requirement that chose it:** "Logout revokes every session" in the [authentication spec](../openspec/specs/authentication/spec.md#requirement-logout-revokes-every-session).
- **Tracked in:** [#1123](https://github.com/Alex-Siri-ltd/filmduel/issues/1123)
