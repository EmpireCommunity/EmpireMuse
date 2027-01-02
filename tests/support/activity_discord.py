"""O Discord que responde pelas instâncias da Activity, no lugar do ``bot.http`` do principal."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import disnake

APP_ID = "123456789012345678"
INSTANCE = "i-segredo-gc-1-2"


def http_error(kind, status, text=""):
    return kind(NS(status=status, reason="falhou"), text)


class FakeDiscord:
    """``people`` por instância; uma que não está ali é 404. ``error``: a falha de toda consulta. ``gate``: segura as respostas."""

    def __init__(self):
        self.people: dict[str, list[str]] = {}
        self.location = {"id": "gc-1-2", "kind": "gc", "channel_id": "2", "guild_id": "1"}
        self.changes: dict = {}  # campos trocados na resposta
        self.error: Exception | None = None
        self.gate: asyncio.Event | None = None
        self.routes: list = []
        self.inside = self.most = 0

    async def request(self, route):
        self.routes.append(route)
        self.inside += 1
        self.most = max(self.most, self.inside)
        try:
            if self.gate is not None:
                await self.gate.wait()
            if self.error is not None:
                raise self.error
            instance_id = route.url.rpartition("/")[2]
            if instance_id not in self.people:
                raise http_error(disnake.NotFound, 404, instance_id)
            users = list(self.people[instance_id])
        finally:
            self.inside -= 1
        answer = {"application_id": APP_ID, "instance_id": instance_id, "launch_id": "9", "location": self.location}
        return {**answer, "users": users, **self.changes}

    def bot(self):
        return NS(application_id=int(APP_ID), http=self, appinfo=None)
