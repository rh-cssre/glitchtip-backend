import re

MAX_FORMATTED_LENGTH = 8192

# Widths and precisions are capped at three digits, and "*" is not accepted:
# the client writes the template, and "%999999999d" would allocate that many
# bytes from a tiny event.
_PRINTF_RE = re.compile(
    r"%(?:(?P<escape>%)|[-#0 +]{0,5}\d{0,3}(?:\.\d{0,3})?[hlL]?[a-zA-Z]|(?P<invalid>))"
)
_BRACE_RE = re.compile(
    r"(?P<escape>\{\{|\}\})|\{(?P<name>[^{}!:]+)\}|(?P<invalid>[{}])"
)


def _printf_param(param: str | None) -> str | int | None:
    return int(param) if param is not None and param.isdecimal() else param


def format_message(
    message: str, params: list[str | None] | dict[str, str | None]
) -> str | None:
    """
    Fill a client-supplied template: "Hello %s" from a list, "Hello {name}"
    from a dict. Returns None when the template and params don't match.

    Not str.format or a plain "%": those let the template choose how much
    memory to use, and str.format also reads attributes. The output is cut at
    MAX_FORMATTED_LENGTH while it is built, since a short placeholder can repeat
    a long param many times.
    """
    is_dict = isinstance(params, dict)
    values = iter(() if is_dict else params)
    parts: list[str] = []
    length = 0
    end = 0
    for match in (_BRACE_RE if is_dict else _PRINTF_RE).finditer(message):
        if match["invalid"] is not None:
            return None
        if match["escape"]:
            part = match["escape"][0]
        else:
            try:
                if is_dict:
                    part = str(params[match["name"]])
                else:
                    part = match[0] % (_printf_param(next(values)),)
            except (
                KeyError,
                StopIteration,
                TypeError,
                ValueError,
                OverflowError,
            ):
                return None
        parts += (message[end : match.start()], part[:MAX_FORMATTED_LENGTH])
        length += match.start() - end + len(parts[-1])
        end = match.end()
        if length >= MAX_FORMATTED_LENGTH:
            return "".join(parts)[:MAX_FORMATTED_LENGTH]
    if next(values, values) is not values:
        return None  # more params than placeholders
    parts.append(message[end:])
    return "".join(parts)[:MAX_FORMATTED_LENGTH]
