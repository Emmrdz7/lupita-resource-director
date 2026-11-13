"""Actual owned Windows screen rendering, not DummyOutput buffer-only checks."""
import importlib.util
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


def _render_child(case,receipt):
    import ctypes
    from ctypes import wintypes
    import msvcrt
    from prompt_toolkit.win32_types import INPUT_RECORD,CONSOLE_SCREEN_BUFFER_INFO,COORD
    kernel=ctypes.WinDLL('kernel32',use_last_error=True);user=ctypes.WinDLL('user32',use_last_error=True)
    kernel.SetStdHandle.argtypes=[wintypes.DWORD,wintypes.HANDLE];kernel.SetStdHandle.restype=wintypes.BOOL
    kernel.GetConsoleMode.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)];kernel.GetConsoleMode.restype=wintypes.BOOL
    kernel.WriteConsoleInputW.argtypes=[wintypes.HANDLE,ctypes.POINTER(INPUT_RECORD),wintypes.DWORD,ctypes.POINTER(wintypes.DWORD)]
    kernel.WriteConsoleInputW.restype=wintypes.BOOL
    kernel.GetConsoleScreenBufferInfo.argtypes=[wintypes.HANDLE,ctypes.POINTER(CONSOLE_SCREEN_BUFFER_INFO)]
    kernel.GetConsoleScreenBufferInfo.restype=wintypes.BOOL
    kernel.ReadConsoleOutputCharacterW.argtypes=[wintypes.HANDLE,wintypes.LPWSTR,wintypes.DWORD,COORD,ctypes.POINTER(wintypes.DWORD)]
    kernel.ReadConsoleOutputCharacterW.restype=wintypes.BOOL
    user.VkKeyScanW.argtypes=[wintypes.WCHAR];user.VkKeyScanW.restype=ctypes.c_short
    user.MapVirtualKeyW.argtypes=[wintypes.UINT,wintypes.UINT];user.MapVirtualKeyW.restype=wintypes.UINT
    input_fd=os.open('CONIN$',os.O_RDWR|os.O_BINARY);output_fd=os.open('CONOUT$',os.O_RDWR|os.O_BINARY)
    hin=msvcrt.get_osfhandle(input_fd);hout=msvcrt.get_osfhandle(output_fd)
    assert kernel.SetStdHandle(wintypes.DWORD(-10),wintypes.HANDLE(hin))
    assert kernel.SetStdHandle(wintypes.DWORD(-11),wintypes.HANDLE(hout))
    sys.stdin=os.fdopen(input_fd,'r',encoding='utf-8',newline='')
    sys.stdout=os.fdopen(os.dup(output_fd),'w',encoding='utf-8',newline='',buffering=1)
    source=Path(os.environ.get('LUPITA_TEST_EDITOR_SOURCE',str(ROOT/'scripts/console_input.py')))
    spec=importlib.util.spec_from_file_location('owned_render_input',source)
    ui=importlib.util.module_from_spec(spec);spec.loader.exec_module(ui)
    sys.path.insert(0,str(source.parent))
    editor=ui.build_editor(Path(receipt).with_suffix('.history'))
    if case=='footer':
        class FixtureDisplay:
            def render(self, **kwargs):
                return '\x1b[96mAGY Gemini: 5h 80%\x1b[0m\nCODEX PERSONAL: sem 70%\nJEV: DIRECTOR AI | SHADOW: 4'
        editor.display=FixtureDisplay()
    result={'case':case,'output_type':type(editor.session.app.output).__name__,
            'input_type':type(editor.session.app.input).__name__,'dispatches':0,'providers':0}

    def write(text,repeat=1):
        records=[]
        for char in text:
            vk=13 if char=='\r' else 67 if char=='\x03' else user.VkKeyScanW(char)&255
            flags=8 if char=='\x03' else 0
            if char!='\x03':
                scan=user.VkKeyScanW(char)
                if scan!=-1:
                    mods=(scan>>8)&255
                    flags=(0x10 if mods&1 else 0)|(0x8 if mods&2 else 0)|(0x2 if mods&4 else 0)
            for down in (True,False):
                record=INPUT_RECORD();record.EventType=1;event=record.Event.KeyEvent
                event.KeyDown=down;event.RepeatCount=repeat if down else 1
                event.VirtualKeyCode=vk;event.VirtualScanCode=user.MapVirtualKeyW(vk,0)
                event.ControlKeyState=flags;event.uChar.UnicodeChar=char
                records.append(record)
        array=(INPUT_RECORD*len(records))(*records);count=wintypes.DWORD()
        if not kernel.WriteConsoleInputW(wintypes.HANDLE(hin),array,len(array),ctypes.byref(count)):
            raise ctypes.WinError(ctypes.get_last_error())
        if count.value!=len(array):raise RuntimeError('Partial native write')

    def screen():
        info=CONSOLE_SCREEN_BUFFER_INFO()
        if not kernel.GetConsoleScreenBufferInfo(wintypes.HANDLE(hout),ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        length=info.dwSize.X*min(info.dwSize.Y,100)
        buffer=ctypes.create_unicode_buffer(length+1);count=wintypes.DWORD()
        if not kernel.ReadConsoleOutputCharacterW(wintypes.HANDLE(hout),buffer,length,COORD(0,0),ctypes.byref(count)):
            raise ctypes.WinError(ctypes.get_last_error())
        raw=buffer.value[:count.value]
        return '\n'.join(raw[i:i+info.dwSize.X].rstrip() for i in range(0,len(raw),info.dwSize.X)),[info.dwCursorPosition.X,info.dwCursorPosition.Y]

    done=threading.Event();errors=[]
    expected='whats happening' if case!='cancel' else 'fresh input'
    def inject():
        try:
            time.sleep(.4)
            if case=='cancel':
                write('discard this');time.sleep(.2);write('\x03',repeat=12);time.sleep(.3)
            for char in expected:
                write(char);time.sleep(.16)
            time.sleep(.3)
            result['before_enter']=done.is_set()
            result['buffer_before_enter']=editor.session.default_buffer.text
            result['buffer_cursor']=editor.session.default_buffer.cursor_position
            result['screen_before_enter'],result['screen_cursor']=screen()
            mode=wintypes.DWORD();kernel.GetConsoleMode(wintypes.HANDLE(hin),ctypes.byref(mode));result['input_mode']=mode.value
            kernel.GetConsoleMode(wintypes.HANDLE(hout),ctypes.byref(mode));result['output_mode']=mode.value
            write('\r')
        except BaseException as error:errors.append(type(error).__name__+': '+str(error))
    feeder=threading.Thread(target=inject,daemon=True);feeder.start();cancellations=0
    try:
        while True:
            try:result['message']=ui.read_message(editor,'OWNED RENDER> ');break
            except KeyboardInterrupt:
                cancellations+=1
                if cancellations>20:raise RuntimeError('Repeated cancellation loop')
    except BaseException as error:result['error']=type(error).__name__+': '+str(error)
    finally:done.set()
    feeder.join(timeout=3);result.update(cancellations=cancellations,inject_errors=errors,expected=expected)
    if case=='footer':
        with editor.working() as view:
            view.emit('WORKER ',end='')
            time.sleep(.1)
            view.emit('RESPONSE PRESERVED')
            time.sleep(.6)
            result['working_screen'],_=screen()
            with view.suspended():
                result['approval_owns_output']=view.thread is None
            view.emit('WORKER RESUMED')
        result['renderer_errors']=[str(error) for error in view.errors]
        result['renderer_stopped']=view.thread is None
    Path(receipt).write_text(json.dumps(result,indent=2),encoding='utf-8')


@unittest.skipUnless(sys.platform=='win32','Native Windows screen required')
class OwnedWindowsRenderTests(unittest.TestCase):
    def run_case(self,case):
        with tempfile.TemporaryDirectory() as folder:
            receipt=Path(folder)/'render.json';log=Path(folder)/'child.log'
            startup=subprocess.STARTUPINFO();startup.dwFlags|=subprocess.STARTF_USESHOWWINDOW;startup.wShowWindow=0
            with log.open('wb') as output:
                child=subprocess.Popen([sys.executable,'-B',str(Path(__file__).resolve()),'--render-child',case,str(receipt)],
                    cwd=ROOT,stdout=output,stderr=output,creationflags=subprocess.CREATE_NEW_CONSOLE,
                    startupinfo=startup,env=dict(os.environ,PYTHONUTF8='1',PYTHONIOENCODING='utf-8'))
                try:code=child.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    child.kill();child.wait(timeout=3)
                    self.fail('Owned renderer hung: '+log.read_text(encoding='utf-8',errors='replace')[-1800:])
            self.assertEqual(code,0,log.read_text(encoding='utf-8',errors='replace')[-1800:])
            self.assertTrue(receipt.exists(),log.read_text(encoding='utf-8',errors='replace')[-1800:])
            result=json.loads(receipt.read_text(encoding='utf-8'))
            self.assertNotEqual(result['output_type'],'DummyOutput')
            self.assertNotIn('error',result,result);self.assertEqual(result['inject_errors'],[],result)
            self.assertFalse(result['before_enter'],result)
            self.assertEqual(result['message'],result['expected'],result)
            self.assertEqual(result['buffer_before_enter'],result['expected'],result)
            self.assertEqual(result['buffer_cursor'],len(result['expected']),result)
            self.assertIn('OWNED RENDER> '+result['expected'],result['screen_before_enter'],result)
            self.assertEqual(result['cancellations'],0,result)
            return result

    def test_real_output_preserves_slow_typed_order_and_cursor(self):self.run_case('typed')
    def test_real_output_recovers_from_repeated_native_ctrl_c(self):
        result=self.run_case('cancel')
        self.assertLessEqual(result['screen_before_enter'].count('Entrada cancelada'),1,result)

    def test_pool_visible_during_edit_and_work_without_affecting_native_input(self):
        result=self.run_case('footer')
        for label in ('AGY Gemini','CODEX PERSONAL','JEV: DIRECTOR AI'):
            self.assertIn(label,result['screen_before_enter'],result)
            self.assertIn(label,result['working_screen'],result)
        self.assertIn('WORKER RESPONSE PRESERVED',result['working_screen'],result)
        self.assertTrue(result['approval_owns_output'],result)
        self.assertTrue(result['renderer_stopped'],result)
        self.assertEqual(result['renderer_errors'],[],result)


if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='--render-child':_render_child(sys.argv[2],sys.argv[3])
    else:unittest.main()
