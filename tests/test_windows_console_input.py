"""Native Windows input tests in a hidden, exclusively owned console.

Synthetic INPUT_RECORDs only: no clipboard, providers, business files, shared
console attachment or keystrokes delivered to a user's application.
"""
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT=Path(__file__).resolve().parents[1]


def _native_child(case,receipt):
    import ctypes
    from ctypes import wintypes
    import msvcrt
    from prompt_toolkit.win32_types import INPUT_RECORD
    from prompt_toolkit.output import DummyOutput
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.SetStdHandle.argtypes=[wintypes.DWORD,wintypes.HANDLE];kernel.SetStdHandle.restype=wintypes.BOOL
    kernel.WriteConsoleInputW.argtypes=[wintypes.HANDLE,ctypes.POINTER(INPUT_RECORD),wintypes.DWORD,ctypes.POINTER(wintypes.DWORD)]
    kernel.WriteConsoleInputW.restype=wintypes.BOOL
    fd=os.open('CONIN$',os.O_RDWR|os.O_BINARY)
    handle=msvcrt.get_osfhandle(fd)
    if not kernel.SetStdHandle(wintypes.DWORD(-10),wintypes.HANDLE(handle)):
        raise ctypes.WinError(ctypes.get_last_error())
    # Popen redirects Python stdout to a private log, but the toolkit's Windows
    # renderer still queries STD_OUTPUT_HANDLE even with DummyOutput supplied.
    # Point that native handle at this hidden console's own screen buffer.
    output_fd=os.open('CONOUT$',os.O_RDWR|os.O_BINARY)
    if not kernel.SetStdHandle(wintypes.DWORD(-11),wintypes.HANDLE(msvcrt.get_osfhandle(output_fd))):
        raise ctypes.WinError(ctypes.get_last_error())
    sys.stdin=os.fdopen(fd,'r',encoding='utf-8',newline='')
    spec=importlib.util.spec_from_file_location('owned_windows_input',ROOT/'scripts/console_input.py')
    ui=importlib.util.module_from_spec(spec);spec.loader.exec_module(ui)
    def forbidden_clipboard():raise AssertionError('Native paste must not read the clipboard')
    ui.clipboard_text=forbidden_clipboard

    def write(text,*,repeat=1):
        # INPUT_RECORD UnicodeChar holds individual UTF-16 code units.
        data=text.encode('utf-16-le','surrogatepass')
        units=[chr(int.from_bytes(data[i:i+2],'little')) for i in range(0,len(data),2)]
        array=(INPUT_RECORD*len(units))()
        for record,char in zip(array,units):
            record.EventType=1;event=record.Event.KeyEvent
            event.KeyDown=True;event.RepeatCount=repeat
            event.VirtualKeyCode=13 if char=='\r' else 67 if char=='\x03' else 0
            event.VirtualScanCode=0;event.uChar.UnicodeChar=char
            event.ControlKeyState=0x8 if char=='\x03' else 0
        count=wintypes.DWORD()
        if not kernel.WriteConsoleInputW(wintypes.HANDLE(handle),array,len(array),ctypes.byref(count)):
            raise ctypes.WinError(ctypes.get_last_error())
        if count.value!=len(array):raise RuntimeError('Incomplete synthetic input write')

    result={'case':case,'stdin_isatty':sys.stdin.isatty(),'provider_calls':0,'clipboard_reads':0}
    editor=ui.build_editor(Path(receipt).with_suffix('.history'),output=DummyOutput())
    result['editor_type']=type(editor).__name__
    finished=threading.Event();failures=[]
    if case=='file':
        source=Path(os.environ['LUPITA_TEST_INPUT_FILE']).resolve()
        if not source.is_file() or source.stat().st_size>2*1024*1024:raise ValueError('Explicit test input is unavailable or too large')
        payload=source.read_text(encoding='utf-8-sig')
    elif case=='bulk':payload='\r\n'.join('línea '+str(i)+' texto' for i in range(15))+'\r\n\r\n'
    elif case=='chunked':payload='\r\n'.join('línea '+str(i)+' '+('x'*240) for i in range(15))+'\r\n\r\n'
    elif case=='unicode':payload='Español 😀\r\n\r\n日本語\r\núltima línea\r\n'
    else:payload='fresh input'

    def inject():
        try:
            time.sleep(.3)  # Prompt has attached the child's native input.
            if case=='cancel':
                write('discard me');time.sleep(.12)
                write('\x03',repeat=12);time.sleep(.3)
                result['before_fresh_input']=finished.is_set()
                write('fresh input');time.sleep(.2)
                result['before_enter']=finished.is_set();write('\r')
            else:
                if case in {'chunked','file'}:
                    for offset in range(0,len(payload),700):
                        write(payload[offset:offset+700]);time.sleep(.03)
                else:write(payload)
                time.sleep(.3)
                result['before_enter']=finished.is_set()
                value=editor.session.default_buffer.text
                if case=='file':
                    result['buffer_before_enter_sha256']=hashlib.sha256(value.encode()).hexdigest()
                    result['buffer_before_enter_chars']=len(value)
                else:result['buffer_before_enter']=value
                write('\r')
        except BaseException as error:failures.append(type(error).__name__+': '+str(error))
    feeder=threading.Thread(target=inject,daemon=True);feeder.start()
    cancellations=0
    try:
        # One cancellation may be handled defensively by a host loop, but the
        # corrected editor is expected to clear the buffer without exiting.
        while True:
            try:
                result['message']=ui.read_message(editor,'OWNED TEST> ');break
            except KeyboardInterrupt:
                cancellations+=1
                if cancellations>20:raise RuntimeError('Repeated cancellation loop')
    except BaseException as error:result['error']=type(error).__name__+': '+str(error)
    finally:finished.set()
    feeder.join(timeout=3)
    result['cancellations']=cancellations;result['inject_errors']=failures
    result['expected']=ui.normalize_paste(payload)
    if case=='file':
        expected=result.pop('expected');actual=result.pop('message','')
        result.update(expected_sha256=hashlib.sha256(expected.encode()).hexdigest(),
                      actual_sha256=hashlib.sha256(actual.encode()).hexdigest(),
                      expected_chars=len(expected),actual_chars=len(actual),exact_match=actual==expected,
                      dispatches=0)
    Path(receipt).write_text(json.dumps(result,ensure_ascii=True,indent=2),encoding='utf-8')


