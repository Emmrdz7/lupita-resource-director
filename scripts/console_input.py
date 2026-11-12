"""Local editable message input: a pasted block is data, never a send command.

Uses prompt_toolkit's Windows/VT input handling. Clipboard access occurs only
after an explicit Ctrl+V key. Non-TTY input is one complete EOF-delimited block,
never a loop that dispatches its individual lines.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys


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
        self.status = 'Enter: enviar · Alt+Enter: nueva línea · pegar: revisar antes de enviar'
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
        def cancel(event):
            event.app.exit(exception=KeyboardInterrupt)

        @bindings.add('c-d')
        def eof(event):
            if not event.current_buffer.text:
                event.app.exit(exception=EOFError)
            else:
                event.current_buffer.delete()

        history_path = Path(history_path)
        history_path.parent.mkdir(parents=True, exist_ok=True)
        self.session = PromptSession(
            multiline=False, key_bindings=bindings, history=FileHistory(str(history_path)),
            enable_history_search=True, complete_while_typing=False,
            bottom_toolbar=lambda: self.status, input=input, output=output,
        )

    def read(self, prompt='> '):
        return self.session.prompt(prompt)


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
