---
name: debugging
description: Find the cause of a failing test or wrong behaviour before changing code.
version: 1
triggers: bug, fix, failing, fails, error, wrong, broken, crash, traceback
tools: files.read, files.search
---
## When to use
Something behaves differently from what the task or a test expects.

## Procedure
1. Reproduce: run the declared test command if there is one, and read the exact message.
2. Read the failing code and every definition it uses, including constants in other files.
3. State the cause in one sentence before editing. If you cannot, read more.
4. Change the smallest part that removes the cause.
5. Search for the same mistake elsewhere in the file and in sibling functions.
6. Run the test again.

## Common mistakes
- Special-casing the tested input instead of fixing the rule.
- Stopping when the visible test passes while the docstring asks for more.
- Fixing one of two functions that share the defect.

## Done when
Every requirement stated in the task and in the docstrings of the changed code holds, errors and edge cases included.
