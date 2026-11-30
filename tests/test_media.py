import asyncio
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ.setdefault("BOT_TOKEN", "x")
os.environ.setdefault("GROUP_CHAT_ID", "-1")
os.environ.setdefault("ADMIN_IDS", "99")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot
import config

GROUP = -1
ADMIN = 99


class FakeBot:
    def __init__(self):
        self.sent = []
        self.send_video = AsyncMock(side_effect=self._record("video"))
        self.send_video_note = AsyncMock(side_effect=self._record("video_note"))
        self.send_animation = AsyncMock(side_effect=self._record("animation"))

    def _record(self, kind):
        async def record(**kwargs):
            self.sent.append((kind, kwargs))

        return record


def update_with(message, user_id=ADMIN):
    return SimpleNamespace(message=message, effective_user=SimpleNamespace(id=user_id))


def video_message(caption=None, entities=None, **media):
    reply = AsyncMock()
    fields = {
        "video": None, "video_note": None, "animation": None,
        "caption": caption, "caption_entities": entities, "reply_text": reply,
    }
    fields.update(media)
    return SimpleNamespace(**fields)


class AdminVideoTest(unittest.TestCase):
    def setUp(self):
        config.GROUP_CHAT_ID = GROUP
        config.ADMIN_IDS = {ADMIN}
        self.bot = FakeBot()
        self.context = SimpleNamespace(bot=self.bot)

    def run_handler(self, message, user_id=ADMIN):
        asyncio.run(bot.on_admin_video(update_with(message, user_id), self.context))
        return message.reply_text

    def test_admin_video_goes_to_the_group_with_its_caption(self):
        entities = [object()]
        message = video_message(
            caption="Festiwal 2026 🎉", entities=entities,
            video=SimpleNamespace(file_id="vid-1"),
        )
        reply = self.run_handler(message)
        self.assertEqual(
            self.bot.sent,
            [("video", {"chat_id": GROUP, "video": "vid-1", "caption": "Festiwal 2026 🎉",
                        "caption_entities": entities})],
        )
        reply.assert_awaited_once()
        self.assertIn("Wideo wysłane na grupę", reply.await_args.args[0])

    def test_captionless_video_sends_no_caption_fields(self):
        message = video_message(video=SimpleNamespace(file_id="vid-2"))
        self.run_handler(message)
        self.assertEqual(self.bot.sent, [("video", {"chat_id": GROUP, "video": "vid-2"})])

    def test_video_note_and_animation_keep_their_kind(self):
        note = video_message(video_note=SimpleNamespace(file_id="note-1"), caption="ignored")
        self.run_handler(note)
        self.assertEqual(self.bot.sent, [("video_note", {"chat_id": GROUP, "video_note": "note-1"})])

        self.bot.sent.clear()
        gif = video_message(animation=SimpleNamespace(file_id="gif-1"), caption="loop")
        self.run_handler(gif)
        self.assertEqual(
            self.bot.sent, [("animation", {"chat_id": GROUP, "animation": "gif-1", "caption": "loop"})]
        )

    def test_non_admin_is_told_and_nothing_is_sent(self):
        message = video_message(video=SimpleNamespace(file_id="vid-3"))
        reply = self.run_handler(message, user_id=5)
        self.assertEqual(self.bot.sent, [])
        self.assertIn("Tylko admini", reply.await_args.args[0])

    def test_a_failed_repost_is_reported_to_the_admin(self):
        message = video_message(video=SimpleNamespace(file_id="vid-4"))
        self.bot.send_video.side_effect = RuntimeError("chat not found")
        reply = self.run_handler(message)
        self.assertIn("Nie udało się wysłać na grupę", reply.await_args.args[0])

    def test_registered_handler_only_matches_private_media(self):
        import telegram
        from telegram.ext import MessageHandler

        old_token = config.BOT_TOKEN
        config.BOT_TOKEN = "123456:TESTTOKEN"
        try:
            app = bot.build_application()
        finally:
            config.BOT_TOKEN = old_token
        handler = next(
            h for h in app.handlers[0]
            if isinstance(h, MessageHandler) and h.callback is bot.on_admin_video
        )

        def tg_update(chat_type, media=None, text=None):
            message = {
                "message_id": 1,
                "date": 0,
                "chat": {"id": 99, "type": chat_type},
                "from": {"id": 99, "is_bot": False, "first_name": "Admin"},
            }
            if media == "video":
                message["video"] = {"file_id": "vid", "file_unique_id": "u", "width": 640,
                                    "height": 480, "duration": 10}
            elif media == "video_note":
                message["video_note"] = {"file_id": "note", "file_unique_id": "u",
                                         "length": 100, "duration": 10}
            elif media:
                message[media] = {"file_id": "gif", "file_unique_id": "u", "width": 200,
                                  "height": 200, "duration": 5}
            if text:
                message["text"] = text
            return telegram.Update.de_json({"update_id": 1, "message": message}, None)

        for media in ("video", "video_note", "animation"):
            self.assertTrue(handler.check_update(tg_update("private", media=media)), media)
            self.assertFalse(handler.check_update(tg_update("supergroup", media=media)), media)
        self.assertFalse(handler.check_update(tg_update("private", text="hello")))


if __name__ == "__main__":
    unittest.main()
