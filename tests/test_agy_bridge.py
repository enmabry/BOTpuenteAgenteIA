"""Unit and integration tests for agy_bridge and bot formatting/configuration."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agy_bridge
import bot


class TestAgyBridgeHelpers(unittest.TestCase):
    def test_build_agy_cmd_defaults(self) -> None:
        cmd = agy_bridge.build_agy_cmd("/usr/bin/agy", "resume git status")
        self.assertEqual(
            cmd,
            [
                "/usr/bin/agy",
                "-p",
                "resume git status",
                "--output-format",
                "stream-json",
                "--print-timeout",
                "2700s",
            ],
        )

    def test_build_agy_cmd_all_options_with_conversation(self) -> None:
        cmd = agy_bridge.build_agy_cmd(
            "/home/bry/.local/bin/agy",
            "- fix tests",
            yolo_mode=True,
            mode="auto",
            model="gemini-4-neon-high",
            agent="talos",
            resume=True,
            conversation_id="abc-123",
            timeout_sec=120,
        )
        self.assertEqual(
            cmd,
            [
                "/home/bry/.local/bin/agy",
                "-p",
                "- fix tests",
                "--output-format",
                "stream-json",
                "--print-timeout",
                "120s",
                "--dangerously-skip-permissions",
                "--mode",
                "auto",
                "--model",
                "gemini-4-neon-high",
                "--agent",
                "talos",
                "--conversation",
                "abc-123",
            ],
        )

    def test_agent_is_installed_checks_custom_agent_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(agy_bridge.agent_is_installed("talos", config_root=root))
            (root / "talos").mkdir()
            (root / "talos" / "agent.md").write_text("---\nname: talos\n---\n", encoding="utf-8")
            self.assertTrue(agy_bridge.agent_is_installed("talos", config_root=root))
            self.assertFalse(agy_bridge.agent_is_installed("", config_root=root))

    def test_build_agy_cmd_resume_without_id_uses_continue(self) -> None:
        cmd = agy_bridge.build_agy_cmd(
            "agy",
            "siguiente paso",
            resume=True,
            conversation_id=None,
            timeout_sec=0,
        )
        self.assertEqual(
            cmd,
            ["agy", "-p", "siguiente paso", "--output-format", "stream-json", "--continue"],
        )

    def test_format_duration(self) -> None:
        self.assertEqual(agy_bridge.format_duration(0), "0s")
        self.assertEqual(agy_bridge.format_duration(42.8), "42s")
        self.assertEqual(agy_bridge.format_duration(425), "7m 05s")
        self.assertEqual(agy_bridge.format_duration(2700), "45m 00s")
        self.assertEqual(agy_bridge.format_duration(3725), "1h 02m 05s")

    def test_clean_console_text_strips_ansi_and_spinner_cr(self) -> None:
        raw = "\x1b[32mOK\x1b[0m\r\n\r⠋ Cargando...\r⠙ Cargando...\rLista final"
        self.assertEqual(agy_bridge.clean_console_text(raw), "OK\nLista final")

    def test_parse_stream_lines_tracks_steps_targets_and_recent_actions(self) -> None:
        state = agy_bridge.StreamState()
        lines = [
            json.dumps(
                {
                    "event": "init",
                    "conversation_id": "conv-999",
                    "init": {"permission_mode": "request-review", "model": "gemini-3.8-flash-low"},
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-999",
                        "step_index": 3,
                        "step_type": "tool",
                        "tool_name": "edit_file",
                        "state": "ACTIVE",
                        "tool_info": {
                            "name": "edit_file",
                            "parameters": {"Path": "/home/bry/repo/README.md"},
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-999",
                        "step_index": 3,
                        "step_type": "tool",
                        "tool_name": "edit_file",
                        "state": "DONE",
                        "tool_info": {
                            "name": "edit_file",
                            "parameters": {"Path": "/home/bry/repo/README.md"},
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-999",
                        "step_index": 4,
                        "step_type": "agent_response",
                        "text_delta": "Hola ",
                        "state": "ACTIVE",
                    },
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-999",
                        "status": "SUCCESS",
                        "response": "Hola mundo\n",
                        "usage": {"total_tokens": 1234},
                    },
                }
            ),
        ]

        agy_bridge.parse_stream_line(lines[0], state)
        self.assertEqual(state.conversation_id, "conv-999")
        self.assertEqual(state.permission_mode, "request-review")
        self.assertEqual(state.model, "gemini-3.8-flash-low")

        agy_bridge.parse_stream_line(lines[1], state)
        self.assertEqual(state.step_count, 4)
        self.assertEqual(state.tools_used, ["edit_file"])
        self.assertIn("README.md", state.current_activity)

        agy_bridge.parse_stream_line(lines[2], state)
        self.assertEqual(state.tool_calls_count, 1)
        self.assertEqual(state.recent_actions, ["✓ edit README.md"])
        self.assertEqual(state.files_modified, ["README.md"])
        self.assertIn("razonando", state.current_activity)

        agy_bridge.parse_stream_line(lines[3], state)
        self.assertEqual(state.step_count, 5)
        self.assertEqual(state.text_chunks, ["Hola "])
        self.assertIn("redactando", state.current_activity)

        agy_bridge.parse_stream_line(lines[4], state)
        self.assertEqual(state.result_status, "SUCCESS")
        self.assertEqual(state.result_response, "Hola mundo\n")
        self.assertEqual(state.usage, {"total_tokens": 1234})

    def test_format_telegram_html_full_markdown_without_raw_symbols(self) -> None:
        raw = "\n".join(
            [
                "## Resumen de **cambios**",
                "### Detalle",
                "",
                "Se actualizó [README.md](file:///home/bry/repo/README.md#L1-L20) y [`bot.py`](file:///home/bry/bot.py).",
                "Visita [Antigravity](https://antigravity.google) para ver *más* sobre `my_var_name` y my_plain_var.",
                "",
                "- [x] Tarea **lista**",
                "- [ ] Pendiente ~~vieja~~",
                "- Elemento normal",
                "  - Sub-elemento",
                "",
                "> Nota importante con `<tag>`",
                "---",
                "| Archivo | Cambio |",
                "| --- | --- |",
                "| `README.md` | Actualiza arquitectura |",
                "",
                "```python",
                "print('<ok>', a * b)",
                "```",
                "```text",
                "bloque sin cerrar",
            ]
        )
        rendered = agy_bridge.format_telegram_html(raw)

        # Encabezados limpios sin '#' ni <b> anidados
        self.assertIn("<b>Resumen de cambios</b>", rendered)
        self.assertIn("<b>▸ Detalle</b>", rendered)
        self.assertNotIn("##", rendered)
        self.assertNotIn("<b><b>", rendered)

        # Links file:// convertidos a <code> sin URL cruda, sin <code> anidado
        self.assertIn("<code>README.md</code>", rendered)
        self.assertIn("<code>bot.py</code>", rendered)
        self.assertNotIn("file://", rendered)
        self.assertNotIn("<code><code>", rendered)
        self.assertIn('<a href="https://antigravity.google">Antigravity</a>', rendered)

        # Estilos inline sin corromper snake_case
        self.assertIn("<i>más</i>", rendered)
        self.assertIn("<code>my_var_name</code>", rendered)
        self.assertIn("my_plain_var", rendered)
        self.assertNotIn("<i>plain</i>", rendered)
        self.assertIn("<s>vieja</s>", rendered)

        # Listas, checkboxes, citas, separador y tabla limpia sin '|'
        self.assertIn("☑ Tarea <b>lista</b>", rendered)
        self.assertIn("☐ Pendiente <s>vieja</s>", rendered)
        self.assertIn("• Elemento normal", rendered)
        self.assertIn("  ◦ Sub-elemento", rendered)
        self.assertIn("<blockquote>Nota importante con <code>&lt;tag&gt;</code></blockquote>", rendered)
        self.assertIn("──────────", rendered)
        self.assertIn("▸ <b><code>README.md</code></b> — Actualiza arquitectura", rendered)
        self.assertNotIn("| --- |", rendered)

        # Bloques de código balanceados y sin parsear '*' dentro
        self.assertIn('<pre><code class="language-python">print(\'&lt;ok&gt;\', a * b)</code></pre>', rendered)
        self.assertIn('<pre><code class="language-text">bloque sin cerrar</code></pre>', rendered)
        self.assertEqual(rendered.count("<pre>"), rendered.count("</pre>"))
        self.assertEqual(rendered.count("<code"), rendered.count("</code>"))

    def test_split_markdown_chunks_preserves_code_fences(self) -> None:
        raw = "Intro\n```python\n" + "\n".join(f"x_{i} = {i}" for i in range(40)) + "\n```\nFin"
        chunks = agy_bridge.split_markdown_chunks(raw, max_chars=180)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            html_out = agy_bridge.format_telegram_html(chunk)
            self.assertEqual(html_out.count("<pre>"), html_out.count("</pre>"))

    def test_resolve_target_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            sub = base / "proj"
            sub.mkdir()
            self.assertEqual(agy_bridge.resolve_target_dir(base, "proj"), sub)
            self.assertEqual(agy_bridge.resolve_target_dir(sub, ".."), base)


class TestRunAgyAsync(unittest.IsolatedAsyncioTestCase):
    async def test_run_agy_handles_large_ndjson_line_and_stderr(self) -> None:
        # >120KB response in a single JSON line exceeds default 64KB asyncio StreamReader limit.
        script = (
            "import json, sys\n"
            "big = 'A' * 130000\n"
            "print(json.dumps({'event':'init','conversation_id':'id-big','init':{'permission_mode':'auto'}}), flush=True)\n"
            "print(json.dumps({'event':'step_update','step_update':{'step_index':2,'step_type':'tool','tool_name':'view_file','state':'DONE'}}), flush=True)\n"
            "print('aviso de permiso', file=sys.stderr, flush=True)\n"
            "print(json.dumps({'event':'result','result':{'conversation_id':'id-big','status':'SUCCESS','response':big,'usage':{'total_tokens':42}}}), flush=True)\n"
        )
        state = agy_bridge.StreamState()
        result = await agy_bridge.run_agy(
            [sys.executable, "-c", script],
            Path.cwd(),
            timeout_sec=15,
            state=state,
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.conversation_id, "id-big")
        self.assertEqual(len(result.response), 130000)
        self.assertEqual(result.tools_used, ["view_file"])
        self.assertEqual(result.tool_calls_count, 1)
        self.assertEqual(result.step_count, 3)
        self.assertEqual(result.stderr, "aviso de permiso")

    async def test_run_agy_timeout(self) -> None:
        script = "import time; time.sleep(10)"
        result = await agy_bridge.run_agy(
            [sys.executable, "-c", script],
            Path.cwd(),
            timeout_sec=1,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "TIMEOUT")
        self.assertIn("Timeout alcanzado", result.error)

    async def test_run_agy_cancel(self) -> None:
        script = "import time; print('{\"event\":\"init\",\"conversation_id\":\"id-c\"}', flush=True); time.sleep(10)"
        cancel_event = asyncio.Event()
        proc_holder: list[asyncio.subprocess.Process] = []

        def on_start(proc: asyncio.subprocess.Process) -> None:
            proc_holder.append(proc)

        task = asyncio.create_task(
            agy_bridge.run_agy(
                [sys.executable, "-c", script],
                Path.cwd(),
                timeout_sec=15,
                on_process_start=on_start,
                cancel_event=cancel_event,
            )
        )
        for _ in range(50):
            if proc_holder:
                break
            await asyncio.sleep(0.05)
        self.assertTrue(proc_holder)
        cancel_event.set()
        await agy_bridge.terminate_process(proc_holder[0], grace_sec=0.5)
        result = await task
        self.assertEqual(result.status, "CANCELED")


class TestBotUiAndConfig(unittest.TestCase):
    def test_load_config_parses_env_and_default_45m_timeout(self) -> None:
        env = {
            "BOT_TOKEN": "999999:valid-token-value",
            "ALLOWED_USER_ID": "111, 222",
            "DEFAULT_WORKDIR": str(Path.cwd()),
            "AGY_DEFAULT_MODE": "auto",
            "AGY_DEFAULT_MODEL": "gemini-3.8-flash-low",
            "AGY_START_YOLO": "true",
        }
        with mock.patch("bot.load_dotenv"), mock.patch.dict(os.environ, env, clear=True):
            cfg = bot.load_config()
        self.assertEqual(cfg.allowed_user_ids, {111, 222})
        self.assertEqual(cfg.timeout_sec, 2700)
        self.assertEqual(cfg.default_mode, "auto")
        self.assertEqual(cfg.default_model, "gemini-3.8-flash-low")
        self.assertTrue(cfg.start_yolo)

    def test_render_progress_card_shows_steps_and_recent_actions(self) -> None:
        state = agy_bridge.StreamState(
            model="gemini-4-neon-xhigh",
            current_activity="▸ edit README.md",
            step_count=12,
            tool_calls_count=5,
            recent_actions=["✓ read admin.py", "✓ edit bot.py"],
        )
        card = bot._render_progress_card("⠹", 125, state, "Aurora", "INVAR", "main", "SAFE")
        self.assertIn("TALOS", card)
        self.assertIn("Aurora", card)
        self.assertIn("INVAR (main)", card)
        self.assertIn("2m 05s", card)
        self.assertIn("paso <b>12</b>", card)
        self.assertIn("<b>5</b> ops", card)
        self.assertIn("edit README.md", card)
        self.assertIn("read admin.py", card)

    def test_apply_persona_and_anchored_prompt_and_status_header(self) -> None:
        wrapped = agy_bridge.apply_persona("revisa tests", "Trato directo.")
        self.assertIn("Trato directo.", wrapped)
        self.assertIn("revisa tests", wrapped)
        self.assertEqual(agy_bridge.apply_persona("revisa tests", ""), "revisa tests")

        anchored = agy_bridge.build_anchored_prompt(
            "revisa tests",
            node_name="Aurora",
            cwd=Path("/tmp/demo"),
            git_summary="main (2 cambios)",
            persona_text="Sin relleno.",
            include_persona=True,
        )
        self.assertTrue(anchored.startswith("revisa tests"))
        self.assertIn("Nodo: Aurora", anchored)
        self.assertIn("Directorio de trabajo: /tmp/demo", anchored)
        self.assertIn("Git: main (2 cambios)", anchored)
        self.assertIn("Sin relleno.", anchored)
        self.assertIn("revisa tests", anchored)

        anchored_resume = agy_bridge.build_anchored_prompt(
            "sigue",
            node_name="Aurora",
            cwd=Path("/tmp/demo"),
            git_summary="main (2 cambios)",
            persona_text="Sin relleno.",
            include_persona=False,
        )
        self.assertIn("Directorio de trabajo: /tmp/demo", anchored_resume)
        self.assertNotIn("Sin relleno.", anchored_resume)

        res = agy_bridge.AgyResult(
            returncode=0,
            status="SUCCESS",
            response="ok",
            error="",
            stderr="",
            conversation_id="abcdef123456",
            permission_mode="auto",
            model="gemini-4-neon-xhigh",
            tools_used=["edit_file", "run_command"],
            usage={"total_tokens": 5000},
            elapsed_sec=84,
            step_count=9,
            tool_calls_count=3,
            files_modified=["README.md", "bot.py"],
            commands_run=["pytest"],
        )
        header = bot._build_status_header(
            res, "SAFE", "INVAR", node_name="Aurora", git_summary="main (2 cambios)"
        )
        self.assertIn("Aurora · INVAR", header)
        self.assertIn("main (2 cambios)", header)
        self.assertIn("1m 24s", header)
        self.assertIn("Δ <code>README.md, bot.py</code>", header)
        self.assertIn("▸ cmds: <code>1</code>", header)


if __name__ == "__main__":
    unittest.main()
