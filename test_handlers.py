"""Pruebas del flujo de audio sin depender de Telegram ni Groq."""

import asyncio
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from groq import RateLimitError
from telegram.error import TelegramError

import handlers
from config import LONG_AUDIO_THRESHOLD_SECONDS, MAX_FILE_SIZE_BYTES, MAX_TELEGRAM_LENGTH


class FakeStatusMessage:
    """Mensaje mínimo para observar las respuestas del handler."""

    def __init__(self) -> None:
        self.texts = []
        self.deleted = False

    async def edit_text(self, text: str) -> None:
        self.texts.append(text)

    async def delete(self) -> None:
        self.deleted = True

    async def reply_text(self, text: str, **kwargs: object) -> "FakeStatusMessage":
        self.texts.append(text)
        return self


class FakeIncomingMessage(FakeStatusMessage):
    """Mensaje de voz de prueba con metadatos configurables."""

    def __init__(self, size: int, duration: int) -> None:
        super().__init__()
        self.message_id = 123
        self.chat_id = 456
        self.voice = SimpleNamespace(file_id="file-id", file_size=size, duration=duration)
        self.audio = None
        self.video_note = None
        self.status = FakeStatusMessage()

    async def reply_text(self, text: str, **kwargs: object) -> FakeStatusMessage:
        self.texts.append(text)
        if text.startswith("Procesando"):
            return self.status
        return self


class FakeTelegramFile:
    """Descarga un archivo temporal no vacío para las pruebas."""

    async def download_to_drive(self, path: str) -> None:
        Path(path).write_bytes(b"audio")


def make_context() -> SimpleNamespace:
    return SimpleNamespace(
        bot=SimpleNamespace(
            get_file=AsyncMock(return_value=FakeTelegramFile()),
            delete_message=AsyncMock(),
        ),
        user_data={"output_mode": "transcription"},
        application=SimpleNamespace(
            bot_data={},
            update_persistence=AsyncMock(),
        ),
    )


