# Application services

A case can outlive both an analyst session and a valuation run. [CaseService](cases.py) owns case edits and versioned profiles. A stale base version conflicts with the newer edit. [The runner](runs.py) ties a run to its profile and checkpoint thread. [AgentChatService](chat.py) binds a reply to the pending prompt and records a client message ID so retrying a turn can return the prior result.

## From draft to client download

1. On completion the run has a frozen review packet. [Internal exports](exports.py) render analyst-facing formats from it. The [client renderer](client_reports.py) projects the allowed fields into a separate Markdown revision.
2. Submission records the revision. The reviewer sees a preview of the packet digest, client version and content hash. Review and release bind to those values. A stale preview produces a conflict. The actor must fetch and inspect the current revision before trying again.
3. [ReviewService](reviews.py) checks the actor, current assignment, stage and evidence when recording a decision. Revoking the releaser's permission after preview must prevent release. The download path verifies the approval against the stored content and its review history.
4. Account administration and case assignments belong to [admin](admin.py). [Authorization](authz.py) resolves the actor against the parent case. Use [security telemetry](telemetry.py) for scoped events and the restricted admin audit endpoint for governance history.

For a new internal format, extend the export path. A client format also needs a versioned rendering and evidence that binds approval to the delivered bytes. The [role and API reference](../../../../docs/reference.md) defines the web contract. Exercise [application workflows](../../../tests/app/test_application_layer.py) and the [security and release scenarios](../../../tests/app/test_security_milestone2.py) when changing this boundary.
