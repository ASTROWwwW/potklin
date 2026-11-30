---
name: rename
description: Rename a symbol, key or setting everywhere it is used.
version: 1
triggers: rename, renaming, replace everywhere
tools: files.read, files.search
---
## When to use
A name must change in every place that uses it.

## Procedure
1. Search the whole workspace for the old name before editing, and list the files.
2. Include data and configuration files, not only source code.
3. Edit each file; keep the change limited to the name.
4. Search again for the old name.

## Common mistakes
- Updating the definition but not a caller, a string key or a configuration file.
- Renaming an unrelated identifier that only contains the old name.

## Done when
A new search shows the old name nowhere it should have changed.
