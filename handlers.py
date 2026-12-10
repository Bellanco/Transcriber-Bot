"""Handlers de Telegram para comandos y audios."""

import os
import tempfile
import logging
import asyncio
import math
import time
import uuid
from pathlib import Path
from typing import Optional

from groq import RateLimitError
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.ext import ContextTypes
from telegram.error import TelegramError

from config import (
    MAX_FILE_SIZE_MB,
    MAX_FILE_SIZE_BYTES,
    LONG_AUDIO_THRESHOLD_SECONDS,
    AUDIO_CHUNK_SECONDS,
    AUDIO_CHUNK_OVERLAP_SECONDS,
    PROCESSING_CONCURRENCY,
    PROCESSING_TIMEOUT_SECONDS,
    GROQ_TIMEOUT_SECONDS,
    TRANSCRIBE_MAX_RETRIES,
    RETRY_BASE_SECONDS,
    SUMMARY_TIMEOUT_SECONDS,
    SUMMARY_MAX_RETRIES,
    SUMMARY_MODEL,
)
from retention import (
    mark_user_activity,
    reply_with_retention,
    track_message,
    untrack_message,
)
from utils import (
    safe_edit,
    safe_delete,
    validate_downloaded_file,
    format_seconds,
)
from transcriber import (
    transcribe,
    transcribe_long_audio,
    _ffmpeg_is_available,
)
from summarizer import summarize, _summary_chunks
from formatter import stream_text, split_text

logger = logging.getLogger(__name__)

processing_semaphore = asyncio.Semaphore(PROCESSING_CONCURRENCY)
summary_semaphore = asyncio.Semaphore(1)

OUTPUT_MODE_LABELS = {
    "transcription": "solo transcripción",
    "summary": "solo resumen",
    "both": "transcripción y resumen",
}
OUTPUT_MODE_BUTTON_TEXT = {
    "transcription": "Transcripción",
    "summary": "Resumen",
    "both": "Transcripción + resumen",
}
FORWARD_SELECTOR_KEY = "forward_selector"
FORWARD_SELECTOR_REFRESH_SECONDS = 60


async def _delete_forward_selector(
    context: ContextTypes.DEFAULT_TYPE, selector: dict[str, object]
) -> None:
    chat_id = selector.get("chat_id")
    message_id = selector.get("message_id")
    if chat_id is None or message_id is None:
        return
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramError:
        return
    await untrack_message(context.application, chat_id=chat_id, message_id=message_id)


async def _reply_with_retention(
    message: Message,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    **kwargs: object,
) -> Message:
    return await reply_with_retention(
        message, context.application, context.user_data, text, **kwargs
    )


def _output_mode(context: ContextTypes.DEFAULT_TYPE) -> str:
    """Obtiene el modo de salida, migrando la preferencia anterior si existe."""
    mode = context.user_data.get("output_mode")
    if mode in OUTPUT_MODE_LABELS:
        return mode
    return "both" if context.user_data.get("summary_enabled", True) else "transcription"


def _mode_inline_keyboard(
    current_mode: str, callback_prefix: str = "mode"
) -> InlineKeyboardMarkup:
    """Construye botones en línea marcando el modo activo."""
    buttons = []
    for mode in ("transcription", "summary", "both"):
        text = OUTPUT_MODE_BUTTON_TEXT[mode]
        buttons.append(
            InlineKeyboardButton(text, callback_data=f"{callback_prefix}:{mode}")
        )
    return InlineKeyboardMarkup([buttons[:2], buttons[2:]])


def _mode_selection_text(current_mode: str) -> str:
    """Texto breve que acompaña al selector de modo."""
    return "Resultado para los próximos audios:"


def _retry_backoff_total(retries: int) -> float:
    """Suma del backoff lineal de reintentos (sin contar el último intento)."""
    if retries <= 1:
        return 0.0
    return RETRY_BASE_SECONDS * sum(range(1, retries))


def _estimate_transcription_timeout(duration_seconds: int) -> float:
    """
    Estima timeout de transcripción según duración y estrategia (single/chunks).
    Evita cortar audios grandes válidos y mantiene un guardarraíl mínimo global.
    """
    per_attempt_budget = float(GROQ_TIMEOUT_SECONDS)
    retries_budget = per_attempt_budget * float(TRANSCRIBE_MAX_RETRIES)
    backoff_budget = _retry_backoff_total(TRANSCRIBE_MAX_RETRIES)

    if duration_seconds < LONG_AUDIO_THRESHOLD_SECONDS:
        estimated = retries_budget + backoff_budget + 30.0
        return max(float(PROCESSING_TIMEOUT_SECONDS), estimated)

    chunk_step = max(1, AUDIO_CHUNK_SECONDS - AUDIO_CHUNK_OVERLAP_SECONDS)
    chunk_count = max(1, math.ceil(float(duration_seconds) / float(chunk_step)))
    per_chunk_budget = retries_budget + backoff_budget + 5.0
    estimated = (chunk_count * per_chunk_budget) + 45.0  # margen de preparación ffmpeg
    return max(float(PROCESSING_TIMEOUT_SECONDS), estimated)