class HandleAudioTests(unittest.IsolatedAsyncioTestCase):
    def test_mode_selector_uses_compact_button_labels(self) -> None:
        keyboard = handlers._mode_inline_keyboard("transcription")
        button_texts = [button.text for row in keyboard.inline_keyboard for button in row]

        self.assertEqual(
            button_texts,
            ["Transcripción", "Resumen", "Transcripción + resumen"],
        )

    async def test_mode_selection_persists_immediately(self) -> None:
        query = SimpleNamespace(
            data="mode:summary",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        context = make_context()

        await handlers.handle_mode_callback(SimpleNamespace(callback_query=query), context)

        self.assertEqual(context.user_data["output_mode"], "summary")
        context.application.update_persistence.assert_awaited_once()
        query.edit_message_text.assert_awaited_once()

    async def test_queues_forwarded_audio_until_mode_is_selected(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        message.forward_origin = SimpleNamespace(
            sender_user=SimpleNamespace(first_name="Lucía", last_name="Martín")
        )
        context = make_context()

        await handlers.handle_audio(SimpleNamespace(message=message), context)

        self.assertEqual(len(context.user_data["pending_forwarded_audios"]), 1)
        self.assertEqual(context.user_data["pending_forwarded_audios"][0]["message_id"], 123)
        self.assertEqual(
            context.user_data["pending_forwarded_audios"][0]["summary_author"],
            "Lucía Martín",
        )
        self.assertIn("Elige el resultado", message.texts[0])
        context.bot.get_file.assert_not_awaited()

    async def test_forwarded_audio_selector_uses_retention_reply(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        message.forward_origin = SimpleNamespace()
        context = make_context()
        selector_message = SimpleNamespace(chat_id=456, message_id=789)

        with patch(
            "handlers._reply_with_retention", new=AsyncMock(return_value=selector_message)
        ) as reply_with_retention:
            await handlers.handle_audio(SimpleNamespace(message=message), context)

        reply_with_retention.assert_awaited_once()
        self.assertIs(reply_with_retention.await_args.args[0], message)
        self.assertIs(reply_with_retention.await_args.args[1], context)

    async def test_reuses_recent_forward_selector_for_batch(self) -> None:
        context = make_context()
        for _ in range(2):
            message = FakeIncomingMessage(size=1024, duration=10)
            message.forward_origin = SimpleNamespace()
            with patch(
                "handlers._reply_with_retention",
                new=AsyncMock(return_value=SimpleNamespace(chat_id=456, message_id=789)),
            ) as reply_with_retention:
                await handlers.handle_audio(SimpleNamespace(message=message), context)

        self.assertEqual(len(context.user_data["pending_forwarded_audios"]), 2)
        reply_with_retention.assert_not_awaited()
        context.bot.delete_message.assert_not_awaited()

    async def test_replaces_stale_forward_selector_instead_of_queueing_silently(self) -> None:
        context = make_context()
        context.user_data["pending_forwarded_audios"] = [{"file_id": "old"}]
        context.user_data[handlers.FORWARD_SELECTOR_KEY] = {
            "chat_id": 456,
            "message_id": 111,
            "sent_at": 0,
        }
        message = FakeIncomingMessage(size=1024, duration=10)
        message.forward_origin = SimpleNamespace()

        with patch(
            "handlers._reply_with_retention",
            new=AsyncMock(return_value=SimpleNamespace(chat_id=456, message_id=222)),
        ) as reply_with_retention:
            await handlers.handle_audio(SimpleNamespace(message=message), context)

        reply_with_retention.assert_awaited_once()
        context.bot.delete_message.assert_awaited_once_with(chat_id=456, message_id=111)
        self.assertEqual(context.user_data[handlers.FORWARD_SELECTOR_KEY]["message_id"], 222)
        self.assertEqual(len(context.user_data["pending_forwarded_audios"]), 2)

    async def test_selected_forwarded_batch_is_removed_before_processing(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        query = SimpleNamespace(
            data="batch_mode:summary",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=message,
        )
        context = make_context()
        audio_data = {
            "file_id": "file-id",
            "ext": "ogg",
            "duration": 10,
            "size": 1024,
            "audio_type": "Nota de voz",
        }
        context.user_data["pending_forwarded_audios"] = [audio_data]
        context.user_data[handlers.FORWARD_SELECTOR_KEY] = {"chat_id": 456, "message_id": 789}

        with patch("handlers._process_audio", new=AsyncMock()) as process_audio:
            await handlers.handle_mode_callback(
                SimpleNamespace(callback_query=query), context
            )

        self.assertNotIn("pending_forwarded_audios", context.user_data)
        self.assertNotIn(handlers.FORWARD_SELECTOR_KEY, context.user_data)
        context.application.update_persistence.assert_awaited_once()
        process_audio.assert_awaited_once_with(audio_data, message, context)
        self.assertTrue(message.deleted)

    async def test_rejects_unknown_file_size(self) -> None:
        message = FakeIncomingMessage(size=0, duration=10)
        context = make_context()

        await handlers.handle_audio(SimpleNamespace(message=message), context)

        self.assertIn("No se pudo validar el tamaño", message.texts[0])
        context.bot.get_file.assert_not_awaited()

    async def test_rejects_file_over_limit_before_download(self) -> None:
        message = FakeIncomingMessage(size=MAX_FILE_SIZE_BYTES + 1, duration=10)
        context = make_context()

        await handlers.handle_audio(SimpleNamespace(message=message), context)

        self.assertIn("supera el límite", message.texts[0])
        context.bot.get_file.assert_not_awaited()

    async def test_processes_short_audio(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        context = make_context()

        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))) as transcribe:
            with patch("handlers.stream_text", new=AsyncMock(return_value=message)):
                await handlers.handle_audio(SimpleNamespace(message=message), context)

        transcribe.assert_awaited_once()
        self.assertTrue(message.deleted)

    async def test_deletes_forwarded_audio_after_processing(self) -> None:
        message = FakeStatusMessage()
        context = make_context()
        audio_data = {
            "file_id": "file-id",
            "ext": "ogg",
            "duration": 10,
            "size": 1024,
            "audio_type": "Nota de voz",
            "message_id": 789,
            "chat_id": 456,
        }

        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))):
            with patch("handlers.stream_text", new=AsyncMock(return_value=message)):
                await handlers._process_audio(audio_data, message, context)

        context.bot.delete_message.assert_awaited_once_with(chat_id=456, message_id=789)

    async def test_summary_heading_uses_forwarded_sender_name(self) -> None:
        message = FakeStatusMessage()
        context = make_context()
        context.user_data["output_mode"] = "summary"
        audio_data = {
            "file_id": "file-id",
            "ext": "ogg",
            "duration": 10,
            "size": 1024,
            "audio_type": "Nota de voz",
            "summary_author": "Lucía Martín",
        }

        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))):
            with patch("handlers.summarize", new=AsyncMock(return_value="• Plan: detalle")):
                await handlers._process_audio(audio_data, message, context)

        self.assertTrue(any(text.startswith("Resumen de Lucía Martín:") for text in message.texts))

    async def test_parallel_audio_summaries_are_serialized(self) -> None:
        messages = [
            FakeIncomingMessage(size=1024, duration=10),
            FakeIncomingMessage(size=1024, duration=10),
        ]
        context = make_context()
        context.user_data["output_mode"] = "summary"
        active_summaries = 0
        max_active_summaries = 0

        async def summarize_with_overlap_guard(
            text: str, *, operation_id: str | None = None, on_rate_limit_wait=None,
            on_extra_requests=None,
        ) -> str:
            nonlocal active_summaries, max_active_summaries
            active_summaries += 1
            max_active_summaries = max(max_active_summaries, active_summaries)
            await asyncio.sleep(0.01)
            active_summaries -= 1
            return "• Plan: detalle"

        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))):
            with patch("handlers.summarize", new=summarize_with_overlap_guard):
                await asyncio.gather(
                    *(
                        handlers.handle_audio(SimpleNamespace(message=message), context)
                        for message in messages
                    )
                )

        self.assertEqual(max_active_summaries, 1)
        self.assertTrue(
            all(
                any(text.startswith("Resumen:") for text in message.texts)
                for message in messages
            )
        )

    def test_summary_timeout_scales_with_actual_chunk_count(self) -> None:
        source = "Un asunto. " * 3000
        chunk_count = len(handlers._summary_chunks(source))
        self.assertGreater(chunk_count, 1)
        self.assertEqual(
            handlers._estimate_summary_timeout(source),
            (2 * chunk_count - 1) * handlers._estimate_summary_timeout("Breve"),
        )

    async def test_long_summary_is_sent_in_parts_with_retention(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        context = make_context()
        context.user_data["output_mode"] = "summary"
        summary = "\n\n".join(
            f"• Tema {index}: " + "detalle " * 40 for index in range(40)
        )
        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))):
            with patch("handlers.summarize", new=AsyncMock(return_value=summary)):
                with patch(
                    "handlers.reply_with_retention",
                    wraps=handlers.reply_with_retention,
                ) as reply:
                    await handlers.handle_audio(SimpleNamespace(message=message), context)

        expected = handlers.split_text(f"Resumen:\n\n{summary}")
        sent = [
            text for text in message.texts
            if text != "Preparando resumen..." and not text.startswith("Procesando")
        ]
        self.assertEqual(sent, expected)
        self.assertTrue(all(len(text) <= MAX_TELEGRAM_LENGTH for text in sent))
        self.assertGreater(len(sent), 1)
        # El primer bloque edita el mensaje de estado, ya registrado para retencion.
        self.assertEqual(reply.await_count, len(expected) + 1)

    async def test_summary_failure_remains_visible(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        context = make_context()
        context.user_data["output_mode"] = "summary"
        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))):
            with patch("handlers.summarize", new=AsyncMock(side_effect=ValueError("JSON inválido"))):
                with self.assertLogs("handlers", level="ERROR"):
                    await handlers.handle_audio(SimpleNamespace(message=message), context)
        self.assertTrue(any("No se pudo generar el resumen" in text for text in message.texts))

    async def test_summary_wait_extends_timeout_and_updates_status(self) -> None:
        status = FakeStatusMessage()

        async def slow_summary(text, *, operation_id, on_rate_limit_wait, on_extra_requests):
            await on_rate_limit_wait(0.08)
            await asyncio.sleep(0.04)
            await on_rate_limit_wait(None)
            return "Resumen completo"

        with patch("handlers.summarize", new=slow_summary):
            result = await handlers._summarize_with_timeout("texto", "id", status, 0.02)
        self.assertEqual(result, "Resumen completo")
        self.assertIn("Esperando", status.texts[0])
        self.assertEqual(status.texts[1], "Continuando con el resumen...")

    async def test_adaptive_split_extends_summary_timeout(self) -> None:
        async def split_summary(text, *, operation_id, on_rate_limit_wait, on_extra_requests):
            on_extra_requests(1)
            await asyncio.sleep(0.04)
            return "Resumen completo"

        with patch("handlers.summarize", new=split_summary):
            result = await handlers._summarize_with_timeout("texto", "id", FakeStatusMessage(), 0.02)
        self.assertEqual(result, "Resumen completo")

    async def test_summary_quota_wait_is_visible_until_summary_is_delivered(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        context = make_context()
        context.user_data["output_mode"] = "summary"
        request = httpx.Request("POST", "https://example.invalid")
        error = RateLimitError(
            "Please try again in 47.7s",
            response=httpx.Response(429, headers={"retry-after": "2"}, request=request),
            body=None,
        )
        response = '[{"tema":"Plan","resumen":"Detalle","posicion_inicial":0}]'
        call = AsyncMock(side_effect=[error, response])
        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))):
            with patch("summarizer._summarize_request", new=call):
                with patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
                    with self.assertLogs("summarizer", level="WARNING"):
                        await handlers.handle_audio(SimpleNamespace(message=message), context)
        sleep.assert_awaited_once_with(49.7)
        self.assertTrue(any("Esperando aproximadamente 50 segundos" in t for t in message.texts))
        self.assertIn("Continuando con el resumen...", message.texts)
        self.assertTrue(any(t.startswith("Resumen:") for t in message.texts))

    async def test_repeated_quota_errors_update_status_and_deliver_summary(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        context = make_context()
        context.user_data["output_mode"] = "summary"
        request = httpx.Request("POST", "https://example.invalid")
        errors = [
            RateLimitError(
                f"Please try again in {seconds}s",
                response=httpx.Response(429, request=request), body=None,
            )
            for seconds in ("8", "37.86")
        ]
        result = '[{"tema":"Plan","resumen":"Detalle","posicion_inicial":0}]'
        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))):
            with patch("summarizer._summarize_request", new=AsyncMock(side_effect=[*errors, result])):
                with patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
                    with self.assertLogs("summarizer", level="WARNING"):
                        await handlers.handle_audio(SimpleNamespace(message=message), context)
        self.assertEqual([x.args[0] for x in sleep.await_args_list], [10.0, 39.86])
        self.assertTrue(any("10 segundos" in t for t in message.texts))
        self.assertTrue(any("40 segundos" in t for t in message.texts))
        self.assertTrue(any(t.startswith("Resumen:") for t in message.texts))
        self.assertFalse(any("No se pudo generar" in t for t in message.texts))

    async def test_truncated_merge_after_quota_wait_delivers_both_parts(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        context = make_context()
        context.user_data["output_mode"] = "summary"
        request = httpx.Request("POST", "https://example.invalid")
        error = RateLimitError(
            "Please try again in 5.52s",
            response=httpx.Response(429, request=request), body=None,
        )

        def result(content: str, reason: str = "stop") -> SimpleNamespace:
            return SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=reason)
            ])

        outputs = [
            result('[{"tema":"Fecha","resumen":"Viernes","posicion_inicial":0}]'),
            result('[{"tema":"Responsable","resumen":"Ana","posicion_inicial":0}]'),
            error,
            result('[{"tema":"incompleto"', "length"),
        ]
        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))):
            with patch("summarizer._summary_chunks", return_value=["Inicio", "Final"]):
                with patch("summarizer.groq_client.chat.completions.create",
                           new=AsyncMock(side_effect=outputs)):
                    with patch("summarizer.asyncio.sleep", new=AsyncMock()):
                        with self.assertLogs("summarizer", level="WARNING"):
                            await handlers.handle_audio(SimpleNamespace(message=message), context)
        delivered = "\n".join(message.texts)
        self.assertIn("Esperando aproximadamente 8 segundos", delivered)
        self.assertIn("Continuando con el resumen", delivered)
        self.assertNotIn("Aviso:", delivered)
        self.assertIn("Viernes", delivered)
        self.assertIn("Ana", delivered)
        self.assertNotIn("No se pudo generar el resumen", delivered)
        self.assertNotIn("incompleto", delivered)

    async def test_summary_timeout_still_cancels_stalled_work(self) -> None:
        cancelled = asyncio.Event()

        async def stalled_summary(text, *, operation_id, on_rate_limit_wait, on_extra_requests):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with patch("handlers.summarize", new=stalled_summary):
            with self.assertRaises(asyncio.TimeoutError):
                await handlers._summarize_with_timeout("texto", "id", FakeStatusMessage(), 0.01)
        self.assertTrue(cancelled.is_set())

    async def test_cancelling_summary_cancels_active_task(self) -> None:
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def stalled_summary(text, *, operation_id, on_rate_limit_wait, on_extra_requests):
            try:
                await on_rate_limit_wait(30)
                started.set()
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with patch("handlers.summarize", new=stalled_summary):
            task = asyncio.create_task(
                handlers._summarize_with_timeout("texto", "id", FakeStatusMessage(), 1)
            )
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(cancelled.is_set())

    async def test_failed_wait_status_update_does_not_abort_summary(self) -> None:
        status = FakeStatusMessage()
        status.edit_text = AsyncMock(side_effect=TelegramError("error temporal"))

        async def successful_summary(text, *, operation_id, on_rate_limit_wait, on_extra_requests):
            await on_rate_limit_wait(2)
            await on_rate_limit_wait(None)
            return "Resumen completo"

        with patch("handlers.summarize", new=successful_summary):
            with self.assertLogs("handlers", level="WARNING") as logs:
                result = await handlers._summarize_with_timeout("texto", "id", status, 1)
        self.assertEqual(result, "Resumen completo")
        self.assertEqual(status.edit_text.await_count, 2)
        self.assertIn("no se pudo actualizar", "\n".join(logs.output))

    async def test_exhausted_summary_rate_limit_is_visible(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        context = make_context()
        context.user_data["output_mode"] = "summary"
        request = httpx.Request("POST", "https://example.invalid")
        error = RateLimitError(
            "saturado", response=httpx.Response(429, request=request), body=None
        )
        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))):
            with patch("handlers.summarize", new=AsyncMock(side_effect=error)):
                with self.assertLogs("handlers", level="ERROR"):
                    await handlers.handle_audio(SimpleNamespace(message=message), context)
        self.assertTrue(any("servicio sigue limitado" in text for text in message.texts))

    def test_forwarded_sender_name_supports_hidden_users_and_chats(self) -> None:
        hidden_origin = SimpleNamespace(sender_user_name="Nombre oculto")
        chat_origin = SimpleNamespace(sender_chat=SimpleNamespace(title="Canal de noticias"))

        self.assertEqual(
            handlers._forwarded_sender_name(SimpleNamespace(forward_origin=hidden_origin)),
            "Nombre oculto",
        )
        self.assertEqual(
            handlers._forwarded_sender_name(SimpleNamespace(forward_origin=chat_origin)),
            "Canal de noticias",
        )

    async def test_accepts_file_at_size_limit(self) -> None:
        message = FakeIncomingMessage(size=MAX_FILE_SIZE_BYTES, duration=10)
        context = make_context()

        with patch("handlers.transcribe", new=AsyncMock(return_value=("texto", "texto"))) as transcribe:
            with patch("handlers.stream_text", new=AsyncMock(return_value=message)):
                await handlers.handle_audio(SimpleNamespace(message=message), context)

        transcribe.assert_awaited_once()

    async def test_processes_long_audio_with_chunking(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=LONG_AUDIO_THRESHOLD_SECONDS)
        context = make_context()

        with patch("handlers._ffmpeg_is_available", return_value=True):
            with patch(
                "handlers.transcribe_long_audio",
                new=AsyncMock(return_value=("texto", "texto")),
            ) as transcribe_long_audio:
                with patch("handlers.stream_text", new=AsyncMock(return_value=message)):
                    await handlers.handle_audio(SimpleNamespace(message=message), context)

        transcribe_long_audio.assert_awaited_once()

    async def test_cancels_transcription_after_timeout(self) -> None:
        message = FakeIncomingMessage(size=1024, duration=10)
        context = make_context()

        async def never_finishes(*args: object, **kwargs: object) -> tuple[str, str]:
            await asyncio.Event().wait()
            return "", ""

        with patch("handlers._estimate_transcription_timeout", return_value=0.01):
            with patch("handlers.transcribe", new=never_finishes):
                await handlers.handle_audio(SimpleNamespace(message=message), context)

        self.assertIn("tardó demasiado y se canceló", message.status.texts[-1])


if __name__ == "__main__":
    unittest.main()