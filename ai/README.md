# Covenant AI package

Both the terminal and the Django workspace run the same financial domain. Start at [the CLI](src/covenant_ai/cli.py) for a terminal run or [the web adapter](../web/README.md) for a session-backed request. The application services decide which case, profile version and actor a command may use. LangGraph decides which step comes next.

| Contributor question | Start here |
| --- | --- |
| Who can change a case or approve a revision? | [Application services](src/covenant_ai/app/README.md) |
| What happens after the analyst answers a pending question? | [Workflow and checkpoints](src/covenant_ai/graph/README.md) |
| Which source backs a selected peer value? | [Market data and persistence](src/covenant_ai/providers/README.md) |

## Changing a calculation

Put validation and arithmetic in [domain](src/covenant_ai/domain/). A missing bridge input can limit the result to enterprise value. Preserve that distinction through the tool response, workflow and report. [Tools](src/covenant_ai/tools/) wrap calls in a common [envelope](src/covenant_ai/tools/envelope.py) so a failure can travel with its evidence. Start the change with an example under [domain tests](tests/domain/) and check the [integrity contract](../docs/financial-data-integrity.md).

## Changing a narrative

The [LLM boundary](src/covenant_ai/llm/client.py) controls which clients may receive private inputs. Extraction and commentary live under [llm](src/covenant_ai/llm/) with their prompts. Keep the financial result in the domain and give the writer the selected facts. Exercise a proposed prompt change against [synthetic probes](src/covenant_ai/eval/probe_runner.py) and [LLM tests](tests/llm/). Public data collection and baseline maintenance have separate [script entry points](src/covenant_ai/scripts/).

Use the repository [setup](../README.md#setup) and run tests from this directory with the project interpreter. Database tests require the isolated test database described in [evaluation](../docs/eval.md).
