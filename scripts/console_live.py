"""Presentation only: one output owner while the synchronous worker runs.

Never consumes keyboard input, dispatches work, or polls a provider. The main
thread retains Ctrl+C and pauses this view before using the existing editor for
an approval. Output is drained before returning ownership to that editor.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import queue
import threading


class WorkView:
    def __init__(self, output, footer):
        self.output, self.footer = output, footer
        self.messages = queue.Queue()
        self.thread = None
        self.errors = []
        self.pending_output = ''
        self.partial_display = ''

    def emit(self, *values, sep=' ', end='\n', flush=False):
        self.messages.put(sep.join(str(value) for value in values) + end)

    def start(self):
        self.stopping = threading.Event()
        self.ready = threading.Event()
        self.errors = []
        self.thread = threading.Thread(target=self._run, name='lupita-console-display', daemon=True)
        self.thread.start()
        if not self.ready.wait(5):
            self.stop()
            raise RuntimeError('La presentación de la terminal no respondió; no se inició trabajo.')
        if self.errors:
            self.stop()
            raise RuntimeError('No se pudo dibujar el panel de la terminal') from self.errors[0]
        return self

    def _run(self):
        from prompt_toolkit import Application
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.application.run_in_terminal import run_in_terminal
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.layout import HSplit, Layout, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import Dimension
        try:
            # An owned, unwritten pipe remains open but never reads user keys.
            with create_pipe_input() as idle_input, create_app_session(input=idle_input, output=self.output):
                app = Application(
                    layout=Layout(HSplit([
                        Window(FormattedTextControl(lambda: self.partial_display),
                               wrap_lines=True, height=Dimension(min=0,max=5), dont_extend_height=True),
                        Window(FormattedTextControl(self.footer), wrap_lines=False,
                               style='bg:#101722 fg:#e6edf3'),
                    ])),
                    output=self.output, input=idle_input, full_screen=False,
                    refresh_interval=.25, erase_when_done=True,
                    after_render=lambda _: self.ready.set(),
                )

                async def drain():
                    try:
                        while True:
                            chunks = []
                            while True:
                                try: chunks.append(self.messages.get_nowait())
                                except queue.Empty: break
                            if chunks:
                                self.pending_output += ''.join(chunks)
                            ending = self.pending_output.rfind('\n') + 1
                            finishing = self.stopping.is_set() and self.messages.empty()
                            if ending or (finishing and self.pending_output):
                                text = self.pending_output[:ending] if ending else self.pending_output + '\n'
                                remainder = self.pending_output[ending:] if ending else ''
                                self.partial_display = remainder
                                def write():
                                    self.output.write(text)
                                    self.output.flush()
                                await run_in_terminal(write)
                                self.pending_output = remainder
                            else:
                                self.partial_display = self.pending_output
                            app.invalidate()
                            if finishing and not self.pending_output:
                                app.exit()
                                return
                            await asyncio.sleep(.04)
                    except Exception as error:
                        self.errors.append(error)
                        if not app.is_done: app.exit()

                app.run(pre_run=lambda: app.create_background_task(drain()), handle_sigint=False,
                        set_exception_handler=False)
        except BaseException as error:
            self.errors.append(error)
            self.ready.set()

    def stop(self):
        if self.thread is None: return
        self.stopping.set()
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            raise RuntimeError('El panel no liberó la terminal; no se abrirá otro editor.')
        self.thread = None
        if self.errors:
            # Preserve any unprinted answer if rendering failed.
            chunks = [self.pending_output]
            while not self.messages.empty(): chunks.append(self.messages.get_nowait())
            self.pending_output = ''.join(chunks)
            try:
                self.output.write(self.pending_output + ('\n' if self.pending_output and not self.pending_output.endswith('\n') else ''))
                self.output.flush()
                self.pending_output = ''
            except Exception as error:
                self.errors.append(error)

    @contextmanager
    def suspended(self):
        self.stop()
        try: yield
        finally: self.start()

    def __enter__(self): return self.start()

    def __exit__(self, *error): self.stop()
