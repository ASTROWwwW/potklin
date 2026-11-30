"""Tasks for judging generated criteria, written before any criteria had been generated for them.

Same shape as the agent tasks: broken starting files and a reference solution. They exist only for
coverage_eval; tuning the coverage mechanism on their results would end their value.
"""


def task(name, broken, solved):
    def build(variant):
        return {"scope": [f"{name}.py"], "request": f"Fix {name}.py so that it does what its docstring says.",
                "files": {f"{name}.py": broken}, "solution": [(f"{name}.py", None, solved)]}

    build.__name__ = name
    return build


UNSEEN = (
    task("slug",
         'def slugify(title):\n    """Return the title in lower case with each run of characters other than a-z and 0-9\n'
         '    replaced by one hyphen, and no hyphen at either end."""\n    return title.lower().replace(" ", "-")\n',
         'import re\n\n\ndef slugify(title):\n    """Return the title in lower case with each run of characters other than a-z and 0-9\n'
         '    replaced by one hyphen, and no hyphen at either end."""\n    return re.sub("[^a-z0-9]+", "-", title.lower()).strip("-")\n'),
    task("clamp",
         'def clamp(value, low, high):\n    """Return value limited to the range low..high, both included. Raise ValueError if low is\n'
         '    greater than high."""\n    return min(value, high)\n',
         'def clamp(value, low, high):\n    """Return value limited to the range low..high, both included. Raise ValueError if low is\n'
         '    greater than high."""\n    if low > high:\n        raise ValueError(low)\n    return max(low, min(value, high))\n'),
    task("chunks",
         'def chunks(items, size):\n    """Split the list items into consecutive lists of length size; the last one may be shorter.\n'
         '    An empty list gives an empty list. Raise ValueError if size is below 1."""\n'
         '    return [items[i:i + size] for i in range(0, len(items) - size + 1, size)]\n',
         'def chunks(items, size):\n    """Split the list items into consecutive lists of length size; the last one may be shorter.\n'
         '    An empty list gives an empty list. Raise ValueError if size is below 1."""\n'
         '    if size < 1:\n        raise ValueError(size)\n    return [items[i:i + size] for i in range(0, len(items), size)]\n'),
    task("hexcolor",
         'def parse_color(text):\n    """Return [red, green, blue] as integers from text of the form "#rrggbb" with hexadecimal\n'
         '    digits of either case. Raise ValueError for any other text."""\n'
         '    return [int(text[i:i + 2], 16) for i in (1, 3, 5)]\n',
         'import string\n\n\ndef parse_color(text):\n    """Return [red, green, blue] as integers from text of the form "#rrggbb" with hexadecimal\n'
         '    digits of either case. Raise ValueError for any other text."""\n'
         '    if len(text) != 7 or text[0] != "#" or any(c not in string.hexdigits for c in text[1:]):\n'
         '        raise ValueError(text)\n    return [int(text[i:i + 2], 16) for i in (1, 3, 5)]\n'),
    task("dedupe",
         'def unique(items):\n    """Return a new list with the first occurrence of each value of the list items, in their\n'
         '    original order. The argument is left unchanged."""\n    return sorted(set(items))\n',
         'def unique(items):\n    """Return a new list with the first occurrence of each value of the list items, in their\n'
         '    original order. The argument is left unchanged."""\n    return list(dict.fromkeys(items))\n'),
    task("leap",
         'def days_in_february(year):\n    """Return the number of days of February in the Gregorian calendar for a year from 1583 on.\n'
         '    Raise ValueError for an earlier year."""\n    return 29 if year % 4 == 0 else 28\n',
         'def days_in_february(year):\n    """Return the number of days of February in the Gregorian calendar for a year from 1583 on.\n'
         '    Raise ValueError for an earlier year."""\n    if year < 1583:\n        raise ValueError(year)\n'
         '    return 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28\n'),
)
