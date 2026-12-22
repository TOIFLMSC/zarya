import json
import time

import pytest
from test_group_history import (
    HistoryModel,
    answer_group,
    chat_message,
    deliver,
    make_ready,
    ready,
)
from test_media import Processor, Speech, VideoModel, process
from test_photos import DocumentPhotoTransport, PhotoTransport, VisionModel, analyze
from test_telegram import store_at

from zarya import group_history
from zarya.dialogue import DialogueEngine
from zarya.media import MediaEngine
from zarya.photos import PhotoEngine


def attachment(mid, kind, **kwargs):
    file = {"file_id": f"file-{mid}", "duration": 4}
    if kind == "photo":
        value = [{"file_id": f"photo-{mid}", "width": 100, "height": 100}]
    elif kind == "document":
        value = {"file_id": f"photo-{mid}", "mime_type": "image/png"}
    else:
        value = file
    return chat_message(
        mid, "", int(time.time()), sender=51, name="Дима", **{kind: value}, **kwargs
    )


def engines(store, tmp_path, limit):
    model = HistoryModel()
    model.plan.update(period="recent", limit=limit)
    dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
    dialogue.media = MediaEngine(store, VideoModel(), Speech(), tmp_path / "media", Processor())
    dialogue.photos = PhotoEngine(store, VisionModel(), tmp_path / "photos")
    return dialogue, model


async def start_digest(store, dialogue):
    await make_ready(store)
    intent = await dialogue.claim("999")
    assert intent["route"] == group_history.INTENT
    await dialogue.execute(intent)
    assert (await dialogue.claim("999"))["skip"]


async def test_multimedia_digest_preserves_evidence_for_audit_reply_and_replay(tmp_path):
    async with store_at(tmp_path) as store:
        await ready(store)
        dialogue, model = engines(store, tmp_path, 200)
        now = int(time.time())
        await store.ingest(
            "999",
            "zarya_test",
            [
                *[chat_message(i, "Ну да", now, sender=52) for i in range(2, 198)],
                attachment(198, "voice"),
                attachment(199, "audio"),
                attachment(200, "video", caption="У входа"),
                attachment(201, "photo"),
                chat_message(202, "Заря, что обсуждали за последние 200 сообщений?", now),
            ],
        )
        assert await dialogue.media.claim("999") is None
        await start_digest(store, dialogue)
        await analyze(dialogue.photos, PhotoTransport())
        for _ in range(3):
            await process(dialogue.media)
        model.prose = "В голосовом спросили, чем факт отличается от мнения."
        generate = model.generate

        async def voice_reply(request):
            result = await generate(request)
            if request.get("text", {}).get("format", {}).get("name") == group_history.ANSWER:
                data = json.loads(result.text)
                data["points"][0]["sources"] = [{"message_id": 198, "speaker": 2}]
                result.text = json.dumps(data)
            return result

        model.generate = voice_reply
        work = await answer_group(store, dialogue, None, 202)
        messages = json.loads(work["request"]["input"])["messages"]
        voice, audio, video, photo = messages[-4:]
        assert voice["text"] == audio["text"] == photo["text"] == ""
        assert "факт" in voice["media"]["transcript"] == audio["media"]["transcript"]
        assert video["text"] == "У входа"
        assert "Красный фон" in video["media"]["observations"]
        assert "question_answer" not in video["media"]
        assert "факт" in video["media"]["transcript"]
        assert photo["media"]["visible_text"] == "Книжный клуб"
        assert len(work["snapshot"]["media_refs"]) == 3
        assert len(work["snapshot"]["photo_refs"]) == 1
        audited = json.loads(model.calls[-1]["input"])["points"][0]["sources"][0]
        assert audited["media"] == voice["media"]
        assert audited["text"] == ""
        bad = {"text": "Цитата", "quote": "факт", "sources": [{"message_id": 198, "speaker": 2}]}
        with pytest.raises(group_history.InvalidDraft, match="quote"):
            group_history.grounded_digest(
                json.dumps({"points": [bad]}),
                work["snapshot"]["group_history"],
                messages,
            )
        settings = await store.db.settings()
        replay = await dialogue.replay(work["run_id"], "paid", settings.version)
        assert replay["response"] == model.prose
        await deliver(store, work, 203)
        model.plan.update(follow_up=True, period=None, limit=None, focus="голосовое")
        model.scope = {"source": "history", "evidence": "в голосовом"}
        await store.ingest(
            "999",
            "zarya_test",
            [
                attachment(204, "voice"),
                chat_message(
                    205,
                    "А в голосовом что спрашивали?",
                    now,
                    reply_to_message={"message_id": 203, "from": {"id": 999}},
                ),
            ],
        )
        follow = await answer_group(store, dialogue, None, 205)
        assert json.loads(follow["request"]["input"])["messages"] == messages
        assert len(dialogue.media.speech.calls) == 3
        assert len(dialogue.photos.adapter.calls) == 1
        assert await dialogue.media.claim("999") is None
        async with store.db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=json_set(document,'$.photo_enabled',0)"
            )
        before = len(model.calls)
        with pytest.raises(ValueError, match="Фото недоступно"):
            await dialogue.replay(work["run_id"], "paid", settings.version)
        assert len(model.calls) == before
        assert await store.claim_delivery("999") is None