def _estimate_summary_timeout(text: str = "") -> float:
    """Estima el resumen y una llamada de fusión por cada par de bloques."""
    retries_budget = float(SUMMARY_TIMEOUT_SECONDS) * float(SUMMARY_MAX_RETRIES)
    backoff_budget = _retry_backoff_total(SUMMARY_MAX_RETRIES)
    chunk_count = max(1, len(_summary_chunks(text)))
    request_count = chunk_count + max(0, chunk_count - 1)
    return request_count * (retries_budget + backoff_budget + 10.0)


async def _summarize_with_timeout(
    text: str, operation_id: str, status: Message, timeout: float
) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    async def report_wait(delay: float | None) -> None:
        nonlocal deadline
        if delay is None:
            message = "Continuando con el resumen..."
        else:
            deadline += delay + SUMMARY_TIMEOUT_SECONDS
            message = (
                "El servicio de resumen ha alcanzado su límite temporal.\n"
                f"Esperando aproximadamente {math.ceil(delay)} segundos para continuar..."
            )
        try:
            await status.edit_text(message)
        except TelegramError:
            logger.warning(
                "Resumen %s: no se pudo actualizar el estado de espera en Telegram",
                operation_id, exc_info=True,
            )

    def add_request_budget(count: int) -> None:
        nonlocal deadline
        deadline += count * (
            SUMMARY_TIMEOUT_SECONDS * SUMMARY_MAX_RETRIES
            + _retry_backoff_total(SUMMARY_MAX_RETRIES) + 10.0
        )

    task = asyncio.create_task(
        summarize(
            text, operation_id=operation_id, on_rate_limit_wait=report_wait,
            on_extra_requests=add_request_budget,
        )
    )
    try:
        while True:
            done, _ = await asyncio.wait(
                {task}, timeout=max(0.0, deadline - loop.time())
            )
            if done:
                return await task
            if loop.time() >= deadline:
                raise asyncio.TimeoutError
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


# ── Comandos ──────────────────────────────────────────────────────────────────


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler del comando /start."""
    context.user_data.setdefault("output_mode", "both")
    current_mode = _output_mode(context)
    await _reply_with_retention(
        update.message,
        context,
        "**Bot de Transcripción de Audios**\n\n"
        "Envía una nota de voz o archivo de audio y recibirás la transcripción.\n\n"
        f"{_mode_selection_text(current_mode)}\n\n"
        "Comandos:\n"
        "  /modo — Cambiar el resultado que quieres recibir\n"
        "  /ayuda — Ver ayuda",
        parse_mode="Markdown",
        reply_markup=_mode_inline_keyboard(current_mode),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler del comando /ayuda o /help."""
    msg = (
        "**Comandos Disponibles**\n\n"
        "  **/modo** — Elegir transcripción, resumen o ambos\n"
        "  **/ayuda** — Esta ayuda\n\n"
        "**Formatos aceptados:**\n"
        "  • Notas de voz\n"
        "  • MP3, M4A, WAV, OGG, FLAC\n"
        "  • MP4 con audio\n\n"
        f"**Límite de tamaño:** {MAX_FILE_SIZE_MB} MB\n\n"
        "**Procesamiento:**\n"
        "  • Audios cortos: transcripción instantánea\n"
        "  • Audios largos (> 6 min): procesamiento automático en trozos\n"
        "  • Resúmenes: según el modo seleccionado"
    )
    await _reply_with_retention(
        update.message, context, msg, parse_mode="Markdown"
    )


