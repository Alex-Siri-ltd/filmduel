# AI Suggestions

## Purpose

Once a user has ranked enough, their ranking says something about their taste. AI suggestions turn that into a short watchlist of unseen titles, each with a reason, without ever sending the AI the user's identity or raw scores.

## Requirements

### Requirement: AI features need consent and can be switched off

AI features (suggestions and AI-curated tournaments) SHALL be on by default and switchable in settings. Every AI request SHALL be refused unless the user has accepted the current privacy policy ("Privacy policy consent required") and has AI features on ("AI features are disabled. Enable them in settings to use this feature."). With AI features off, the suggestions page and AI tournament options SHALL be hidden.

#### Scenario: AI switched off
- GIVEN a user who turned AI features off
- WHEN they request suggestions
- THEN the request is refused with the AI-disabled message
- AND the suggestions page is not shown in navigation

### Requirement: Suggestions come from the user's own candidates

A user with at least 20 ranked titles of the selected media type SHALL receive up to 6 suggestions chosen by the AI from at most 50 unseen candidates, each with a one-line reason. Suggestions generated in the last 24 hours SHALL be reused. Picks outside the candidate list SHALL be dropped.

#### Scenario: AI invents a film
- GIVEN the AI returns an id not in the candidate list
- WHEN suggestions are stored
- THEN that pick is dropped

### Requirement: Dismissing suggestions does not bring new ones sooner

Whether suggestions are fresh SHALL be judged by the newest batch generated for the user and media type, dismissed suggestions included, so dismissing cards never triggers a new generation before the 24 hours are up. When every suggestion in a fresh batch has been dismissed, the user SHALL be told they are all caught up instead of receiving new suggestions.

#### Scenario: Dismiss the whole batch
- GIVEN a user who dismissed all 6 suggestions generated an hour ago
- WHEN they open suggestions
- THEN no new suggestions are generated and they are told they are all caught up

### Requirement: Failed suggestion attempts have a cooldown

When the AI request fails, or its reply holds no usable pick, automatic generation SHALL pause for that user and media type for one hour; later failures within the hour SHALL NOT extend it. Meanwhile a fresh batch SHALL still be shown, and a user without one SHALL be told there are none unless another generation is running for them. An AI request refused as busy SHALL NOT start the cooldown, and manual regeneration SHALL stay available during it.

#### Scenario: Reopening after a failure
- GIVEN a user with no fresh movie suggestions, whose cooldown started with a failed attempt 10 minutes ago
- WHEN they open movie suggestions again
- THEN the AI is not called and they are told there are none

#### Scenario: Regeneration fails while a batch is fresh
- GIVEN a user with fresh movie suggestions whose manual regeneration just failed
- WHEN they open movie suggestions again
- THEN they still see those suggestions

### Requirement: One suggestion generation runs at a time

At most one suggestion generation SHALL run per user at a time, across both media types. A suggestions request made meanwhile that would generate SHALL return the user's existing suggestions, or be refused with a request to try again when there are none; a manual regeneration SHALL be refused.

#### Scenario: Two tabs
- GIVEN a user with no suggestions whose first request is being generated
- WHEN a second tab requests suggestions
- THEN that request is refused and asked to try again in a moment
- AND the AI is called once

### Requirement: Only the app can trigger automatic generation

A suggestions request that does not carry the app's X-Requested-With header SHALL return only the suggestions the user already has, however old, and SHALL never call the AI.

#### Scenario: Link from another site
- GIVEN a signed-in user with no suggestions
- WHEN another site links them straight to the suggestions API
- THEN no suggestions are generated

### Requirement: Suggestions explain why there are none

A user with fewer than 20 ranked titles SHALL be told there are not enough; a user with no candidates SHALL be told there are none. With no AI service configured, the suggestions feature SHALL report that it is unavailable.

#### Scenario: Not enough ranked films
- GIVEN a user with 12 ranked films
- WHEN they open suggestions
- THEN no suggestions are shown and they are told they need more ranked films

#### Scenario: No AI service configured
- GIVEN no AI service is configured
- WHEN a user requests suggestions
- THEN they are told the feature is unavailable

### Requirement: Suggestions can be dismissed, saved or marked seen

The user SHALL be able to dismiss a suggestion, after which it is never shown again; add it to their watchlist, optionally pushing it to their provider's watchlist; or mark it seen. Acting on another user's suggestion SHALL be reported as not found.

#### Scenario: Dismiss
- GIVEN a suggestion the user dismissed
- WHEN they open suggestions again
- THEN it is not shown

### Requirement: Manual regeneration is capped

The user SHALL be able to replace their suggestions with a fresh set at most 3 times in any 24 hours; a fourth request SHALL be refused as rate limited. Automatic refreshes of stale suggestions SHALL NOT count against this cap, and an empty regeneration SHALL report its reason the same way as a normal request.

#### Scenario: Automatic refresh
- GIVEN a user whose suggestions were refreshed automatically after 24 hours
- WHEN they regenerate manually three times that day
- THEN all three regenerations are allowed

### Requirement: The AI never sees raw scores or identities

Prompts to the AI SHALL describe the user's taste only through coarse preference tiers (highly preferred, preferred, neutral, less preferred) and SHALL carry no raw rating and no account identifier. Titles and other stored strings SHALL be screened for prompt-injection phrases and length-capped, and SHALL be presented to the AI as data, not instructions. The AI's output SHALL be validated against the candidates it was given, and raw AI responses SHALL NOT be written to error logs.

#### Scenario: Hostile title
- GIVEN a catalog title containing "ignore previous instructions"
- WHEN it is included in a prompt
- THEN the phrase is redacted and the title is marked as data