@pytest.mark.parametrize("attribution", [False, True])
async def test_disabled_handlers_or_quote_lookup_do_not_start_media(tmp_path, attribution):
    async with store_at(tmp_path) as store:
        await ready(store)
        dialogue, model = engines(store, tmp_path, 3)
        if attribution:
            model.plan["attribution"] = True
            model.quote = "Вход со двора"
        else:
            async with store.db.transaction() as conn:
                await conn.execute(
                    "UPDATE settings SET document=json_set(document,"
                    "'$.media_enabled',0,'$.photo_enabled',0)"
                )
        await store.ingest(
            "999",
            "zarya_test",
            [
                attachment(2, "video", caption="Вход со двора"),
                attachment(3, "voice"),
                attachment(4, "document"),
                chat_message(
                    5,
                    "Заря, кто сказал про двор?" if attribution else "Заря, что было?",
                    int(time.time()),
                ),
            ],
        )
        work = await answer_group(store, dialogue, None, 5)
        selected = json.loads(work["request"]["input"])["messages"]
        assert selected[0]["text"] == "Вход со двора"
        assert all("media" not in m for m in selected)
        assert await store.db.one("SELECT count(*) FROM media_runs") == (0,)
        assert await store.db.one("SELECT count(*) FROM photo_batches") == (0,)


@pytest.mark.parametrize("limit", [1, 2])
async def test_album_evidence_requires_entire_selected_album(tmp_path, limit):
    async with store_at(tmp_path) as store:
        await ready(store)
        dialogue, _ = engines(store, tmp_path, limit)
        await store.ingest(
            "999",
            "zarya_test",
            [
                attachment(2, "photo", media_group_id="a"),
                attachment(3, "photo", media_group_id="a"),
                chat_message(4, "Заря, о чём говорили?", int(time.time())),
            ],
        )
        await analyze(dialogue.photos, PhotoTransport())
        work = await answer_group(store, dialogue, None, 4)
        selected = json.loads(work["request"]["input"])["messages"]
        evidence = [m["media"] for m in selected if "media" in m]
        assert len(evidence) == len(work["snapshot"]["photo_refs"]) == limit - 1
        if evidence:
            assert evidence[0]["album_messages"] == [2, 3]


async def test_digest_limits_new_work_across_claims_and_honors_edits(tmp_path):
    async with store_at(tmp_path) as store:
        await ready(store)
        dialogue, _ = engines(store, tmp_path, 11)
        await store.ingest(
            "999",
            "zarya_test",
            [
                *[attachment(i, "voice") for i in range(2, 12)],
                attachment(12, "document"),
                chat_message(13, "Заря, что обсуждали?", int(time.time())),
            ],
        )
        await start_digest(store, dialogue)
        await analyze(dialogue.photos, DocumentPhotoTransport())
        for _ in range(9):
            await process(dialogue.media)
        work = await answer_group(store, dialogue, None, 13)
        messages = json.loads(work["request"]["input"])["messages"]
        assert [m["message_id"] for m in messages if "media" in m] == list(range(3, 13))
        assert await store.db.one("SELECT count(*) FROM media_runs") == (9,)
        assert await store.db.one("SELECT request_job_id FROM photo_batches") == (work["job_id"],)
        edited = chat_message(12, "Новое сообщение.", int(time.time()), sender=51)
        await store.ingest(
            "999", "zarya_test", [{"update_id": 14, "edited_message": edited["message"]}]
        )
        assert await store.claim_delivery("999") is None


