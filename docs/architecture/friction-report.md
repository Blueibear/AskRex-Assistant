# Friction report (innovation C9)

Status: local implementation with synthetic tests. Default off.

`rex.runtime.friction` builds an owner-only report from that owner's finished
C4 flight-recorder traces (`FlightRecorder.owner_traces`). It needs both
`innovations.friction_report` and `innovations.flight_recorder` set to exactly
`true`.

## What it counts

Each finished turn is attributed from its content-free events:

| Cause | Group |
|---|---|
| failure at a pipeline stage, timeout, unverified action, slow completion (8 s or more) | Rex could improve |
| connection failure to a provider, answer withheld for missing evidence | service unavailable |
| caller or task cancelled, unknown cancellation reason, permission denied | no attribution to Rex |
| a new turn starting within 120 seconds after a failure finished | hypothesis only |

Groups are ranked by count and then by observed elapsed time. A cause seen once
is marked low confidence. The recorded cancellation code describes where the
cancellation arrived. The caller may be software. A new turn after a failure
could be a retry. The report has no request text to determine that.

## Read a report

With both flags enabled in Core and a current authenticated desktop selection,
run `rex doctor --friction-report` from the same runtime. The command reads the
resident Core over the existing signed loopback desktop channel. The request
binds the currently selected owner and selection generation. Core checks that
selection again after building the aggregate. The CLI checks it before printing.
The command reports disabled, empty and unavailable states separately.

The internal channel `desktop_friction_report` accepts an empty request body
with the standard signed desktop owner and generation fields. It returns the
`askrex.friction_report.v1` aggregate or `null` when either feature is off.

## Privacy and limits

The report holds causes, counts and times only. It never reads audio or text,
never infers emotion, and never merges owners. Shared microphone stages and
household turns have no validated personal owner and are excluded, so speech
recognition failures before identification do not appear. The recorder keeps
traces in memory for a short time, so the report covers recent activity only.
The report is read-only. Linking a finding to a C2 lesson or a C1 diagnosis
requires an owner decision. Installed use and live attribution evaluation
remain acceptance steps.
