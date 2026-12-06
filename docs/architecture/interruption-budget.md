# Interruption budget (innovation C10)

Control: the owner's private `proactive_assistance` preference in
`rex.context.privacy.ContextPrivacyService` (default off) and its
`contextual_daily_limit` of one or two. There is no separate `innovations` flag.
Rollback: the owner turns proactive assistance off, which sets the effective
limit to zero; no advice is read, ranked or offered.

## What it does

`rex.suggestions.engine.SuggestionEngine.get_contextual_suggestion` ranks the
evaluated proactive candidates for one validated owner by their deterministic
score (benefit, urgency and confidence). At most one is offered per session, and
`rex.suggestions.interruption_budget` charges it against that owner's daily
limit only when it is actually presented. The owner chooses one or two
interruptions per local day in authenticated desktop Settings; the legacy
default is two. Equivalent candidates share one interruption key, so the same
occurrence is never offered twice. Other eligible, expiring advice is held for
the owner's private review instead of interrupting.

The budget changes delivery frequency only. It never grants access to a source,
widens disclosure or creates an automation. Quiet hours from Output Routing,
the owner's opt-in, source consent and expiry are rechecked before each private
read and before disclosure.

## What it never touches

Explicit timers and alarms are delivered by `rex.timekeeping` and do not read
the interruption budget. Urgent notifications follow the notification router's
own escalation rules. A full budget never holds back either.

## Acceptance map (automated, synthetic)

| Scenario | Coverage |
|---|---|
| Two most useful of 15 candidates under the quota | `test_contextual_quota_ranks_candidates_across_restarts_and_uses_owner_day` |
| Opt-out gives no unsolicited prompt | `test_pending_commute_checks_assistance_and_expiry_before_private_policy_reads`, `test_commute_rechecks_preference_and_quiet_hours_after_budget_read` |
| Quiet hours | `test_commute_rechecks_preference_and_quiet_hours_after_budget_read`, `test_commute_rechecks_preference_and_quiet_hours_after_calendar_policy_read`, `test_deferred_review_stops_before_quiet_hours_if_owner_visit_retires` |
| Deduplication | `test_contextual_budget_admits_one_parallel_presentation_of_the_same_occurrence`, `test_contextual_ranking_skips_expired_highest_ranked_duplicate` |
| Expiry | `test_pending_contextual_advice_expires_before_reserving_an_interruption` |
| Cross-user isolation | `test_contextual_suggestion_rejects_foreign_candidate`, the second owner in `test_contextual_quota_ranks_candidates_across_restarts_and_uses_owner_day` |
| Deferred review | `test_deferred_advice_rechecks_owner_sources_and_expiry`, `test_final_observations_can_be_deferred_when_the_quota_fills_during_enrichment` |
| Lower limit chosen later | `test_reducing_daily_limit_withholds_a_candidate_already_queued` |
| Unreadable budget fails closed | `test_contextual_quota_is_charged_at_presentation_and_fails_closed_when_unreadable` |
| No automation from advice | `test_contextual_acceptance_does_not_create_automation` |
| Timers and alarms still delivered | `test_full_interruption_budget_never_holds_back_due_timers_or_alarms` |
| Urgent notifications not suppressed | `tests/test_escalation.py::test_should_suppress_urgent_never_suppressed` |

The candidate tests are in `tests/test_us036_suggestions.py` and
`tests/proactivity/test_assistant_integration.py`. All use synthetic owners,
calendars and readers; they are `local_automated` evidence only.

## Not yet proven

Production traffic and weather readers, broader candidate sources beyond the
commute and calendar pilots, installed Windows behavior, delivery on a real
notification channel, and measured runtime overhead.
