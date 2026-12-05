"""Unit and integration tests for state_store, Git inspection, SQLite history, and /panel UI."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import bot
import power_guard
import state_store
import talos_cli
import talos_ui


class TestStateStore(unittest.TestCase):
    def test_atomic_save_and_load_roundtrip_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proj = root / "repo-a"
            proj.mkdir()
            state_path = root / "state.json"

            store = state_store.StateStore(state_path)
            saved = state_store.PersistedState(
                cwd=proj,
                yolo_mode=True,
                agy_mode="plan",
                agy_model="gemini-4-neon-high",
                persona_enabled=False,
                yolo_confirm=True,
                conversations_by_dir={str(proj): "conv-12345678"},
                panel_chat_id=123456789,
                panel_message_id=42,
            )
            store.save(saved)

            mode = stat.S_IMODE(os.stat(state_path).st_mode)
            self.assertEqual(mode, 0o600)

            defaults = state_store.PersistedState(cwd=root)
            loaded = store.load(defaults)
            self.assertEqual(loaded.cwd, proj)
            self.assertTrue(loaded.yolo_mode)
            self.assertEqual(loaded.agy_mode, "plan")
            self.assertEqual(loaded.agy_model, "gemini-4-neon-high")
            self.assertFalse(loaded.persona_enabled)
            self.assertTrue(loaded.yolo_confirm)
            self.assertEqual(loaded.conversations_by_dir, {str(proj): "conv-12345678"})
            self.assertEqual(loaded.panel_chat_id, 123456789)
            self.assertEqual(loaded.panel_message_id, 42)

    def test_load_handles_corrupt_json_and_missing_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state_path = root / "state.json"
            store = state_store.StateStore(state_path)
            defaults = state_store.PersistedState(cwd=root, yolo_mode=False)

            # JSON corrupto -> defaults sin explotar
            state_path.write_text("{invalid json", encoding="utf-8")
            self.assertEqual(store.load(defaults).cwd, root)

            # Directorio guardado ya no existe -> fallback a defaults.cwd
            state_path.write_text('{"cwd": "/no/existe/este/dir", "yolo_mode": true}', encoding="utf-8")
            loaded = store.load(defaults)
            self.assertEqual(loaded.cwd, root)
            self.assertTrue(loaded.yolo_mode)

    def test_active_run_store_tracks_live_and_ignores_dead_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            active_store = state_store.ActiveRunStore(root / "active_run.json")
            live_run = state_store.ActiveRun(
                pid=os.getpid(),
                node_name="Aurora",
                cwd=str(root),
                repo_name=root.name,
                git_branch="main",
                mode="SAFE",
                model="gemini-4-neon-xhigh",
                prompt="actualiza docs",
                started_at="2026-12-04T21:00:00+01:00",
                conversation_id="conv-live-1",
                step_count=5,
                tool_calls_count=2,
                current_activity="▸ edit README.md",
                recent_actions=["✓ read bot.py"],
                files_modified=["README.md"],
            )
            active_store.write(live_run)
            loaded = active_store.read()
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.conversation_id, "conv-live-1")
            self.assertEqual(loaded.files_modified, ["README.md"])

            # PID inexistente -> debe considerarse no activo (None)
            dead_run = state_store.ActiveRun(**{**live_run.to_dict(), "pid": 99999999})
            active_store.write(dead_run)
            self.assertIsNone(active_store.read())

            active_store.clear()
            self.assertFalse((root / "active_run.json").exists())

    def test_talos_cli_resolve_target_prefers_run_id_then_state_then_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo_a = root / "INVAR"
            repo_b = root / "NUDA"
            repo_a.mkdir()
            repo_b.mkdir()
            history = state_store.ExecutionHistory(root / "talos.db")
            rid = history.record_run(
                node_name="Aurora",
                cwd=repo_b,
                git_branch="main",
                mode="SAFE",
                model=None,
                resume=False,
                prompt="test",
                status="SUCCESS",
                returncode=0,
                elapsed_sec=1.0,
                step_count=1,
                tool_calls_count=0,
                files_modified=[],
                commands_count=0,
                total_tokens=10,
                conversation_id="conv-from-db",
                output_excerpt="ok",
            )
            persisted = state_store.PersistedState(
                cwd=repo_a,
                conversations_by_dir={str(repo_a): "conv-from-state"},
            )
            # Por run_id explícito
            d1, c1, _ = talos_cli._resolve_target(rid, persisted, history, None)
            self.assertEqual((d1, c1), (repo_b, "conv-from-db"))
            # Sin run_id -> usa estado actual
            d2, c2, _ = talos_cli._resolve_target(None, persisted, history, None)
            self.assertEqual((d2, c2), (repo_a, "conv-from-state"))
            # Sin hilo en estado -> cae a la última ejecución del historial
            persisted_empty = state_store.PersistedState(cwd=repo_a)
            d3, c3, _ = talos_cli._resolve_target(None, persisted_empty, history, None)
            self.assertEqual((d3, c3), (repo_b, "conv-from-db"))

            # _fetch_new_runs_since devuelve solo ejecuciones nuevas en orden ascendente
            rid2 = history.record_run(
                node_name="Aurora",
                cwd=repo_a,
                git_branch="main",
                mode="SAFE",
                model=None,
                resume=False,
                prompt="segunda orden",
                status="SUCCESS",
                returncode=0,
                elapsed_sec=2.5,
                step_count=2,
                tool_calls_count=1,
                files_modified=["README.md"],
                commands_count=0,
                total_tokens=50,
                conversation_id="conv-2",
                output_excerpt="Listo.",
            )
            newer = talos_cli._fetch_new_runs_since(history, rid)
            self.assertEqual([r.id for r in newer], [rid2])
            self.assertEqual(talos_cli._fetch_new_runs_since(history, rid2), [])

    def test_talos_ui_box_alignment_and_power_meter(self) -> None:
        meter = talos_ui.format_power_meter(
            power_guard.PowerStatus(battery_percent=40, battery_status="Discharging", ac_online=False),
            color=False,
        )
        self.assertEqual(meter, "[████░░░░░░]  40% BAT")

        box = talos_ui.render_box(
            "TALOS // AURORA",
            [
                talos_ui.kv_line("PATH", "~/Documentos/Repositorios/INVAR", color=True),
                "---",
                talos_ui.kv_line("ORDEN", "texto largo " + ("x" * 90), color=True),
            ],
            right_badge=talos_ui.format_badge("● ACTIVE", talos_ui.C_PATINA, color=True),
            footer_right=talos_ui.style("talos diff", talos_ui.C_BRONZE, color=True),
            width=64,
            color=True,
        )
        # Cada línea de la caja debe medir exactamente 64 celdas visuales.
        for line in box.splitlines():
            self.assertEqual(talos_ui.vis_len(line), 64, f"Desalineada: {talos_ui.strip_ansi(line)!r}")

        rec = state_store.RunRecord(
            id=7,
            created_at="2026-12-05T23:10:00+01:00",
            node_name="Aurora",
            cwd="/tmp",
            repo_name="INVAR",
            git_branch="main",
            mode="SAFE",
            model="gemini-4-neon-high",
            resume=False,
            prompt="revisa arquitectura",
            status="SUCCESS",
            returncode=0,
            elapsed_sec=74.0,
            step_count=8,
            tool_calls_count=4,
            files_modified=["README.md", "bot.py"],
            commands_count=1,
            total_tokens=12000,
            conversation_id="conv-7",
            output_excerpt="Todo validado.\nSin regresiones.",
        )
        receipt = talos_cli._format_receipt_box(rec, width=72, color=False)
        for line in receipt.splitlines():
            self.assertEqual(talos_ui.vis_len(line), 72, f"Receipt desalineado: {line!r}")
        self.assertIn("RECEIPT #7", receipt)
        self.assertIn("README.md, bot.py", receipt)
        self.assertIn("talos open 7", receipt)


class TestExecutionHistory(unittest.TestCase):
    def test_record_and_query_runs_global_and_by_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo_a = root / "INVAR"
            repo_b = root / "NUDA"
            repo_a.mkdir()
            repo_b.mkdir()

            history = state_store.ExecutionHistory(root / "talos.db")
            id1 = history.record_run(
                node_name="Aurora",
                cwd=repo_a,
                git_branch="main",
                mode="SAFE",
                model="gemini-4-neon-high",
                resume=False,
                prompt="audita arquitectura",
                status="SUCCESS",
                returncode=0,
                elapsed_sec=12.4,
                step_count=6,
                tool_calls_count=3,
                files_modified=["README.md", "app.py"],
                commands_count=1,
                total_tokens=4200,
                conversation_id="conv-aaa",
                output_excerpt="Todo limpio.",
            )
            id2 = history.record_run(
                node_name="Aurora",
                cwd=repo_b,
                git_branch="dev",
                mode="YOLO",
                model="gemini-3.8-flash-high",
                resume=True,
                prompt="corre pytest",
                status="ERROR",
                returncode=1,
                elapsed_sec=4.0,
                step_count=2,
                tool_calls_count=1,
                files_modified=[],
                commands_count=1,
                total_tokens=900,
                conversation_id="conv-bbb",
                output_excerpt="1 test failed",
            )

            self.assertGreater(id2, id1)
            all_runs = history.recent_runs(limit=10)
            self.assertEqual([r.id for r in all_runs], [id2, id1])

            only_a = history.recent_runs(limit=10, cwd=repo_a)
            self.assertEqual(len(only_a), 1)
            self.assertEqual(only_a[0].repo_name, "INVAR")
            self.assertEqual(only_a[0].files_modified, ["README.md", "app.py"])

            single = history.get_run(id1)
            self.assertIsNotNone(single)
            assert single is not None
            self.assertEqual(single.total_tokens, 4200)


class TestGitAndEnvHelpers(unittest.TestCase):
    def test_git_info_and_report_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # Sin git
            self.assertFalse(state_store.get_git_info(root).is_repo)
            self.assertEqual(state_store.get_git_info(root).summary, "sin git")

            # Inicializar repo Git real
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)

            unborn = state_store.get_git_info(root)
            self.assertTrue(unborn.is_repo)
            self.assertEqual(unborn.branch, "main")
            self.assertEqual(unborn.dirty_count, 0)

            (root / "a.txt").write_text("hola\n", encoding="utf-8")
            subprocess.run(["git", "add", "a.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            clean = state_store.get_git_info(root)
            self.assertEqual(clean.summary, "main (limpio)")

            (root / "a.txt").write_text("hola mundo\n", encoding="utf-8")
            (root / "nuevo.txt").write_text("x\n", encoding="utf-8")
            dirty = state_store.get_git_info(root)
            self.assertEqual(dirty.dirty_count, 2)
            self.assertEqual(dirty.summary, "main (2 cambios)")

            report = state_store.get_git_report(root)
            self.assertIn("## main", report)
            self.assertIn("a.txt", report)
            self.assertIn("nuevo.txt", report)

    def test_list_projects_ignores_hidden_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "Beta").mkdir()
            (root / "alpha").mkdir()
            (root / ".hidden").mkdir()
            (root / "file.txt").write_text("x", encoding="utf-8")

            projects = state_store.list_projects(root)
            self.assertEqual([p.name for p in projects], ["alpha", "Beta"])

    def test_uptime_short(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "uptime"
            p.write_text("22440.50 1000.00\n", encoding="utf-8")
            self.assertEqual(state_store.get_uptime_short(p), "6h 14m")
            p.write_text("388800.00 1000.00\n", encoding="utf-8")
            self.assertEqual(state_store.get_uptime_short(p), "4d 12h")


class TestPanelAndYoloGate(unittest.IsolatedAsyncioTestCase):
    async def test_yolo_confirm_gate_creates_pending_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cfg = bot.BotConfig(
                bot_token="999:test",
                allowed_user_ids={1},
                default_workdir=root,
                repos_root=root,
                node_name="Aurora",
                timeout_sec=2700,
                agy_bin=None,
                default_mode=None,
                default_model=None,
                start_yolo=True,
                yolo_confirm=True,
                keep_awake=False,
                keep_awake_what="idle:sleep",
                persona_file=None,
                persona_enabled=False,
                state_file=root / "state.json",
                history_db=root / "talos.db",
            )
            state = bot.BotState(current_dir=root, yolo_mode=True, yolo_confirm=True)
            context = SimpleNamespace(
                application=SimpleNamespace(
                    bot_data={"config": cfg, "state": state}
                )
            )
            fake_msg = mock.AsyncMock()
            fake_msg.reply_text = mock.AsyncMock()

            await bot.request_or_execute_prompt(fake_msg, 123, context, "borra los temporales", resume=False)

            self.assertEqual(len(state.pending_prompts), 1)
            fake_msg.reply_text.assert_awaited_once()
            sent_text = fake_msg.reply_text.call_args.args[0]
            self.assertIn("CONFIRMAR · YOLO", sent_text)
            self.assertIn("Aurora", sent_text)
            self.assertIn("borra los temporales", sent_text)

    def test_panel_card_and_views_render_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "INVAR").mkdir()
            (root / "NUDA").mkdir()
            cfg = bot.BotConfig(
                bot_token="999:test",
                allowed_user_ids={1},
                default_workdir=root,
                repos_root=root,
                node_name="Aurora",
                timeout_sec=2700,
                agy_bin=None,
                default_mode=None,
                default_model=None,
                start_yolo=False,
                yolo_confirm=True,
                keep_awake=False,
                keep_awake_what="idle:sleep",
                persona_file=None,
                persona_enabled=True,
                state_file=root / "state.json",
                history_db=root / "talos.db",
            )
            state = bot.BotState(current_dir=root / "INVAR")
            git_info = state_store.GitInfo(is_repo=True, branch="main", dirty_count=2)

            card = bot._build_panel_card_html(cfg, state, git_info)
            self.assertIn("TALOS · PANEL", card)
            self.assertIn("Aurora", card)
            self.assertIn("main (2 cambios)", card)

            proj_text, proj_markup = bot._build_projects_view(cfg, state)
            self.assertIn("PROYECTOS", proj_text)
            labels = [btn.text for row in proj_markup.inline_keyboard for btn in row]
            self.assertIn("▸ INVAR", labels)
            self.assertIn("NUDA", labels)

            modes_text, modes_markup = bot._build_modes_view(state)
            self.assertIn("MODO Y PERMISOS", modes_text)
            mode_labels = [btn.text for row in modes_markup.inline_keyboard for btn in row]
            self.assertTrue(any("plan" in lbl for lbl in mode_labels))
            self.assertTrue(any("YOLO: OFF" in lbl for lbl in mode_labels))


if __name__ == "__main__":
    unittest.main()
