"""A scripted stand-in for the Anthropic client, so agent loops run in tests
without a network call or an API key."""
from types import SimpleNamespace as NS


def text(t):
    return NS(type="text", text=t)


def tool_use(id_, name, **inp):
    return NS(type="tool_use", id=id_, name=name, input=inp)


def reply(*blocks, stop="end_turn"):
    return NS(content=list(blocks), stop_reason=stop)


class FakeClient:
    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        return self.script.pop(0)
