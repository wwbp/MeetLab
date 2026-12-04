"""GET /conversations/{id}/utterances: a conversation's turns as data, in order, with exact
times and who spoke (bot or person). The load test scores what the bot heard and said
from it (quality.py); a researcher can read it too. Against the running local runner, like
test_recordings_transcript.py; the conversation is seeded with its own short-lived engine."""
import asyncio
import os
import unittest
import uuid
from datetime import datetime, timezone

from tests import _http

BASE = os.environ.get("AGENT_RUNNER_URL", "http://localhost:7860")
AUTH = {"Authorization": f"Bearer {os.environ.get('BOT_RUNNER_SECRET', 'changeme')}"}


async def _seed(conv_id: str):
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.dialects.postgresql import insert

    from meetlab_core.db.models import Conversation, Speaker, Utterance
    from meetlab_core.db.url import database_url

    engine = create_async_engine(database_url(os.environ))
    person, bot = f"load_000_{conv_id[:6]}", f"bot_{conv_id[:6]}"
    async with engine.begin() as db:
        await db.execute(insert(Conversation).values(id=conv_id, room_name=f"utt-{conv_id[:6]}",
                                                     started_at=datetime.now(timezone.utc), status="completed"))
        await db.execute(insert(Speaker).values([{"id": person, "meta": {}}, {"id": bot, "meta": {"role": "bot"}}]))
        await db.execute(insert(Utterance).values([
            {"id": uuid.uuid4().hex, "speaker_id": bot, "conv_id": conv_id, "ts": 1000.0, "text": "Hello there."},
            {"id": uuid.uuid4().hex, "speaker_id": person, "conv_id": conv_id, "ts": 1003.5, "text": "What is new?",
             "meta": {"source": "chat"}},
            {"id": uuid.uuid4().hex, "speaker_id": bot, "conv_id": conv_id, "ts": 1005.25, "text": "Not much."},
        ]))
    await engine.dispose()


async def _seed_people(conv_id: str):
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.dialects.postgresql import insert

    from meetlab_core.db.models import Conversation, Speaker, Utterance
    from meetlab_core.db.url import database_url

    engine = create_async_engine(database_url(os.environ))
    ana, ben, bot = f"Ana__{conv_id[:6]}", f"Ben__{conv_id[:6]}", f"bot_{conv_id[:6]}"
    async with engine.begin() as db:
        await db.execute(insert(Conversation).values(id=conv_id, room_name=f"ppl-{conv_id[:6]}",
                                                     started_at=datetime.now(timezone.utc), status="completed"))
        await db.execute(insert(Speaker).values([
            {"id": ana, "meta": {"role": "participant", "display_name": "Ana", "prolific_id": "5f2a91b3c4d5e6f708192a3b"}},
            {"id": ben, "meta": {"role": "participant", "display_name": "Ben", "prolific_id_invalid": "oops"}},
            {"id": bot, "meta": {"role": "bot"}}]))
        await db.execute(insert(Utterance).values([
            {"id": uuid.uuid4().hex, "speaker_id": ana, "conv_id": conv_id, "ts": 1.0, "text": "Hi."},
            {"id": uuid.uuid4().hex, "speaker_id": ana, "conv_id": conv_id, "ts": 3.0, "text": "Again."},
            {"id": uuid.uuid4().hex, "speaker_id": ben, "conv_id": conv_id, "ts": 2.0, "text": "Hello."},
            {"id": uuid.uuid4().hex, "speaker_id": bot, "conv_id": conv_id, "ts": 2.5, "text": "Welcome."}]))
    await engine.dispose()
    return ana, ben


class TestConversationSpeakers(unittest.TestCase):
    """GET /conversations/{id}/speakers: who took part, with the Prolific ID a paid study is
    matched on (the payment export researchers wrote SQL for). People only, not the bot."""

    def test_each_person_once_with_their_prolific_id(self):
        conv_id = str(uuid.uuid4())
        ana, ben = asyncio.run(_seed_people(conv_id))
        r = _http.get(f"{BASE}/conversations/{conv_id}/speakers", headers=AUTH, timeout=10)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["speakers"], [
            {"speaker": ana, "display_name": "Ana", "prolific_id": "5f2a91b3c4d5e6f708192a3b", "prolific_id_invalid": None,
             "first_spoke_at": "1970-01-01T00:00:01+00:00"},
            {"speaker": ben, "display_name": "Ben", "prolific_id": None, "prolific_id_invalid": "oops",
             "first_spoke_at": "1970-01-01T00:00:02+00:00"},
        ])
        # The console's people CSV names the room and when the meeting started.
        self.assertEqual(r.json()["room_name"], f"ppl-{conv_id[:6]}")
        self.assertTrue(r.json()["started_at"])

    def test_an_unknown_conversation_is_404(self):
        self.assertEqual(_http.get(f"{BASE}/conversations/{uuid.uuid4()}/speakers", headers=AUTH, timeout=10).status_code, 404)


