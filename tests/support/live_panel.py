"""O servidor do painel numa conexão ao vivo (``api/live.LiveLink``), sem rede: ``Panel`` abre abas, junta o que cada uma recebeu e diz o
que ela mostra. Os relógios são ``panel.clock`` e ``panel.wall``; ``panel.stuck`` segura os envios, como um painel que não lê."""

from __future__ import annotations

import asyncio
import json
import secrets
from types import SimpleNamespace as NS

from empiremuse.api.keys import ServiceKeys, key_fingerprint
from empiremuse.api.live import LiveLink
from empiremuse.panel.sessions import ActivityPlace, ActivitySessionStore, PanelUser, SessionStore
from empiremuse.player.refs import RefStore
from empiremuse.player.search import PlayerSearch
from tests.support.live_world import WALL_MS

KEY, OLD_KEY = "chave-atual-0123456789-abcdefghij", "chave-antiga-0123456789-abcdefghij"


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Panel:
    def __init__(self, pool, *, key=KEY):
        self.clock, self.wall = Clock(1000.0), Clock(WALL_MS / 1000)
        limits = NS(session_ttl_hours=24, session_idle_minutes=60)
        self.store, self.activity = SessionStore(limits, clock=self.wall), ActivitySessionStore(self.wall)
        self.store.add_user_listener(self.activity.destroy_user)
        keys = ServiceKeys(KEY, OLD_KEY, self.wall.now + 30)
        self.ctx = NS(pool=pool, store=self.store, activity_store=self.activity, keys=keys)
        self.ctx.clock, self.ctx.wall_clock = self.clock, self.wall
        self.ctx.player_search = PlayerSearch(pool, RefStore(self.clock))
        self.fingerprint = key_fingerprint(key)
        self.link = LiveLink(self.ctx, self.fingerprint, self._send)
        self.stuck: asyncio.Event | None = None
        self.waiting: list[str] = []  # quadros entregues ao envio e ainda não lidos pelo painel
        self.frames: list[dict] = []
        self.inbox: dict[str, list[dict]] = {}
        self.before_send = lambda message: None

    async def _send(self, text):
        self.waiting.append(text)
        if self.stuck is not None:
            await self.stuck.wait()
        self.waiting.remove(text)
        message = json.loads(text)
        self.frames.append(message)
        for sub in message.pop("to", ()):
            self.inbox.setdefault(sub, []).append(message)
        self.before_send(message)

    def login(self, uid, *, guild_id=None):
        user = PanelUser(str(uid), f"u{uid}", None, None)
        if guild_id is None:
            return self.store.create_api(user, (), self.fingerprint)
        return self.activity.create(user, ActivityPlace(guild_id, "i-1"), self.fingerprint)

    def open(self, token, sub=None):
        sub = sub or secrets.token_urlsafe(16)
        self.say(type="subscribe", sub=sub, token=token)
        return sub

    def say(self, **message):
        self.link.receive(json.dumps(message))

    async def tick(self, seconds=1.0):
        self.clock.now += seconds
        self.wall.now += seconds
        for _ in range(3):  # como ``LiveLink.run``: outra rodada se algo a pediu, sem esperar o segundo
            self.link.wake.clear()
            await self.link.round()
            await self.settle()
            if not self.link.wake.is_set():
                return

    @staticmethod
    async def settle():
        """As leituras feitas fora da rodada andam."""
        for _ in range(5):
            await asyncio.sleep(0)

    def got(self, sub):
        """O que a aba recebeu desde a última vez."""
        return self.inbox.pop(sub, [])

    def kinds(self, sub):
        return [message["type"] for message in self.got(sub)]
