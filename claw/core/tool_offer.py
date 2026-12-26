"""Which tool definitions a turn sends to the model.

Every definition is re-sent on every model call, and one large connector can
outweigh the rest of the prompt many times over. Past a size limit the biggest
connectors are listed by tool name in the system prompt, and the model loads the definitions it
needs with `load_connector_tools`.

Shared by both agent loops. One ToolOffer belongs to one turn: the registry
behind it is shared by all of a user's chats, so nothing here changes it.
"""

import difflib
import json
from typing import Any

from claw.providers.base import unlisted_tool_names

LOAD_TOOL = "load_connector_tools"
_MAX_PER_LOAD = 20
# Asking again for the same thing never helps; the loops' own repeat limit does
# not see calls that are answered here.
_MAX_SAME_REQUEST = 3

_LOAD_DEFINITION = {
    "type": "function",
    "function": {
        "name": LOAD_TOOL,
        "description": (
            "Get the parameters of connector tools so you can call them. The tools under \"Connector tools "
            "available by name\" in the system prompt are connected and ready to use, but only their names "
            "are shown. When a request involves one of those services, load the tools you expect to need, "
            "all in one call, then call them in your next step. Never tell the user such a service is "
            "unavailable without loading its tools first."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"Exact tool names from that list, at most {_MAX_PER_LOAD}.",
                }
            },
            "required": ["names"],
        },
    },
}


class ToolOffer:
    def __init__(self, registry: Any, messages: list[dict[str, Any]], *, max_connector_chars: int):
        """`max_connector_chars` of 0 sends every definition. `messages` is the
        conversation so far: tools it already used start out loaded."""
        self._registry = registry
        self._max_chars = max_connector_chars
        # Tools to send in full although their connector is listed by name, in
        # the order asked for: appending keeps the cached prompt prefix intact.
        self._loaded: dict[str, None] = dict.fromkeys(_tools_in_use(messages))
        self._listed: dict[str, list[str]] = {}
        self._offered: set[str] = set()
        self._sent: set[str] = set()
        self._requests: dict[str, int] = {}

    def definitions(self, names: set[str] | None = None) -> list[dict[str, Any]]:
        """Definitions for the next model call, limited to `names` if given."""
        every = self._registry.get_definitions() if names is None else self._registry.get_definitions(names)
        self._offered = {_name(d) for d in every}
        self._listed = self._connectors_to_list(every)
        listed = self._listed_names()
        if listed:
            by_name = {_name(d): d for d in every}
            every = [
                *(d for name, d in by_name.items() if name not in listed),
                _LOAD_DEFINITION,
                *(by_name[name] for name in self._loaded if name in listed),
            ]
        self._sent = {_name(d) for d in every}
        # A model that writes its calls as text must still be understood when
        # it names a tool whose definition it was not sent.
        unlisted_tool_names.set(frozenset(listed - self._sent))
        return every

    def prompt(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """`messages` with the listed tools named in the system prompt.

        Not in the loading tool's description: providers limit how long one may be.
        """
        if not self._listed:
            return messages
        catalog = "# Connector tools available by name\n\n" + "\n".join(
            f"- {connector}: {', '.join(names)}" for connector, names in sorted(self._listed.items())
        )
        if not messages or messages[0].get("role") != "system":
            return [{"role": "system", "content": catalog}, *messages]
        content = messages[0].get("content") or ""
        if isinstance(content, list):
            content = [*content, {"type": "text", "text": catalog}]
        else:
            content = f"{content}\n\n{catalog}"
        return [{**messages[0], "content": content}, *messages[1:]]

    def must_load(self, name: str) -> bool:
        """Whether the model named a tool whose definition it was not sent."""
        # Judged by what the model was sent, not by what is loaded by now: in one
        # response it can load a tool and call it, or call it twice.
        return name not in self._sent and name in self._listed_names()

    def intercept(self, name: str, arguments: Any) -> str | None:
        """The result of a call this class answers itself, or None to run it."""
        if name != LOAD_TOOL and not self.must_load(name):
            return None
        request = f"{name} {json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)}"
        self._requests[request] = self._requests.get(request, 0) + 1
        if self._requests[request] > _MAX_SAME_REQUEST:
            return (
                f"Error: Repeated call blocked: this exact `{name}` call was already answered. Do something "
                "different: take the next step, or answer the user with what you have."
            )
        if name == LOAD_TOOL:
            return self._load(arguments)
        # Called from its name alone. Its arguments are a guess, and it may
        # write to someone's account, so it runs only once they can be right.
        self._loaded[name] = None
        return (
            f"Error: `{name}` was not run, because its parameters were not loaded yet. They are now: "
            "check them and call it again."
        )

    def _listed_names(self) -> set[str]:
        return {name for tools in self._listed.values() for name in tools}

    def _connectors_to_list(self, definitions: list[dict[str, Any]]) -> dict[str, list[str]]:
        if self._max_chars <= 0:
            return {}
        sizes: dict[str, int] = {}
        tools: dict[str, list[str]] = {}
        for definition in definitions:
            name = _name(definition)
            connector = getattr(self._registry.get(name), "connector", "")
            if connector:
                size = len(json.dumps(definition, ensure_ascii=False, default=str))
                sizes[connector] = sizes.get(connector, 0) + size
                tools.setdefault(connector, []).append(name)
        # Smallest first, so one huge connector never pushes out the small ones.
        # Loaded tools count too: the choice must not change in mid-turn.
        kept = 0
        listed = {}
        for connector in sorted(sizes, key=lambda c: (sizes[c], c)):
            kept += sizes[connector]
            if kept > self._max_chars:
                listed[connector] = tools[connector]
        return listed

    def _load(self, arguments: Any) -> str:
        names = _requested_names(arguments)
        if not names:
            return "Error: `names` must be a list of tool names from the system prompt."
        listed = self._listed_names()
        ready, unknown = [], []
        for name in names[:_MAX_PER_LOAD]:
            if name in listed:
                self._loaded[name] = None
                ready.append(name)
            elif name in self._offered:
                ready.append(name)
            else:
                unknown.append(name)
        lines = []
        if ready:
            lines.append(f"Ready to call: {', '.join(ready)}.")
        for name in unknown:
            close = difflib.get_close_matches(name, listed, n=3)
            lines.append(f"No tool is named `{name}`." + (f" Similar: {', '.join(close)}." if close else ""))
        if len(names) > _MAX_PER_LOAD:
            lines.append(f"Only the first {_MAX_PER_LOAD} were loaded. Ask again for others you still need.")
        return "\n".join(lines if ready else ["Error: nothing was loaded.", *lines])


def _name(definition: dict[str, Any]) -> str:
    return definition["function"]["name"]


def _requested_names(arguments: Any) -> list[str]:
    names = arguments.get("names") if isinstance(arguments, dict) else None
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        return []
    return list(dict.fromkeys(n.strip() for n in names if isinstance(n, str) and n.strip()))


def _tools_in_use(messages: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for message in messages:
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            name = function.get("name") or ""
            if name == LOAD_TOOL:
                try:
                    names += _requested_names(json.loads(function.get("arguments") or "{}"))[:_MAX_PER_LOAD]
                except (TypeError, ValueError):
                    pass
            elif name:
                names.append(name)
    return names
