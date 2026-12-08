# Workflow and checkpoints

## Reopening peer selection

Closing a browser at peer review leaves the run waiting on its existing thread. The run ID identifies the business record. Its thread ID selects the saved graph state. On reopening the case, a read of run detail and messages can show the pending question. An authorized analyst replies with its prompt ID and a client message ID. [Chat](../app/chat.py) coordinates the turn and the graph resumes at the interrupt. Recovery of a stalled run is an explicit command through [the runner](../app/runs.py).

[Checkpoint configuration](checkpointer.py) opens PostgreSQL for durable execution. The [workflow factory](workflow.py) also supports an in-memory saver for isolated use. [State](state.py) defines what crosses a node boundary. Preserve compatibility with saved values when changing its shape.

## Routing decisions

| Nodes | Decision |
| --- | --- |
| `intake`, `intake_clarify`, `confirm_industry` | Ask for missing information and confirm the industry before screening. |
| `peer_candidates`, `peer_rank`, `peer_review` | Check the minimum pool, rank candidates and pause for peer selection. |
| `fetch_data`, `compute`, `quality_check`, `insufficient_peers` | Carry failures forward. Retry selection within its limit or terminate with insufficient evidence. |
| `valuation`, `explain`, `self_audit` | Compute the result, render the explanation and check it. The audit can request a bounded rewrite. |

Change routing in [workflow.py](workflow.py) and the relevant implementation under [nodes](nodes/). For a new interrupt, define the pending question and how an existing thread will resume. Exercise both sides of the pause in [recovery tests](../../../tests/graph/test_case_recovery.py).