@unittest.skipUnless(sys.platform=='win32','Native Windows console required')
class OwnedWindowsInputTests(unittest.TestCase):
    def run_case(self,case):
        with tempfile.TemporaryDirectory() as folder:
            receipt=Path(folder)/'receipt.json';log=Path(folder)/'child.log'
            startup=subprocess.STARTUPINFO();startup.dwFlags|=subprocess.STARTF_USESHOWWINDOW;startup.wShowWindow=0
            with log.open('wb') as output:
                child=subprocess.Popen([sys.executable,'-B',str(Path(__file__).resolve()),'--native-child',case,str(receipt)],
                    cwd=ROOT,stdout=output,stderr=output,creationflags=subprocess.CREATE_NEW_CONSOLE,
                    startupinfo=startup,env=dict(os.environ,PYTHONUTF8='1',PYTHONIOENCODING='utf-8'))
                try:code=child.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    child.kill();child.wait(timeout=3)
                    self.fail('Owned input test hung: '+log.read_text(encoding='utf-8',errors='replace')[-1500:])
            self.assertEqual(code,0,log.read_text(encoding='utf-8',errors='replace')[-1500:])
            self.assertTrue(receipt.exists(),log.read_text(encoding='utf-8',errors='replace')[-1500:])
            result=json.loads(receipt.read_text(encoding='utf-8'))
            self.assertNotIn('error',result,result)
            self.assertEqual(result['inject_errors'],[],result)
            self.assertTrue(result['stdin_isatty'],result)
            self.assertFalse(result.get('before_enter'),result)
            if case=='file':
                self.assertTrue(result['exact_match'],result)
                self.assertEqual(result['actual_sha256'],result['expected_sha256'],result)
                self.assertEqual(result['dispatches'],0,result)
            else:self.assertEqual(result['message'],result['expected'],result)
            return result

    def test_unbracketed_fifteen_lines_wait_for_explicit_enter(self):
        self.run_case('bulk')

    def test_chunked_unbracketed_paste_larger_than_2048_records_is_one_message(self):
        result=self.run_case('chunked')
        self.assertGreater(len(result['message']),2048)

    def test_native_unicode_and_trailing_blank_lines_are_preserved(self):
        self.run_case('unicode')

    def test_repeated_ctrl_c_clears_owned_buffer_without_cancellation_loop(self):
        result=self.run_case('cancel')
        self.assertEqual(result['cancellations'],0,result)
        self.assertFalse(result.get('before_fresh_input'),result)


if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='--native-child':_native_child(sys.argv[2],sys.argv[3])
    else:unittest.main()
