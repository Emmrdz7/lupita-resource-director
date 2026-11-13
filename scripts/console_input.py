"""Local editable message input: a pasted block is data, never a send command.

Uses prompt_toolkit's Windows/VT input handling. Clipboard access occurs only
after an explicit Ctrl+V key. Non-TTY input is one complete EOF-delimited block,
never a loop that dispatches its individual lines.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import signal


def atomic_paste_keys(keys):
    """Fold a native input burst into literal text, never multiple send keys.

    Windows can translate paste into ordinary KEY_EVENTs, with no bracketed
    paste delimiters. Preserve non-text controls while grouping text/newlines.
    """
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.key_binding.key_processor import KeyPress
    output=[];segment=[]
    def flush():
        if not segment:return
        pasted=any(key.key==Keys.BracketedPaste for key in segment)
        text=any(not isinstance(key.key,Keys) for key in segment)
        control=any(key.key in {Keys.ControlM,Keys.ControlJ,Keys.ControlI} for key in segment)
        if pasted or (text and control):
            data=normalize_paste(''.join(key.data for key in segment))
            # VT input can split a non-BMP character into UTF-16 code units.
            if any('\ud800'<=c<='\udfff' for c in data):
                data=data.encode('utf-16-le','surrogatepass').decode('utf-16-le',errors='replace')
            output.append(KeyPress(Keys.BracketedPaste,data))
        else:output.extend(segment)
        segment.clear()
    for key in keys:
        if not isinstance(key.key,Keys) or key.key in {Keys.ControlM,Keys.ControlJ,Keys.ControlI,Keys.BracketedPaste}:
            segment.append(key)
        else:flush();output.append(key)
    flush()
    return output


def windows_input():
    """Read a complete Windows burst before exposing any embedded Enter."""
    from prompt_toolkit.input.win32 import Win32Input, ConsoleInputReader, raw_mode
    from prompt_toolkit.eventloop.win32 import wait_for_handles
    class ClassicRawMode(raw_mode):
        def _patch(self):
            from ctypes import windll
            from ctypes.wintypes import DWORD
            # Explicitly clear inherited VT input, including after an old
            # terminal process ended without restoring its console mode.
            mode=self.original_mode.value & ~(0x0001|0x0002|0x0004|0x0200)
            if not windll.kernel32.SetConsoleMode(self.handle,DWORD(mode)):
                raise OSError('No se pudo activar la entrada nativa de Windows')
    class AtomicWindowsInput(Win32Input):
        def __init__(self):
            super().__init__()
            self.console_input_reader.close()
            self._use_virtual_terminal_input=False
            self.console_input_reader=ConsoleInputReader(recognize_paste=False)
        def raw_mode(self):
            return ClassicRawMode()
        def read_keys(self):
            keys=super().read_keys()
            if not keys:return keys
            size=sum(len(key.data) for key in keys)
            # A paste crosses the native reader's 2048-record boundaries.
            # Wait for an input-quiet boundary, not merely one read() result.
            while wait_for_handles([self.handle],timeout=80) is not None:
                incoming=super().read_keys();keys.extend(incoming)
                size+=sum(len(key.data) for key in incoming)
                if size>2*1024*1024:
                    raise ValueError('El pegado supera el límite de entrada de 2 MB; no se envió.')
            return atomic_paste_keys(keys)
    return AtomicWindowsInput()


def normalize_paste(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError('Clipboard content must be text')
    return text.replace('\r\n', '\n').replace('\r', '\n')


def clipboard_text() -> str:
    """Read only current Unicode clipboard text after explicit user intent."""
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        user = ctypes.WinDLL('user32', use_last_error=True)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        user.OpenClipboard.argtypes = [wintypes.HWND]
        user.OpenClipboard.restype = wintypes.BOOL
        user.CloseClipboard.argtypes = []
        user.CloseClipboard.restype = wintypes.BOOL
        user.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        user.IsClipboardFormatAvailable.restype = wintypes.BOOL
        user.GetClipboardData.argtypes = [wintypes.UINT]
        user.GetClipboardData.restype = wintypes.HANDLE
        kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel.GlobalLock.restype = ctypes.c_void_p
        kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel.GlobalSize.argtypes = [wintypes.HGLOBAL]
        kernel.GlobalSize.restype = ctypes.c_size_t
        if not user.OpenClipboard(None):
            raise RuntimeError('Clipboard is temporarily unavailable')
        try:
            if not user.IsClipboardFormatAvailable(13):
                raise RuntimeError('Clipboard contains no Unicode text')
            handle = user.GetClipboardData(13)
            size = kernel.GlobalSize(handle) if handle else 0
            if not handle or size <= 0 or size > 2 * 1024 * 1024:
                raise RuntimeError('Clipboard text is unavailable or too large')
            pointer = kernel.GlobalLock(handle)
            if not pointer:
                raise RuntimeError('Clipboard text cannot be opened')
            try:
                return ctypes.wstring_at(pointer, size // ctypes.sizeof(ctypes.c_wchar)).split('\0', 1)[0]
            finally:
                kernel.GlobalUnlock(handle)
        finally:
            user.CloseClipboard()
    try:
        import pyperclip  # Optional, already-installed desktop adapter only.
    except ImportError as error:
        raise RuntimeError('Use the terminal paste shortcut') from error
    value = pyperclip.paste()
    if not isinstance(value, str) or len(value) > 1024 * 1024:
        raise RuntimeError('Clipboard text is unavailable or too large')
    return value


class EOFBlockEditor:
    """Pipe/redirection input is one explicit message, including all newlines."""
    def __init__(self, stream):
        self.stream = stream
        self.consumed = False

    def read(self, prompt=''):
        if self.consumed:
            raise EOFError
        self.consumed = True
        value = self.stream.read()
        if not value:
            raise EOFError
        return normalize_paste(value)


class PromptSessionEditor:
    def __init__(self, history_path, *, input=None, output=None):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.history import FileHistory
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.keys import Keys
        from prompt_toolkit.styles import Style
        self.status = 'Enter: enviar · Alt+Enter: nueva línea · pegar: revisar antes de enviar'
        self.display = None
        bindings = KeyBindings()

        @bindings.add(Keys.BracketedPaste)
        def paste(event):
            event.current_buffer.insert_text(normalize_paste(event.data))

        @bindings.add('enter')
        @bindings.add('c-j')
        def send(event):
            event.current_buffer.validate_and_handle()

        @bindings.add('escape', 'enter')
        def newline(event):
            event.current_buffer.insert_text('\n')

        @bindings.add('c-v')
        def explicit_clipboard(event):
            try:
                event.current_buffer.insert_text(normalize_paste(clipboard_text()))
                self.status = 'Pegado listo para revisar · Enter: enviar · Alt+Enter: nueva línea'
            except (OSError, RuntimeError, TypeError):
                self.status = 'No se pudo pegar. Prueba Ctrl+Shift+V o el pegado de la terminal.'
                event.app.output.bell()

        @bindings.add('c-c')
        @bindings.add(Keys.SIGINT)
        def cancel(event):
            # Do not close/reopen the prompt: that carries queued Ctrl+C and
            # pasted lines into repeated prompts through toolkit typeahead.
            self.cancel_input()

        @bindings.add('c-d')
        def eof(event):
            if not event.current_buffer.text:
                event.app.exit(exception=EOFError)
            else:
                event.current_buffer.delete()

        history_path = Path(history_path)
        history_path.parent.mkdir(parents=True, exist_ok=True)
        if input is None and os.name=='nt':
            input=windows_input()
            if output is None:
                from prompt_toolkit.output.win32 import Win32Output
                output=Win32Output(sys.stdout)
        self.session = PromptSession(
            multiline=True, key_bindings=bindings, history=FileHistory(str(history_path)),
            enable_history_search=True, complete_while_typing=False,
            bottom_toolbar=self.toolbar, input=input, output=output,
            refresh_interval=.25,
            style=Style.from_dict({'bottom-toolbar': 'bg:#101722 fg:#e6edf3',
                                   'bottom-toolbar.text': 'bg:#101722 fg:#e6edf3'}),
        )

    def toolbar(self, status=None):
        status = self.status if status is None else status
        if self.display is None: return status
        from prompt_toolkit.formatted_text import ANSI
        size = self.session.app.output.get_size()
        panel = self.display.render(width=max(20, size.columns - 1))
        if hasattr(self.display, 'selection_line'):
            panel = self.display.selection_line(width=max(20, size.columns - 1)) + '\n' + panel
        # Keep input visible on a short terminal. /usage retains the full view.
        lines = panel.splitlines()
        available = max(2, size.rows - 7)
        if len(lines) > available:
            lines = lines[:available - 1] + ['Más bolsas: /usage · amplía la ventana para ver todo']
        return ANSI('\n'.join(lines) + '\n\x1b[0m' + status)

    def working(self):
        from console_live import WorkView
        return WorkView(self.session.app.output, lambda: self.toolbar('Trabajando · Ctrl+C: cancelar'))

    def cancel_input(self):
        app=self.session.app
        app.key_processor.empty_queue()
        app.current_buffer.reset()
        self.status='Entrada vacía · escribe o pega un mensaje'
        app.invalidate()

    def read(self, prompt='> '):
        # Real Windows Ctrl+C can arrive as an OS signal, not a key event.
        # Scope this handler to editing; execution retains its normal interrupt.
        previous=signal.getsignal(signal.SIGINT)
        def cancel_signal(signum,frame):
            app=self.session.app
            if app.loop and app.is_running:app.loop.call_soon_threadsafe(self.cancel_input)
        signal.signal(signal.SIGINT,cancel_signal)
        try:return self.session.prompt(prompt)
        finally:signal.signal(signal.SIGINT,previous)


def build_editor(history_path, *, input=None, output=None, stream=None):
    source = sys.stdin if stream is None else stream
    if input is None and not source.isatty():
        return EOFBlockEditor(source)
    try:
        return PromptSessionEditor(history_path, input=input, output=output)
    except ImportError as error:
        # Never silently return to input(): it would split a pasted block into
        # individually executable requests, the original data-loss failure.
        raise RuntimeError('Falta el editor local prompt_toolkit; no se enviará texto por líneas.') from error


def read_message(editor, prompt='> '):
    """Return a single reviewed message; this function never dispatches work."""
    return editor.read(prompt)
