---
name: large-codebase
description: Locate the relevant code in an unfamiliar or large project without reading all of it.
version: 1
triggers: codebase, project, repository, where is, find where, architecture, large file
tools: coding.overview, coding.find_symbol, coding.references, files.read_lines, files.search
---
## When to use
You do not know yet which files matter.

## Procedure
1. Call coding.overview on '.' once to see the layout.
2. Use coding.find_symbol for a named function or class, then coding.references for its callers.
3. Use files.search for text that is not a definition, such as a message or a key.
4. Read only the lines you need with files.read_lines.

## Common mistakes
- Reading whole large files in order.
- Rereading something already shown instead of using what you saw.
- Assuming a definition is the only one: check the other matches.

## Done when
You can name the file and line of the behaviour the task is about, and who calls it.