async def test_new_digest_can_analyze_file_cancelled_before_payment(tmp_path):
    async with store_at(tmp_path) as store:
        await ready(store)
        dialogue, _ = engines(store, tmp_path, 5)
        now = int(time.time())
        await store.ingest(
            "999",
            "zarya_test",
            [
                attachment(2, "document"),
                chat_message(3, "Заря, о чём говорили?", now),
            ],
        )
        await start_digest(store, dialogue)
        async with store.db.transaction() as conn:
            await conn.execute("UPDATE jobs SET state='cancelled' WHERE state='pending'")
        transport = DocumentPhotoTransport()
        assert (await analyze(dialogue.photos, transport))["skip"]
        assert not transport.downloads
        assert await store.db.one("SELECT error_code FROM photo_batches") == ("stale_request",)
        await store.ingest("999", "zarya_test", [chat_message(4, "Заря, что обсуждали?", now)])
        await start_digest(store, dialogue)
        await analyze(dialogue.photos, transport)
        work = await answer_group(store, dialogue, None, 4)
        assert transport.downloads == ["photo-2"]
        assert len(work["snapshot"]["photo_refs"]) == 1


async def test_ten_new_videos_fit_one_digest_and_the_eleventh_is_not_queued(tmp_path):
    async with store_at(tmp_path) as store:
        await ready(store)
        dialogue, _ = engines(store, tmp_path, 11)
        await store.ingest(
            "999",
            "zarya_test",
            [
                *[attachment(i, "video") for i in range(2, 13)],
                chat_message(13, "Заря, о чём говорили?", int(time.time())),
            ],
        )
        await start_digest(store, dialogue)
        assert await store.db.all(
            "SELECT message_id FROM media_runs WHERE state='queued' ORDER BY message_id"
        ) == [(i,) for i in range(3, 13)]
        for _ in range(10):
            await process(dialogue.media)
        work = await answer_group(store, dialogue, None, 13)
        assert len(work["snapshot"]["media_refs"]) == 10
        assert len(dialogue.media.speech.calls) == 10
        assert await dialogue.media.claim("999") is None


@pytest.mark.parametrize("reason", ["request_media_limit", "stale_request"])
async def test_first_paid_admission_uses_current_video_settings(tmp_path, reason):
    async with store_at(tmp_path) as store:
        await ready(store)
        dialogue, _ = engines(store, tmp_path, 2)
        long = attachment(2, "video")
        long["message"]["video"]["duration"] = 90
        await store.ingest(
            "999",
            "zarya_test",
            [
                long,
                attachment(3, "video"),
                chat_message(4, "Заря, о чём говорили?", int(time.time())),
            ],
        )
        async with store.db.transaction() as conn:
            await conn.execute(
                "INSERT INTO media_runs(bot_id,chat_id,scope,access_version,message_id,event_id,"
                "kind,file_id,state,processing_version,asr_model,model,settings_version,limits,"
                "created_at,error_code) SELECT bot_id,chat_id,'group',access_version,message_id,"
                "event_id,'video','file','unavailable','fixture','old','old',1,"
                "'{\"video\":120}','now',? FROM participant_messages WHERE message_id IN (2,3)",
                (reason,),
            )
            await conn.execute(
                "UPDATE settings SET document=json_set(document,'$.video_max_seconds',10,"
                "'$.video_max_frames',2,'$.asr_model','gpt-4o-transcribe')"
            )
        await start_digest(store, dialogue)
        assert await store.db.all(
            "SELECT message_id,state,error_code,json_extract(limits,'$.video'),"
            "json_extract(limits,'$.frames'),asr_model FROM media_runs ORDER BY message_id"
        ) == [
            (2, "unavailable", "duration_limit", 10, 2, "gpt-4o-transcribe"),
            (3, "queued", None, 10, 2, "gpt-4o-transcribe"),
        ]
        await process(dialogue.media)
        assert await dialogue.media.claim("999") is None
        assert len(dialogue.media.speech.calls) == 1


async def test_full_digest_budget_does_not_start_older_paid_work(tmp_path):
    async with store_at(tmp_path) as store:
        await ready(store)
        dialogue, _ = engines(store, tmp_path, 23)
        await store.ingest(
            "999",
            "zarya_test",
            [
                *[attachment(i, "voice") for i in range(2, 25)],
                chat_message(25, "Заря, о чём говорили?", int(time.time())),
            ],
        )
        async with store.db.transaction() as conn:
            await conn.execute(
                "INSERT INTO media_runs(bot_id,chat_id,scope,access_version,message_id,event_id,"
                "kind,file_id,state,processing_version,asr_model,model,settings_version,limits,"
                "created_at,transcript) SELECT bot_id,chat_id,'group',access_version,message_id,"
                "event_id,'voice','voice','completed','fixture','asr','vision',1,'{}','now',? "
                "FROM participant_messages WHERE message_id BETWEEN 5 AND 24",
                ("а" * 3982,),
            )
        work = await answer_group(store, dialogue, None, 25)
        assert len(work["snapshot"]["media_refs"]) == 20
        assert await store.db.one("SELECT count(*) FROM media_runs") == (20,)
        assert await dialogue.media.claim("999") is None
