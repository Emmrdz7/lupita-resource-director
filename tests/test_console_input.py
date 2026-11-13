"""Messages remain atomic across multiline paste, Unicode and local commands."""
import asyncio
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('local_console_input_test', ROOT / 'scripts/console_input.py')
ui = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ui)


class FallbackInputTests(unittest.TestCase):
    def test_eof_batch_is_one_message_not_one_per_line(self):
        source = '\n'.join('línea ' + str(i) for i in range(15)) + '\n\n'
        editor = ui.build_editor('unused-history', stream=io.StringIO(source))
        self.assertEqual(ui.read_message(editor), source)
        with self.assertRaises(EOFError): ui.read_message(editor)

    def test_unicode_blank_lines_and_spaces_are_preserved(self):
        source = '  Español 😀\r\n\r\n日本語\rfinal\r\n'
        editor = ui.EOFBlockEditor(io.StringIO(source))
        self.assertEqual(editor.read(), '  Español 😀\n\n日本語\nfinal\n')

    def test_clipboard_is_not_read_when_building_non_tty_editor(self):
        with patch.object(ui, 'clipboard_text') as clipboard:
            editor = ui.build_editor('unused-history', stream=io.StringIO('/command'))
            self.assertEqual(editor.read(), '/command')
        clipboard.assert_not_called()


@unittest.skipUnless(importlib.util.find_spec('prompt_toolkit'), 'prompt_toolkit dependency not installed')
class ToolkitInputTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.context = create_pipe_input(); self.pipe = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)
        self.editor = ui.build_editor(Path(self.temp.name) / 'input.history', input=self.pipe, output=DummyOutput())

    async def prompt(self):
        task = asyncio.create_task(self.editor.session.prompt_async('TEST> '))
        await asyncio.sleep(0.03)
        return task

    async def test_fifteen_line_bracketed_paste_never_submits_before_enter(self):
        task = await self.prompt()
        payload = '\r\n'.join('línea ' + str(i) for i in range(15)) + '\r\n\r\n'
        self.pipe.send_text('\x1b[200~' + payload + '\x1b[201~')
        await asyncio.sleep(0.08)
        self.assertFalse(task.done())
        self.assertEqual(self.editor.session.default_buffer.text, ui.normalize_paste(payload))
        self.pipe.send_text('\r')
        self.assertEqual(await asyncio.wait_for(task, 2), ui.normalize_paste(payload))

    async def test_single_line_local_command_preserved_exactly(self):
        task = await self.prompt(); self.pipe.send_text('/command\r')
        self.assertEqual(await asyncio.wait_for(task, 2), '/command')

    async def test_alt_enter_inserts_newline_without_submitting(self):
        task = await self.prompt(); self.pipe.send_text('primero\x1b\rsegundo')
        await asyncio.sleep(0.08)
        self.assertFalse(task.done())
        self.assertEqual(self.editor.session.default_buffer.text, 'primero\nsegundo')
        self.pipe.send_text('\r')
        self.assertEqual(await asyncio.wait_for(task, 2), 'primero\nsegundo')

    async def test_repeated_cancel_stays_in_one_prompt_and_accepts_fresh_input(self):
        task=await self.prompt()
        self.pipe.send_text('discard me'+('\x03'*80))
        await asyncio.sleep(.08)
        self.assertFalse(task.done())
        self.assertEqual(self.editor.session.default_buffer.text,'')
        self.pipe.send_text('nuevo\r')
        self.assertEqual(await asyncio.wait_for(task,2),'nuevo')

    async def test_ctrl_v_reads_clipboard_only_on_explicit_key_and_inserts_atomically(self):
        with patch.object(ui, 'clipboard_text', return_value='bloque uno\r\n\r\nbloque dos') as clipboard:
            task = await self.prompt(); clipboard.assert_not_called()
            self.pipe.send_text('\x16')
            await asyncio.sleep(0.08)
            clipboard.assert_called_once(); self.assertFalse(task.done())
            self.assertEqual(self.editor.session.default_buffer.text, 'bloque uno\n\nbloque dos')
            self.pipe.send_text('\r')
            self.assertEqual(await asyncio.wait_for(task, 2), 'bloque uno\n\nbloque dos')


if __name__ == '__main__': unittest.main()