class TestRoomSpeakers(unittest.TestCase):
    """GET /rooms/{room}/speakers: everyone who spoke in any of a room's sessions, the evidence
    meet needs before it issues a completion code (docs/study-support.md)."""

    def test_people_who_spoke_in_the_room(self):
        conv_id = str(uuid.uuid4())
        ana, ben = asyncio.run(_seed_people(conv_id))
        r = _http.get(f"{BASE}/rooms/ppl-{conv_id[:6]}/speakers", headers=AUTH, timeout=10)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([s["prolific_id"] for s in r.json()["speakers"]], ["5f2a91b3c4d5e6f708192a3b", None])

    def test_a_room_nobody_spoke_in_has_none(self):
        r = _http.get(f"{BASE}/rooms/nobody-{uuid.uuid4().hex[:6]}/speakers", headers=AUTH, timeout=10)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["speakers"], [])


class TestConversationListChecks(unittest.TestCase):
    """GET /conversations carries each session's checks (session_checks.py): the bot flag and
    the people's and the bot's turn counts, so the Meetings page can flag a session."""

    def _listed(self, conv_id):
        r = _http.get(f"{BASE}/conversations?limit=200", headers=AUTH, timeout=10)
        self.assertEqual(r.status_code, 200, r.text)
        return next(c for c in r.json()["conversations"] if c["id"] == conv_id)

    def test_the_counts_split_people_from_the_bot(self):
        conv_id = str(uuid.uuid4())
        asyncio.run(_seed(conv_id))  # the bot spoke twice, one person once
        got = self._listed(conv_id)
        self.assertEqual(got["checks"], {"bot_dropped": None, "few_turns": True, "human_turns": 1, "bot_turns": 2,
                                         "min_human_turns": 3})
        self.assertEqual(got["utterance_count"], 3)

    def test_a_dead_bot_that_was_replaced_says_so_on_both_sessions(self):
        dead, new = str(uuid.uuid4()), str(uuid.uuid4())
        asyncio.run(_seed_replaced(dead, new))
        self.assertEqual(self._listed(dead)["checks"]["bot_dropped"], "dropped_replaced")
        self.assertEqual(self._listed(new)["checks"]["bot_dropped"], "replacement")
        self.assertFalse(self._listed(new)["checks"]["few_turns"])  # it is still running


async def _seed_replaced(dead: str, new: str):
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.dialects.postgresql import insert

    from meetlab_core.db.models import Conversation
    from meetlab_core.db.url import database_url

    engine = create_async_engine(database_url(os.environ))
    now = datetime.now(timezone.utc)
    async with engine.begin() as db:
        await db.execute(insert(Conversation).values([
            {"id": dead, "room_name": f"chk-{dead[:6]}", "started_at": now, "ended_at": now, "status": "error",
             "meta": {"ended_by": "crashed"}},
            {"id": new, "room_name": f"chk-{dead[:6]}", "started_at": now, "ended_at": None, "status": "running",
             "meta": {"resumes": dead}}]))
    await engine.dispose()


class TestConversationUtterances(unittest.TestCase):
    def test_turns_in_order_with_times_and_who_spoke(self):
        conv_id = str(uuid.uuid4())
        asyncio.run(_seed(conv_id))
        r = _http.get(f"{BASE}/conversations/{conv_id}/utterances", headers=AUTH, timeout=10)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([(u["bot"], u["ts"], u["text"]) for u in r.json()["utterances"]],
                         [(True, 1000.0, "Hello there."), (False, 1003.5, "What is new?"), (True, 1005.25, "Not much.")])

    def test_a_typed_turn_says_so(self):
        # Chat becomes a turn like speech; researchers need to tell them apart (user, 2026-10-05).
        conv_id = str(uuid.uuid4())
        asyncio.run(_seed(conv_id))
        r = _http.get(f"{BASE}/conversations/{conv_id}/utterances", headers=AUTH, timeout=10)
        self.assertEqual([u["source"] for u in r.json()["utterances"]], [None, "chat", None])

    def test_an_unknown_conversation_is_404(self):
        r = _http.get(f"{BASE}/conversations/{uuid.uuid4()}/utterances", headers=AUTH, timeout=10)
        self.assertEqual(r.status_code, 404)

    def test_it_needs_the_runner_key(self):
        r = _http.get(f"{BASE}/conversations/{uuid.uuid4()}/utterances", timeout=10)
        self.assertIn(r.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
