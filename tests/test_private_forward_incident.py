import json
import time

from test_dialogue import drain, private_ready
from test_photos import PhotoTransport, VisionModel, analyze, photo
from test_research import Fetch, ResearchModel
from test_rich_forwards import ForwardRelationModel, choose_forward_relation
from test_telegram import event, store_at

from zarya.dialogue import DialogueEngine
from zarya.openai_adapter import ModelResult
from zarya.operations import Operations
from zarya.photos import PhotoEngine
from zarya.research import ResearchEngine


class PairModel(ResearchModel):
    async def generate(self, request):
        if request.get("text", {}).get("format", {}).get("name") == "forward_relation":
            body = json.loads(request["input"])
            assert body["comment"]["message_id"] == 2
            assert body["forward"]["message_id"] == 3
            return ModelResult(text='{"relation":"together"}')
        return await super().generate(request)


async def test_private_generic_factcheck_uses_adjacent_forwarded_photo_caption(tmp_path):
    question = "Это правда? Фактчекни плз"
    caption = "В отчёте регулятора речь о финансовых обязательствах технологических компаний."
    async with store_at(tmp_path) as store:
        await private_ready(store)
        model = PairModel()
        model.intent = "search"
        dialogue = DialogueEngine(store, model)
        dialogue.research = research = ResearchEngine(store, model, Fetch())
        dialogue.photos = photos = PhotoEngine(store, VisionModel(), tmp_path)
        sent = int(time.time())
        await store.ingest("999", "zarya_test", [event(2, text=question, date=sent)])
        post = photo(3, caption=caption)
        post["message"].update(date=sent, forward_origin={"type": "channel"})
        await store.ingest("999", "zarya_test", [post])
        work = await dialogue.claim("999")
        assert work and work.get("route") == "forward_relation"
        await dialogue.execute(work)
        assert await dialogue.claim("999") == {"skip": True}
        assert not (await analyze(photos, PhotoTransport())).get("skip")
        assert await dialogue.claim("999") == {"skip": True}
        check = await research.claim("999")
        assert check and check["question"] == question
        assert check["material"].splitlines()[0] == caption
        await research.execute(check)
        answer = await dialogue.claim("999")
        assert answer and not answer["skip"]
        assert {source["message_id"] for source in answer["snapshot"]["source_manifest"]} == {2, 3}
        await dialogue.execute(answer)
        assert (await store.db.one("SELECT COUNT(*) FROM research_runs")) == (1,)
        assert (await store.db.one("SELECT COUNT(*) FROM dialogue_runs"))[0] == 1
        assert await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox WHERE job_id=?",
            (answer["job_id"],),
        ) == [(2,)]
        assert await dialogue.claim("999") is None


async def test_independent_private_forward_collects_its_photo_album_once(tmp_path):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        dialogue = DialogueEngine(store, ForwardRelationModel("separate"))
        vision = VisionModel()
        dialogue.photos = photos = PhotoEngine(store, vision, tmp_path)
        sent = int(time.time())
        first = photo(3, caption="Снимки выставки.", album="exhibit")
        second = photo(4, album="exhibit", file="second")
        for post in (first, second):
            post["message"].update(date=sent, forward_origin={"type": "channel"})
        await store.ingest(
            "999", "zarya_test", [event(2, text="Сколько дважды два?", date=sent), first, second]
        )
        await choose_forward_relation(dialogue)
        items = await store.db.all(
            "SELECT message_id,batch_id FROM photo_items ORDER BY message_id"
        )
        assert [item[0] for item in items] == [3, 4]
        assert items[0][1] == items[1][1]
        await drain(dialogue)
        await analyze(photos, PhotoTransport())
        await drain(dialogue)
        assert len(vision.calls) == 1
        assert await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox ORDER BY id"
        ) == [(2,), (3,)]


async def test_transport_only_consumes_forward_relation_and_reaches_service_job(tmp_path):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        sent = int(time.time())
        await store.ingest(
            "999",
            "zarya_test",
            [
                event(2, text="Что думаешь?", date=sent),
                event(3, text="Пересланный текст.", date=sent, forward_origin={"type": "channel"}),
                event(4, text="/start", date=sent),
            ],
        )
        assert await store.db.one("SELECT state FROM jobs WHERE kind='forward_relation'") == (
            "pending",
        )
        while await store.process_one("999"):
            pass
        assert await store.db.one("SELECT state FROM jobs WHERE kind='forward_relation'") == (
            "done",
        )
        assert (await store.db.one("SELECT COUNT(*) FROM outbox")) == (1,)


async def test_private_forward_call_is_in_private_operations_filter(tmp_path):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        dialogue = DialogueEngine(store, ForwardRelationModel("together"))
        sent = int(time.time())
        await store.ingest(
            "999",
            "zarya_test",
            [
                event(2, text="Можешь пояснить?", date=sent),
                event(3, text="Пересланный текст.", date=sent, forward_origin={"type": "channel"}),
            ],
        )
        await choose_forward_relation(dialogue)
        ops = Operations(store.db)
        all_calls = (await ops.overview(bot="999"))["calls"]
        private = await ops.overview(bot="999", scope="private", chat="42")
        assert len(all_calls) == private["summary"]["calls"] == 1
        assert private["calls"] == all_calls
        assert all_calls[0]["scope"] == "private"
