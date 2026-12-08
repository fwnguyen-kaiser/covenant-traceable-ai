# Documentation Index

Modular documentation for **Project Covenant AI** (`covenant-ai` & `covenant_web`).

| Topic | File | Audience |
| :--- | :--- | :--- |
| Setup & Quickstart | [../README.md](../README.md) | Everyone |
| Product & Valuation Methodology | [product.md](./product.md) | Analysts, Reviewers, Stakeholders |
| System Architecture | [architecture.md](./architecture.md) | Engineers |
| API, CLI, Scripts & Env Reference | [reference.md](./reference.md) | Engineers |
| Operations, DB Seeding & Hooks | [ops.md](./ops.md) | Operators, Engineers |
| Evaluation Harness & Test Matrix | [eval.md](./eval.md) | Engineers, QA |
| Financial Data Integrity Standard | [financial-data-integrity.md](./financial-data-integrity.md) | Engineers, Auditors |
| PostgreSQL Relational ERD | [covenant-erd.mmd](./covenant-erd.mmd) | Engineers |

## Reading Path

- **New contributor / demo operator:** Start with [../README.md](../README.md), then [product.md](./product.md).
- **Backend / AI pipeline engineer:** Read [architecture.md](./architecture.md), [financial-data-integrity.md](./financial-data-integrity.md), and [eval.md](./eval.md).
- **Web / governance / integration work:** Check [reference.md](./reference.md) and [ops.md](./ops.md).

## Find the implementation decision

| Question | Guide |
| --- | --- |
| Where should a new calculation live? | [AI package](../ai/README.md) |
| Who can release the bytes the reviewer saw? | [Application services](../ai/src/covenant_ai/app/README.md) |
| How does a paused peer interview resume? | [Workflow and checkpoints](../ai/src/covenant_ai/graph/README.md) |
| How does a missing peer fact reach the report? | [Market data and persistence](../ai/src/covenant_ai/providers/README.md) |
| What happens between a release click and the server decision? | [Django workspace](../web/README.md) |
