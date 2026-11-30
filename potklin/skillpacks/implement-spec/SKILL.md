---
name: implement-spec
description: Implement a function or module from its written description.
version: 1
triggers: implement, create, add a function, feature, docstring, as described
tools: files.read
---
## When to use
Behaviour is described in words and has to be written.

## Procedure
1. Read the description and write down each requirement as a separate item.
2. For each item, name the input that would show it is missing: empty, zero, negative, repeated, malformed.
3. Read the callers and tests to match names and types.
4. Implement, then check your code against the list one item at a time.

## Common mistakes
- Covering only the example used by the visible test.
- Forgetting a documented exception or the type of a returned value.
- Mutating an argument or a shared default.

## Done when
Each listed requirement is met by a line you can point to.