async def cmd_modo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Muestra el selector de resultado del audio con el modo activo marcado."""
    current_mode = _output_mode(context)
    await _reply_with_retention(
        update.message,
        context,
        _mode_selection_text(current_mode),
        parse_mode="Markdown",
        reply_markup=_mode_inline_keyboard(current_mode),
    )


async def handle_mode_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Aplica el modo elegido desde los botones en línea y refresca el mensaje."""
    query = update.callback_query
    if not query or not query.data:
        return

    mark_user_activity(context.user_data)
    callback_prefix, _, mode = query.data.partition(":")
    if mode not in OUTPUT_MODE_LABELS:
        await query.answer()
        return

    context.user_data["output_mode"] = mode

    if callback_prefix == "batch_mode":
        pending_audios = context.user_data.pop("pending_forwarded_audios", [])
        context.user_data.pop(FORWARD_SELECTOR_KEY, None)
        await context.application.update_persistence()
        await query.answer(f"Modo: {OUTPUT_MODE_LABELS[mode]}")
        if not pending_audios:
            await query.edit_message_text("No hay audios reenviados pendientes.")
            return

        audio_count = len(pending_audios)
        audio_label = "audio" if audio_count == 1 else "audios"
        await query.edit_message_text(
            f"Procesando {audio_count} {audio_label} con: {OUTPUT_MODE_LABELS[mode]}."
        )
        if not query.message:
            return

        try:
            for audio_data in pending_audios:
                await _process_audio(audio_data, query.message, context)
        finally:
            if await safe_delete(query.message):
                await untrack_message(context.application, query.message)
        return

    await context.application.update_persistence()
    await query.answer(f"Modo: {OUTPUT_MODE_LABELS[mode]}")

    try:
        await query.edit_message_text(
            _mode_selection_text(mode),
            parse_mode="Markdown",
            reply_markup=_mode_inline_keyboard(mode),
        )
    except TelegramError:
        pass


# ── Handler de Audio ──────────────────────────────────────────────────────────


def _audio_data(message: Message) -> Optional[dict[str, object]]:
    """Extrae datos persistibles de un mensaje de audio."""
    if message.voice:
        return {
            "file_id": message.voice.file_id,
            "ext": "ogg",
            "duration": message.voice.duration or 0,
            "size": message.voice.file_size or 0,
            "audio_type": "Nota de voz",
        }
    elif message.audio:
        filename = message.audio.file_name or ""
        return {
            "file_id": message.audio.file_id,
            "ext": Path(filename).suffix.lstrip(".").lower() or "mp3",
            "duration": message.audio.duration or 0,
            "size": message.audio.file_size or 0,
            "audio_type": "Audio",
        }
    elif message.video_note:
        return {
            "file_id": message.video_note.file_id,
            "ext": "mp4",
            "duration": message.video_note.duration or 0,
            "size": message.video_note.file_size or 0,
            "audio_type": "Video Nota",
        }
    return None


def _forwarded_sender_name(message: Message) -> Optional[str]:
    """Obtiene el nombre disponible en el origen de un mensaje reenviado."""
    origin = message.forward_origin
    if not origin:
        return None

    sender_user = getattr(origin, "sender_user", None)
    if sender_user:
        name = " ".join(
            part
            for part in (
                getattr(sender_user, "first_name", None),
                getattr(sender_user, "last_name", None),
            )
            if part
        )
        return name or getattr(sender_user, "username", None)

    hidden_name = getattr(origin, "sender_user_name", None)
    if hidden_name:
        return hidden_name

    author_signature = getattr(origin, "author_signature", None)
    if author_signature:
        return author_signature

    origin_chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
    return getattr(origin_chat, "title", None)


