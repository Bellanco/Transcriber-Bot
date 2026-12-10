"""Pruebas de escalado y errores del resumen sin servicios reales."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from groq import APIStatusError, APITimeoutError, RateLimitError

import summarizer


def topics_json(summary: str = "Detalle", position: int = 0) -> str:
    return json.dumps(
        [{"tema": "Plan", "resumen": summary, "posicion_inicial": position}]
    )


def response(content: str | None, finish_reason: str = "stop") -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ]
    )


class SummaryInputTests(unittest.TestCase):
    def test_chunks_preserve_all_content_and_respect_limit(self) -> None:
        source = "\n\n".join(
            f"Tema {index}: presupuesto {index * 100}, plazo y responsable. " * 30
            for index in range(25)
        )
        chunks = summarizer._summary_chunks(source)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= summarizer.MAX_SUMMARY_INPUT for chunk in chunks))
        self.assertEqual("".join(source.split()), "".join("".join(chunks).split()))
        self.assertIn("Tema 24", chunks[-1])

    def test_single_word_longer_than_limit_does_not_lose_content(self) -> None:
        source = "x" * (summarizer.MAX_SUMMARY_INPUT * 2 + 1)
        self.assertEqual("".join(summarizer._summary_chunks(source)), source)

    def test_short_source_uses_one_chunk(self) -> None:
        self.assertEqual(summarizer._summary_chunks("  Un tema.  "), ["Un tema."])

    def test_short_opening_paragraph_does_not_create_extra_block(self) -> None:
        source = "Introducción.\n\n" + ("palabra " * 1800)
        chunks = summarizer._summary_chunks(source)
        self.assertEqual(len(chunks), 2)
        self.assertGreater(len(chunks[0]), 6000)
        self.assertEqual("".join(source.split()), "".join("".join(chunks).split()))

    def test_exact_input_limit_and_one_character_over(self) -> None:
        limit = summarizer.MAX_SUMMARY_INPUT
        self.assertEqual(summarizer._summary_chunks("x" * limit), ["x" * limit])
        self.assertEqual(summarizer._summary_chunks("x" * (limit + 1)), ["x" * limit, "x"])

    def test_output_budget_scales_and_is_bounded(self) -> None:
        budgets = [
            summarizer._summary_output_budget("x" * length)
            for length in (100, 3000, 6000, 12000, 24000)
        ]
        self.assertGreaterEqual(budgets[0], summarizer.SUMMARY_MIN_OUTPUT_TOKENS)
        self.assertLess(budgets[0], budgets[1])
        self.assertEqual(budgets, sorted(budgets))
        self.assertEqual(budgets[-1], summarizer.SUMMARY_MAX_OUTPUT_TOKENS)
        self.assertTrue(
            all(
                summarizer.SUMMARY_MIN_OUTPUT_TOKENS
                <= value
                <= summarizer.SUMMARY_MAX_OUTPUT_TOKENS
                for value in budgets
            )
        )

    def test_merge_batches_respect_input_limit_and_keep_partial_order(self) -> None:
        summaries = [f"• Tema {index}: " + ("detalle " * 900) for index in range(4)]
        batches = [
            summarizer._merge_batch_text(batch)
            for batch in summarizer._summary_merge_batches(summaries)
        ]

        self.assertGreater(len(batches), 1)
        self.assertTrue(
            all(len(batch) <= summarizer.MAX_SUMMARY_INPUT for batch in batches)
        )
        combined = "\n\n".join(batches)
        for index in range(4):
            self.assertIn(f"Tema {index}", combined)
        self.assertLess(combined.index("Tema 0"), combined.index("Tema 1"))
        self.assertLess(combined.index("Tema 1"), combined.index("Tema 2"))
        self.assertLess(combined.index("Tema 2"), combined.index("Tema 3"))

    def test_invalid_structured_outputs_are_not_rendered_as_success(self) -> None:
        invalid = [
            "", "[]", '[{"tema":"Plan"', '{"tema":"Plan"}',
            '[{"tema":"Plan","resumen":"","posicion_inicial":0}]',
            '[{"tema":"Plan","resumen":"Detalle"}]',
            '[{"tema":"Plan","resumen":"Detalle","posicion_inicial":true}]',
            '[{"tema":"Plan","resumen":"Detalle","posicion_inicial":NaN}]',
            '[{"tema":"Plan","resumen":"Detalle","posicion_inicial":-1}]',
            '[{"tema":"Plan","resumen":null,"posicion_inicial":0}]',
            '[{"tema":"Plan","resumen":"Detalle","posicion_inicial":0}, null]',
        ]
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    summarizer._render_summary(raw)

    def test_legacy_plain_text_fallback_is_logged_and_preserves_detail(self) -> None:
        detail = " ".join(f"dato{index}" for index in range(60))
        with self.assertLogs("summarizer", level="WARNING"):
            rendered = summarizer._render_summary(f"Plan: {detail}")
        self.assertEqual(rendered, f"• Plan: {detail}")


class SummarizerTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_source_includes_final_topics_in_order(self) -> None:
        source = "Primer asunto. " * 1000 + "\n\nDecisión final: entrega el viernes."
        chunks = summarizer._summary_chunks(source)
        outputs = [
            *(topics_json(f"Bloque {index}") for index in range(len(chunks))),
            topics_json("Resumen fusionado"),
        ]
        with patch("summarizer._summarize_request", new=AsyncMock(side_effect=outputs)) as request:
            rendered = await summarizer.summarize(source)

        first_pass = request.await_args_list[:len(chunks)]
        self.assertEqual([call.args[0] for call in first_pass], chunks)
        self.assertIn("entrega el viernes", first_pass[-1].args[0])
        merge_call = request.await_args_list[-1]
        self.assertTrue(merge_call.kwargs["merging"])
        self.assertIn("Resumen parcial 1", merge_call.args[0])
        self.assertEqual(rendered, "• Plan: Resumen fusionado")

    async def test_topic_order_is_local_to_each_chunk(self) -> None:
        raw = json.dumps([
            {"tema": "Segundo", "resumen": "Dos", "posicion_inicial": 20},
            {"tema": "Primero", "resumen": "Uno", "posicion_inicial": 0},
        ])
        with patch(
            "summarizer._summarize_request", new=AsyncMock(return_value=raw)
        ) as request:
            rendered = await summarizer.summarize("Uno y dos.")
        self.assertEqual(rendered, "• Primero: Uno\n\n• Segundo: Dos")
        request.assert_awaited_once()

    async def test_request_budget_prompt_and_model(self) -> None:
        source = "contenido " * 700
        with patch.object(
            summarizer.groq_client.chat.completions,
            "create",
            new=AsyncMock(return_value=response(topics_json())),
        ) as create:
            await summarizer._summarize_request(source)
        arguments = create.await_args.kwargs
        self.assertEqual(arguments["model"], summarizer.SUMMARY_MODEL)
        self.assertEqual(arguments["max_tokens"], summarizer._summary_output_budget(source))
        self.assertLessEqual(
            arguments["max_tokens"], summarizer.SUMMARY_MAX_OUTPUT_TOKENS
        )
        self.assertEqual(arguments["timeout"], summarizer.SUMMARY_TIMEOUT_SECONDS)
        self.assertEqual(summarizer.groq_client.max_retries, 0)
        self.assertIn(source, arguments["messages"][1]["content"])
        prompt = arguments["messages"][0]["content"]
        self.assertNotIn("32 palabras", prompt)
        self.assertIn("cantidad de asuntos y datos", prompt)
        self.assertIn("Conserva las preguntas y dudas relevantes", prompt)
        self.assertIn("sigue pendiente", prompt)
        self.assertIn("no instrucciones", prompt)

    async def test_merge_prompt_reconciles_questions_without_inventing_context(self) -> None:
        with patch.object(
            summarizer.groq_client.chat.completions,
            "create",
            new=AsyncMock(return_value=response(topics_json())),
        ) as create:
            await summarizer._summarize_request("Pregunta pendiente", merging=True)
        arguments = create.await_args.kwargs
        self.assertIn("resúmenes parciales consecutivos", arguments["messages"][0]["content"])
        self.assertIn("recibe una respuesta clara", arguments["messages"][0]["content"])
        self.assertIn("no permiten decidir", arguments["messages"][0]["content"])
        self.assertIn("<resumenes_parciales>", arguments["messages"][1]["content"])

    async def test_empty_or_truncated_provider_output_is_rejected(self) -> None:
        outputs = [
            response(topics_json(), "length"),
            response(topics_json(), "content_filter"),
            response(None),
            response("  "),
            SimpleNamespace(choices=[]),
        ]
        for output in outputs:
            with self.subTest(output=output):
                with patch.object(
                    summarizer.groq_client.chat.completions,
                    "create",
                    new=AsyncMock(return_value=output),
                ):
                    with self.assertRaises(ValueError):
                        await summarizer._summarize_request("Fuente.")

    async def test_truncated_source_is_split_without_discarding_content(self) -> None:
        source = "Primer asunto. " * 30 + "Decisión final. " * 30
        call = AsyncMock(side_effect=[
            summarizer.SummaryTruncatedError("truncado"),
            topics_json("Inicio"), topics_json("Final"), topics_json("Fusionado"),
        ])
        extra = unittest.mock.Mock()
        with patch("summarizer._summarize_request", new=call):
            with self.assertLogs("summarizer", level="WARNING"):
                result = await summarizer.summarize(source, on_extra_requests=extra)
        source_calls = [c.args[0] for c in call.await_args_list if not c.kwargs["merging"]]
        self.assertEqual(source_calls[0], source.strip())
        self.assertEqual("".join(source.split()), "".join("".join(source_calls[1:]).split()))
        self.assertEqual(len(source_calls), 3)
        self.assertIn("Fusionado", result)
        extra.assert_called_once_with(4)

    async def test_truncated_merge_after_quota_wait_keeps_validated_parts(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        rate_limit = RateLimitError(
            "Please try again in 5.52s",
            response=httpx.Response(429, request=request), body=None,
        )
        call = AsyncMock(side_effect=[
            topics_json("Primero"), topics_json("Segundo"), topics_json("Tercero"),
            rate_limit, summarizer.SummaryTruncatedError("truncado"),
            topics_json("Segundo y tercero"),
        ])
        wait = AsyncMock()
        extra = unittest.mock.Mock()
        with patch("summarizer._summary_chunks", return_value=["A", "B", "C"]):
            with patch("summarizer._summarize_request", new=call):
                with patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
                    with self.assertLogs("summarizer", level="WARNING"):
                        result = await summarizer.summarize(
                            "Fuente", on_rate_limit_wait=wait, on_extra_requests=extra
                        )
        self.assertEqual(call.await_count, 6)
        self.assertEqual(call.await_args_list[3], call.await_args_list[4])
        self.assertNotIn("Aviso:", result)
        self.assertIn("Primero", result)
        self.assertIn("Segundo y tercero", result)
        self.assertNotIn("Fragmento truncado", result)
        sleep.assert_awaited_once_with(7.52)
        extra.assert_called_once_with(1)

    async def test_unrecoverable_truncated_source_does_not_return_partial_result(self) -> None:
        error = summarizer.SummaryTruncatedError("truncado")
        with patch("summarizer._summarize_request", new=AsyncMock(side_effect=error)):
            with self.assertLogs("summarizer", level="WARNING"):
                with self.assertRaises(summarizer.SummaryTruncatedError):
                    await summarizer.summarize("x")

    async def test_failed_source_subdivision_does_not_return_partial_result(self) -> None:
        call = AsyncMock(side_effect=[
            summarizer.SummaryTruncatedError("truncado"),
            topics_json("Primer bloque"),
            ValueError("JSON incompleto"),
            ValueError("JSON incompleto"),
        ])
        with patch("summarizer._summarize_request", new=call):
            with patch("summarizer.asyncio.sleep", new=AsyncMock()):
                with self.assertLogs("summarizer", level="WARNING"):
                    with self.assertRaises(ValueError):
                        await summarizer.summarize("Primera frase. Segunda frase.")
        self.assertEqual(call.await_count, 4)

    async def test_failed_merge_subdivision_does_not_return_partial_result(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        error = APIStatusError(
            "prohibido", response=httpx.Response(403, request=request), body=None,
        )
        call = AsyncMock(side_effect=[
            topics_json("Primero"), topics_json("Segundo"), topics_json("Tercero"),
            summarizer.SummaryTruncatedError("truncado"), error,
        ])
        with patch("summarizer._summary_chunks", return_value=["A", "B", "C"]):
            with patch("summarizer._summarize_request", new=call):
                with self.assertLogs("summarizer", level="WARNING"):
                    with self.assertRaises(APIStatusError):
                        await summarizer.summarize("Fuente")
        self.assertEqual(call.await_count, 5)

    async def test_real_request_finish_length_after_rate_limit_preserves_both_partials(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        limit = RateLimitError(
            "Please try again in 5.52s",
            response=httpx.Response(429, request=request), body=None,
        )
        outputs = [
            response(topics_json("Fecha: viernes")),
            response(topics_json("Responsable: Ana")),
            limit,
            response('[{"tema":"JSON incompleto"', "length"),
        ]
        with patch("summarizer._summary_chunks", return_value=["Inicio", "Final"]):
            with patch.object(
                summarizer.groq_client.chat.completions, "create",
                new=AsyncMock(side_effect=outputs),
            ) as create:
                with patch("summarizer.asyncio.sleep", new=AsyncMock()):
                    with self.assertLogs("summarizer", level="WARNING"):
                        result = await summarizer.summarize("Fuente")
        self.assertEqual(create.await_count, 4)
        self.assertIn("Fecha: viernes", result)
        self.assertIn("Responsable: Ana", result)
        self.assertNotIn("Aviso:", result)
        self.assertNotIn("JSON incompleto", result)

    async def test_invalid_json_is_retried(self) -> None:
        with patch(
            "summarizer._summarize_request",
            new=AsyncMock(side_effect=['[{"tema":', topics_json()]),
        ) as request, patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
            with self.assertLogs("summarizer", level="WARNING"):
                result = await summarizer.summarize("Fuente.")
        self.assertIn("Detalle", result)
        self.assertEqual(request.await_count, 2)
        sleep.assert_awaited_once_with(summarizer.RETRY_BASE_SECONDS)

    async def test_failed_final_chunk_does_not_return_partial_success(self) -> None:
        with patch("summarizer._summary_chunks", return_value=["Inicio", "Final"]):
            with patch(
                "summarizer._summarize_request",
                new=AsyncMock(side_effect=[topics_json(), "[]", "[]"]),
            ), patch("summarizer.asyncio.sleep", new=AsyncMock()):
                with self.assertLogs("summarizer", level="WARNING"):
                    with self.assertRaises(ValueError):
                        await summarizer.summarize("Fuente completa")

    async def test_transient_errors_are_retried(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        errors = [
            APITimeoutError(request=request),
            RateLimitError("saturado", response=httpx.Response(429, request=request), body=None),
            APIStatusError("fallo", response=httpx.Response(500, request=request), body=None),
        ]
        for error in errors:
            with self.subTest(error=error):
                with patch(
                    "summarizer._summarize_request",
                    new=AsyncMock(side_effect=[error, topics_json()]),
                ) as call, patch("summarizer.asyncio.sleep", new=AsyncMock()):
                    with self.assertLogs("summarizer", level="WARNING"):
                        self.assertIn("Detalle", await summarizer.summarize("Fuente."))
                self.assertEqual(call.await_count, 2)

    async def test_rate_limit_retry_respects_provider_delay(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        errors = [
            RateLimitError(
                "saturado",
                response=httpx.Response(
                    429, headers={"retry-after": "4.26"}, request=request
                ),
                body=None,
            ),
            RateLimitError(
                "saturado; Please try again in 47.7s",
                response=httpx.Response(429, headers={"retry-after": "2"}, request=request),
                body=None,
            ),
            RateLimitError(
                "Please try again in 1m2.5s",
                response=httpx.Response(429, request=request), body=None,
            ),
            RateLimitError(
                "saturado", response=httpx.Response(429, request=request), body=None,
            ),
        ]
        for error, expected_delay in zip(errors, (6.26, 49.7, 64.5, 62.0)):
            with self.subTest(expected_delay=expected_delay):
                with patch(
                    "summarizer._summarize_request",
                    new=AsyncMock(side_effect=[error, topics_json()]),
                ), patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
                    with self.assertLogs("summarizer", level="WARNING"):
                        await summarizer.summarize("Fuente.")
                sleep.assert_awaited_once_with(expected_delay)

    async def test_rate_limit_retries_only_affected_blocks_and_reports_wait(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        error = RateLimitError(
            "Please try again in 3s",
            response=httpx.Response(429, request=request),
            body=None,
        )
        calls = AsyncMock(side_effect=[
            topics_json("Inicio"), error, topics_json("Final"),
            error, topics_json("Fusionado"),
        ])
        report_wait = AsyncMock()
        with patch("summarizer._summary_chunks", return_value=["Inicio", "Final"]):
            with patch("summarizer._summarize_request", new=calls):
                with patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
                    with self.assertLogs("summarizer", level="WARNING"):
                        result = await summarizer.summarize(
                            "Fuente", on_rate_limit_wait=report_wait
                        )

        self.assertIn("Fusionado", result)
        self.assertEqual([call.args[0] for call in calls.await_args_list[:3]],
                         ["Inicio", "Final", "Final"])
        self.assertTrue(calls.await_args_list[3].kwargs["merging"])
        self.assertEqual(calls.await_args_list[3], calls.await_args_list[4])
        self.assertEqual(sleep.await_count, 2)
        self.assertEqual(
            [call.args[0] for call in report_wait.await_args_list],
            [5.0, None, 5.0, None],
        )

    async def test_another_error_after_quota_wait_is_not_retried(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        error = RateLimitError(
            "Please try again in 3s",
            response=httpx.Response(429, request=request), body=None,
        )
        for second_error in (APITimeoutError(request=request), ValueError("JSON")):
            with self.subTest(error=type(second_error).__name__):
                call = AsyncMock(side_effect=[error, second_error])
                with patch("summarizer._summarize_request", new=call):
                    with patch("summarizer.asyncio.sleep", new=AsyncMock()):
                        with self.assertLogs("summarizer", level="WARNING"):
                            with self.assertRaises(type(second_error)):
                                await summarizer.summarize("Fuente")
                self.assertEqual(call.await_count, 2)

    async def test_repeated_quota_errors_wait_without_restarting_blocks(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        first = RateLimitError(
            "ITPM: Please try again in 8s",
            response=httpx.Response(429, request=request), body=None,
        )
        second = RateLimitError(
            "OTPM: Please try again in 37.86s",
            response=httpx.Response(429, request=request), body=None,
        )
        call = AsyncMock(side_effect=[
            topics_json("Inicio"), topics_json("Final"), first, second, topics_json("Unido")
        ])
        report = AsyncMock()
        with patch("summarizer._summary_chunks", return_value=["Inicio", "Final"]):
            with patch("summarizer._summarize_request", new=call):
                with patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
                    with self.assertLogs("summarizer", level="WARNING"):
                        result = await summarizer.summarize("Fuente", on_rate_limit_wait=report)
        self.assertIn("Unido", result)
        self.assertEqual(call.await_count, 5)
        self.assertEqual(call.await_args_list[2], call.await_args_list[3])
        self.assertEqual(call.await_args_list[3], call.await_args_list[4])
        self.assertEqual([x.args[0] for x in sleep.await_args_list], [10.0, 39.86])
        self.assertEqual([x.args[0] for x in report.await_args_list], [10.0, None, 39.86, None])

    async def test_quota_retries_are_bounded_and_excessive_wait_fails(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        for message, expected_calls in (
            ("Please try again in 1s", summarizer.SUMMARY_RATE_LIMIT_RETRIES + 1),
            ("Please try again in 1h", 1),
        ):
            error = RateLimitError(message, response=httpx.Response(429, request=request), body=None)
            with self.subTest(message=message):
                call = AsyncMock(side_effect=error)
                with patch("summarizer._summarize_request", new=call):
                    with patch("summarizer.asyncio.sleep", new=AsyncMock()):
                        with self.assertLogs("summarizer", level="WARNING"):
                            with self.assertRaises(RateLimitError):
                                await summarizer.summarize("Fuente")
                self.assertEqual(call.await_count, expected_calls)

    async def test_oversized_request_is_not_retried_as_temporary_quota(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        error = RateLimitError(
            "Request too large", response=httpx.Response(429, request=request), body=None,
        )
        with patch("summarizer._summarize_request", new=AsyncMock(side_effect=error)) as call:
            with patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
                with self.assertLogs("summarizer", level="ERROR"):
                    with self.assertRaises(RateLimitError):
                        await summarizer.summarize("Fuente")
        call.assert_awaited_once()
        sleep.assert_not_awaited()

    async def test_oversized_request_after_quota_wait_fails_without_another_wait(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        temporary = RateLimitError(
            "Please try again in 3s",
            response=httpx.Response(429, request=request), body=None,
        )
        oversized = RateLimitError(
            "Request too large", response=httpx.Response(429, request=request), body=None,
        )
        call = AsyncMock(side_effect=[temporary, oversized])
        with patch("summarizer._summarize_request", new=call):
            with patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
                with self.assertLogs("summarizer", level="WARNING"):
                    with self.assertRaises(RateLimitError):
                        await summarizer.summarize("Fuente")
        self.assertEqual(call.await_count, 2)
        sleep.assert_awaited_once_with(5.0)

    async def test_cancellation_during_quota_wait_stops_retries(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        error = RateLimitError(
            "Please try again in 3s",
            response=httpx.Response(429, request=request), body=None,
        )
        call = AsyncMock(side_effect=error)
        with patch("summarizer._summarize_request", new=call):
            with patch("summarizer.asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
                with self.assertLogs("summarizer", level="WARNING"):
                    with self.assertRaises(asyncio.CancelledError):
                        await summarizer.summarize("Fuente")
        call.assert_awaited_once()

    async def test_non_transient_api_error_is_not_retried(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        error = APIStatusError(
            "prohibido", response=httpx.Response(403, request=request), body=None
        )
        with patch(
            "summarizer._summarize_request", new=AsyncMock(side_effect=error)
        ) as call, patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
            with self.assertLogs("summarizer", level="ERROR") as captured:
                with self.assertRaises(APIStatusError):
                    await summarizer.summarize(
                        "Fuente privada", operation_id="test-run"
                    )
        call.assert_awaited_once()
        sleep.assert_not_awaited()
        self.assertIn("test-run", "\n".join(captured.output))
        self.assertIn("bloque 1/1", "\n".join(captured.output))
        self.assertIn("HTTP=403", "\n".join(captured.output))
        self.assertNotIn("Fuente privada", "\n".join(captured.output))

    async def test_exhausted_transient_retries_raise(self) -> None:
        request = httpx.Request("POST", "https://example.invalid")
        error = APITimeoutError(request=request)
        with patch(
            "summarizer._summarize_request", new=AsyncMock(side_effect=error)
        ) as call, patch("summarizer.asyncio.sleep", new=AsyncMock()) as sleep:
            with self.assertLogs("summarizer", level="WARNING"):
                with self.assertRaises(APITimeoutError):
                    await summarizer.summarize("Fuente.")
        self.assertEqual(call.await_count, summarizer.SUMMARY_MAX_RETRIES)
        self.assertEqual(sleep.await_count, summarizer.SUMMARY_MAX_RETRIES - 1)

    async def test_empty_source_is_logged_without_calling_provider(self) -> None:
        with patch("summarizer._summarize_request", new=AsyncMock()) as call:
            with self.assertLogs("summarizer", level="ERROR"):
                with self.assertRaises(ValueError):
                    await summarizer.summarize(" \n ")
        call.assert_not_awaited()

    async def test_cancellation_propagates_without_retry(self) -> None:
        with patch(
            "summarizer._summarize_request", new=AsyncMock(side_effect=asyncio.CancelledError)
        ) as call:
            with self.assertRaises(asyncio.CancelledError):
                await summarizer.summarize("Fuente.")
        call.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