async def handle_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Procesa audios normales y pide modo antes de procesar reenvíos."""
    message = update.message
    if not message:
        return

    mark_user_activity(context.user_data)
    audio_data = _audio_data(message)
    if not audio_data:
        return

    await track_message(context.application, message)

    if getattr(message, "forward_origin", None):
        audio_data["message_id"] = message.message_id
        audio_data["chat_id"] = message.chat_id
        audio_data["queued_at"] = time.time()
        sender_name = _forwarded_sender_name(message)
        if sender_name:
            audio_data["summary_author"] = sender_name
        pending_audios = context.user_data.setdefault("pending_forwarded_audios", [])
        pending_audios.append(audio_data)
        # Reenvíos en lote llegan casi a la vez y comparten selector; si el selector
        # es antiguo (ignorado o borrado), se sustituye para no encolar en silencio.
        selector = context.user_data.get(FORWARD_SELECTOR_KEY)
        if selector and time.time() - selector.get("sent_at", 0) < FORWARD_SELECTOR_REFRESH_SECONDS:
            await context.application.update_persistence()
            return

        if selector:
            await _delete_forward_selector(context, selector)
        current_mode = _output_mode(context)
        selector_message = await _reply_with_retention(
            message,
            context,
            "Elige el resultado para los audios reenviados:",
            reply_markup=_mode_inline_keyboard(current_mode, "batch_mode"),
        )
        context.user_data[FORWARD_SELECTOR_KEY] = {
            "chat_id": getattr(selector_message, "chat_id", None),
            "message_id": getattr(selector_message, "message_id", None),
            "sent_at": time.time(),
        }
        await context.application.update_persistence()
        return

    await _process_audio(audio_data, message, context)


async def _process_audio(
    audio_data: dict[str, object], message: Message, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Procesa un audio cuyos datos ya han sido extraídos del mensaje."""
    file_id = str(audio_data["file_id"])
    ext = str(audio_data["ext"])
    duration = int(audio_data["duration"])
    size = int(audio_data["size"])
    audio_type = str(audio_data["audio_type"])

    # Validar tamaño
    if size <= 0:
        await _reply_with_retention(
            message,
            context,
            "No se pudo validar el tamaño del archivo.\n"
            "Inténtalo de nuevo con un audio válido."
        )
        return

    if size > MAX_FILE_SIZE_BYTES:
        await _reply_with_retention(
            message,
            context,
            f"El archivo supera el límite de {MAX_FILE_SIZE_MB} MB.\n\n"
            f"Tamaño actual: {size / (1024 * 1024):.1f} MB"
        )
        return

    tg_file = await context.bot.get_file(file_id)

    # Crear mensaje de estado
    duration_str = format_seconds(duration)
    status_msg = await _reply_with_retention(
        message,
        context,
        f"Procesando tu {audio_type.lower()}...\n"
        f"Duración: {duration_str}"
    )
    tmp_path: Optional[str] = None

    try:
        async with processing_semaphore:
            # Descargar archivo
            await safe_edit(status_msg, f"Descargando archivo ({size / (1024 * 1024):.1f} MB)...")

            with tempfile.NamedTemporaryFile(
                suffix=f".{ext}", delete=False
            ) as tmp:
                tmp_path = tmp.name

            await tg_file.download_to_drive(tmp_path)

            # Validar que se descargó correctamente
            is_valid, error_msg = validate_downloaded_file(tmp_path)
            if not is_valid:
                await safe_edit(
                    status_msg,
                    f"Error al descargar: {error_msg}",
                )
                return

            # Transcribir (con timeout dinámico por duración/chunks para no
            # cortar audios grandes válidos ni dejar esperas indefinidas).
            async def _do_transcribe():
                if duration >= LONG_AUDIO_THRESHOLD_SECONDS:
                    if not _ffmpeg_is_available():
                        return None, None, "no_ffmpeg"

                    await safe_edit(
                        status_msg,
                        f"Preparando audio largo ({duration_str})...\n"
                        "Dividiendo en trozos...",
                    )
                    plain, formatted = await transcribe_long_audio(
                        tmp_path, duration, status_msg=status_msg
                    )
                else:
                    await safe_edit(status_msg, "Transcribiendo...")
                    plain, formatted = await transcribe(tmp_path, status_msg=status_msg)
                return plain, formatted, None

            try:
                transcription_timeout = _estimate_transcription_timeout(duration)
                plain, formatted, special = await asyncio.wait_for(
                    _do_transcribe(), timeout=transcription_timeout
                )
            except asyncio.TimeoutError:
                await safe_edit(
                    status_msg,
                    "La transcripción tardó demasiado y se canceló.\n"
                    "Prueba con un audio más corto o inténtalo de nuevo.",
                )
                return

            if special == "no_ffmpeg":
                await safe_edit(
                    status_msg,
                    f"No se puede procesar audios largos (> {LONG_AUDIO_THRESHOLD_SECONDS // 60} min) ahora.\n"
                    "ffmpeg no está disponible en el servidor.",
                )
                return

            # Validar que se obtuvo transcripción
            if not plain:
                await safe_edit(status_msg, "No se detectó voz en el audio.")
                return

            output_mode = _output_mode(context)

            # Eliminar mensaje de estado y mostrar transcripción si corresponde.
            if await safe_delete(status_msg):
                await untrack_message(context.application, status_msg)
            status_msg = None

            last_msg: Message = message
            if output_mode in ("transcription", "both"):
                streamed_message = await stream_text(
                    message, formatted, application=context.application
                )
                if streamed_message:
                    last_msg = streamed_message

            # Generar resumen cuando el modo seleccionado lo requiere.
            if output_mode in ("summary", "both"):
                summary_status = await _reply_with_retention(
                    last_msg, context, "Preparando resumen..."
                )
                summary_operation_id = uuid.uuid4().hex[:10]

                try:
                    summary_timeout = _estimate_summary_timeout(formatted)
                    summary_chunk_count = len(_summary_chunks(formatted))
                    logger.info(
                        "Resumen %s solicitado: modelo=%s, duración_audio=%ss, "
                        "transcripción=%s caracteres, bloques=%s, timeout=%.1fs",
                        summary_operation_id,
                        SUMMARY_MODEL,
                        duration,
                        len(formatted),
                        summary_chunk_count,
                        summary_timeout,
                    )
                    async with summary_semaphore:
                        summary = await _summarize_with_timeout(
                            formatted, summary_operation_id, summary_status, summary_timeout
                        )
                    summary_author = str(audio_data.get("summary_author") or "").strip()
                    summary_title = (
                        f"Resumen de {summary_author}" if summary_author else "Resumen"
                    )
                    summary_parts = split_text(f"{summary_title}:\n\n{summary}")
                    await summary_status.edit_text(summary_parts[0])
                    for part in summary_parts[1:]:
                        await _reply_with_retention(last_msg, context, part)
                except asyncio.TimeoutError:
                    logger.exception(
                        "Resumen %s agotó timeout: modelo=%s, duración_audio=%ss, "
                        "transcripción=%s caracteres, bloques=%s, timeout=%.1fs",
                        summary_operation_id,
                        SUMMARY_MODEL,
                        duration,
                        len(formatted),
                        len(_summary_chunks(formatted)),
                        summary_timeout,
                    )
                    if await safe_delete(summary_status):
                        await untrack_message(context.application, summary_status)
                    await _reply_with_retention(
                        last_msg,
                        context,
                        "No se pudo generar el resumen porque la solicitud tardó demasiado."
                        + ("\nLa transcripción está arriba." if output_mode == "both" else "")
                    )
                except Exception as e:
                    logger.exception(
                        "Resumen %s falló (%s): modelo=%s, duración_audio=%ss, "
                        "transcripción=%s caracteres, bloques=%s: %s",
                        summary_operation_id,
                        type(e).__name__,
                        SUMMARY_MODEL,
                        duration,
                        len(formatted),
                        len(_summary_chunks(formatted)),
                        e,
                    )
                    if await safe_delete(summary_status):
                        await untrack_message(context.application, summary_status)
                    await _reply_with_retention(
                        last_msg,
                        context,
                        (
                            "No se pudo generar el resumen: el servicio sigue limitado. "
                            "Inténtalo de nuevo más tarde."
                            if isinstance(e, RateLimitError)
                            else "No se pudo generar el resumen por un error del servicio."
                        )
                        + ("\nLa transcripción está arriba." if output_mode == "both" else "")
                    )

    except Exception as e:
        logger.exception("Error procesando audio: %s", e)
        error_msg = str(e)

        if "rate_limit" in error_msg.lower():
            await safe_edit(
                status_msg,
                "El servicio está saturado.\n"
                "Espera unos segundos e inténtalo de nuevo.",
            )
        elif "timeout" in error_msg.lower():
            await safe_edit(
                status_msg,
                "La transcripción tardó demasiado.\n"
                "Prueba con un audio más corto.",
            )
        elif "unauthorized" in error_msg.lower() or "401" in error_msg.lower():
            await safe_edit(
                status_msg,
                "Error de configuración: GROQ_API_KEY inválida.\n"
                "Contacta al administrador.",
            )
        elif "ffmpeg" in error_msg.lower():
            await safe_edit(
                status_msg,
                "Error procesando audio.\n"
                "Intenta con un audio más corto.",
            )
        else:
            await safe_edit(
                status_msg,
                "Ocurrió un error al procesar el audio.\n"
                "Inténtalo de nuevo más tarde.",
            )

    finally:
        source_message_id = audio_data.get("message_id")
        source_chat_id = audio_data.get("chat_id")
        source_deleted = False
        if source_message_id is not None and source_chat_id is not None:
            try:
                await context.bot.delete_message(
                    chat_id=source_chat_id,
                    message_id=source_message_id,
                )
                source_deleted = True
            except TelegramError:
                pass
        else:
            source_deleted = await safe_delete(message)

        if source_deleted:
            await untrack_message(
                context.application,
                chat_id=source_chat_id,
                message_id=source_message_id,
            )

        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler para mensajes de texto que no son comandos."""
    mark_user_activity(context.user_data)
    await _reply_with_retention(
        update.message,
        context,
        "Envía una nota de voz o archivo de audio para transcribirlo.\n\n"
        "Usa /ayuda para ver más información.",
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler global de errores no capturados."""
    logger.exception("Error no controlado", exc_info=context.error)
