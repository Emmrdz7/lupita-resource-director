"""Stateless code templates. Identity comes only from a sealed descriptor."""

ENTRY = r'''"""One project; shared owner resource budgets, no global controller fallback."""
from __future__ import annotations
import os
from pathlib import Path
import sys

def main():
    source = Path(__file__).resolve().parent / 'src'
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(source))
    from work_control import config
    descriptor = config.project_descriptor()
    project = descriptor['id']
    os.environ['AI_CONTROL_ROOT'] = descriptor['control_root_ref']
    os.environ['AI_CONTROL_PROJECT_CONFIG_DIR'] = descriptor['config_dir']
    os.environ['AI_CONTROL_SOURCE_ROOT'] = str(source)
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    config.PROJECT_ALIASES = {project: project}
    from work_control.cli import _build_parser, _normalize_args, main as cli_main
    arguments = sys.argv[1:]
    # Global output flag is accepted before or after the subcommand.
    if '--json' in arguments:
        arguments = ['--json'] + [item for item in arguments if item != '--json']
    try:
        config.config_dir()
        config.load_projects()
        args = _build_parser().parse_args(_normalize_args(arguments))
        if args.command.startswith('browser-') and not config.load_launch().get('browser_enabled', False):
            raise config.ConfigError('Browser is UNBOUND; assign and verify this project profile separately')
        selected = getattr(args, 'project', None)
        if selected:
            config.normalize_project(selected)
        elif args.command not in {'usage-show', 'resource-status'}:
            raise config.ConfigError('This command requires the private project ID')
    except config.ConfigError as error:
        print(str(error), file=sys.stderr)
        return 2
    return cli_main(arguments)

if __name__ == '__main__':
    raise SystemExit(main())
'''

LAUNCHER = r'''"""Start this new project's own AGY session; never borrow a saved conversation."""
from pathlib import Path
import os
import sys

def main():
    release = Path(__file__).resolve().parent
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(release / 'src'))
    from work_control.config import project_descriptor, load_projects
    descriptor = project_descriptor()
    load_projects()
    root = Path(descriptor['root'])
    if not root.is_dir():
        raise RuntimeError('Private project root does not exist')
    os.environ['AI_CONTROL_ROOT'] = descriptor['control_root_ref']
    os.environ['AI_CONTROL_PROJECT_CONFIG_DIR'] = descriptor['config_dir']
    os.environ['AI_CONTROL_FRONT_DOOR'] = '1'
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    runtime = release / 'chat/session-runtime'
    sys.path.insert(0, str(runtime))
    import remote_registry
    import session_launcher
    remote_registry.PROJECTS = frozenset({descriptor['id']})
    session_launcher.ROOTS = {descriptor['id']: root}
    private = Path(descriptor['integration_contract']['session_registry_root'])
    allowed = {Path(descriptor['control_root_ref']) / 'projects' / descriptor['id']}
    if descriptor['id'] == 'rpminc':
        allowed.add(Path(descriptor['control_root_ref']))
    if private not in allowed:
        raise RuntimeError('Private session registry binding is invalid')
    # The first session has no local registry. Subsequent starts can resume only
    # this private registry; session_launcher verifies conversation/root identity.
    sys.argv = [str(release / 'project_launcher.py'), '--project', descriptor['id'],
                '--control-root', str(private)] + sys.argv[1:]
    return session_launcher.main()

if __name__ == '__main__':
    raise SystemExit(main())
'''

STATUSLINE = '"""Read-only scoped footer. Redraw never calls a provider or changes accounting."""\nfrom __future__ import annotations\nimport importlib.util\nimport json\nimport os\nfrom pathlib import Path\nimport sys\n\ndef read(path):\n    try:\n        value = json.loads(Path(path).read_text(encoding=\'utf-8-sig\'))\n        return value if isinstance(value, dict) else {}\n    except (OSError, ValueError):\n        return {}\n\ndef observe_remote(remote, project, control):\n    """Load the generated own observer from pinned bytes only."""\n    import hashlib\n    import re\n    import types\n    try:\n        source=Path(__file__).with_name(\'remote_observer.py\').absolute()\n        if source.resolve()!=source or source.stat().st_size>131072:\n            raise ValueError(\'redirected_or_oversized_observer\')\n        for parent in (source,*source.parents):\n            if parent.is_symlink() or getattr(parent,\'is_junction\',lambda:False)():\n                raise ValueError(\'redirected_observer\')\n        raw=source.read_bytes()\n        if hashlib.sha256(raw).hexdigest()!=__GENERATED_OBSERVER_SHA256__:\n            raise ValueError(\'own_observer_drift\')\n        module=types.ModuleType(\'generated_own_remote_observer\')\n        module.__file__=str(source)\n        exec(compile(raw,str(source),\'exec\'),module.__dict__)\n        return module.observe_remote(remote,project,control)\n    except Exception:\n        result=dict(remote) if isinstance(remote,dict) else {}\n        rows=result.get(\'sessions\',{})\n        rows=dict(rows) if isinstance(rows,dict) else {}\n        row=rows.get(project,{})\n        row=dict(row) if isinstance(row,dict) else {}\n        url=row.get(\'url\',\'\')\n        if not isinstance(url,str) or not re.fullmatch(r\'https://antigravity\\.google\\.com/r/[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}-v2\',url):\n            url=\'\'\n        rows[project]={**row,\'enabled\':False,\'connection_status\':\'unknown\',\'url\':url}\n        result[\'sessions\']=rows\n        return result\n\n\ndef main():\n    release = Path(__file__).resolve().parent.parent\n    sys.dont_write_bytecode = True\n    sys.path.insert(0, str(release/\'src\'))\n    from work_control.config import project_descriptor\n    descriptor = project_descriptor()\n    shared = Path(descriptor[\'control_root_ref\'])\n    private = shared/\'projects\'/descriptor[\'id\']\n    try:\n        payload = json.load(sys.stdin)\n        if not isinstance(payload, dict):\n            raise ValueError(\'invalid payload\')\n    except (ValueError, TypeError):\n        payload = {}\n    workspace = payload.get(\'workspace\', {})\n    if not isinstance(workspace, dict):\n        workspace = {}\n    claimed = workspace.get(\'project_dir\') or workspace.get(\'current_dir\') or payload.get(\'cwd\')\n    expected = Path(descriptor[\'root\']).resolve()\n    if not isinstance(claimed, str) or Path(claimed).resolve() != expected:\n        print(\'OBSIDIAN: SIN RUTA | REMOTE CONTROL STATUS: UNKNOWN | URL:n/a\')\n        return 0\n    sys.path.insert(0, str(shared/\'statusline\'))\n    sys.path.insert(0, str(release/\'statusline\'))\n    import usage_status as formatter\n    from footer_cache_refresh import schedule\n    schedule(shared)  # Detached metadata refresh; never wait on provider from redraw.\n    from private_memory_status import obsidian_text\n    remote = observe_remote(read(private/\'runtime/remote-control.json\'), descriptor[\'id\'], private)\n    jev_cfg = read(private/\'config/jev.json\') or read(shared/\'config/jev.json\')\n    mode = str(jev_cfg.get(\'mode\', \'unknown\')).upper() if jev_cfg.get(\'enabled\') is True else \'OFF\'\n    from work_control.jev_telemetry import summary\n    from private_jev_status import render_scoped_footer\n    try:\n        local_usage = summary(shared, descriptor[\'id\'])\n    except Exception:\n        local_usage = {}\n    from work_control.jev_director import summary as director_summary\n    try:\n        director_state = director_summary(private)\n    except Exception:\n        director_state = {}\n    output = render_scoped_footer(formatter, descriptor[\'id\'], local_usage, payload, read(shared/\'config/usage.json\'),\n        read(shared/\'runtime/resource-windows.json\'), remote,\n        formatter.bridge_snapshot(shared/\'web-chat-bridge\'), jev=\'JEV: \'+mode,\n        obsidian=obsidian_text(private, descriptor[\'id\']),\n        jev_usage=read(shared/\'runtime/jev-usage.json\'), jev_local_usage=local_usage,\n        director_config=read(private/\'config/jev-director.json\'), director_summary=director_state)\n    print(output)\n    return 0\n\nif __name__ == \'__main__\':\n    raise SystemExit(main())\n'

WRAPPER = r'''#Requires -Version 5.1
[CmdletBinding()]
param([Parameter(ValueFromRemainingArguments=$true)][string[]]$ControllerArgs)
$ErrorActionPreference = 'Stop'
function Get-ReleaseHash([string]$Path) {
  $digest = [System.Security.Cryptography.SHA256]::Create()
  $stream = [System.IO.File]::OpenRead($Path)
  try { return ([BitConverter]::ToString($digest.ComputeHash($stream))).Replace('-','').ToLowerInvariant() }
  finally { $stream.Dispose(); $digest.Dispose() }
}
$release = @@RELEASE@@
$manifestPath = Join-Path $release 'release-manifest.json'
$expectedManifest = @@MANIFEST@@
if ((Get-ReleaseHash $manifestPath) -ne $expectedManifest) { throw 'Private release seal mismatch.' }
$manifest = Get-Content -LiteralPath $manifestPath -Encoding UTF8 -Raw | ConvertFrom-Json
foreach ($record in $manifest.files) {
  $target = [IO.Path]::GetFullPath((Join-Path $release $record.path))
  if (-not $target.StartsWith($release + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Out of scope release path.' }
  $cursor = $target
  while ($cursor -and $cursor -ne [IO.Path]::GetPathRoot($cursor)) {
    if ((Get-Item -LiteralPath $cursor -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Linked private release refused.' }
  $cursor = [IO.Path]::GetDirectoryName($cursor)
  }
  if ((Get-ReleaseHash $target) -ne $record.sha256) { throw 'Private release file mismatch.' }
}
& (Get-Command python -ErrorAction Stop).Source -B (Join-Path $release @@ENTRY@@) @ControllerArgs
exit $LASTEXITCODE
'''

REMOTE_OBSERVER = '"""Read-only own-project session observation for an already-running statusline.\n\nOnly the registered own PID and its unique owned native log are inspected.\nNo registry, quota, provider, browser, process or project state is modified.\n"""\nfrom __future__ import annotations\n\nfrom datetime import datetime, timezone\nimport hashlib\nimport os\nfrom pathlib import Path\nimport re\nimport sys\nimport types\n\nsys.dont_write_bytecode = True\nPROJECT = __PROJECT__\nWORKSPACE = __WORKSPACE__\nCONTROL = Path(__CONTROL__)\nPARSER_SOURCE = Path(__PARSER_SOURCE__)\nPARSER_SHA256 = __PARSER_SHA256__\nUUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"\nURL_RE = re.compile(r"https://antigravity\\.google\\.com/r/" + UUID + r"-v2\\Z")\nLOG_RE = re.compile(r"([0-9]{8}T[0-9]{6})-([0-9a-f]{32})\\.log\\Z")\nMAX_LOG_BYTES = 8 * 1024 * 1024\n\n\ndef plain(path: Path, boundary: Path) -> Path:\n    path, boundary = Path(path).absolute(), Path(boundary).absolute()\n    if not path.is_relative_to(boundary) or path.resolve() != path:\n        raise ValueError("outside_or_redirected_log")\n    for part in (path, *path.parents):\n        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():\n            raise ValueError("redirected_log")\n    return path\n\n\ndef process_alive(pid: int, started: datetime) -> bool | None:\n    """Query one registered Windows PID, checking creation time against reuse."""\n    if os.name != "nt":\n        return None\n    import ctypes\n    from ctypes import wintypes\n    kernel = ctypes.WinDLL("kernel32", use_last_error=True)\n    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)\n    kernel.OpenProcess.restype = wintypes.HANDLE\n    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))\n    kernel.GetExitCodeProcess.restype = wintypes.BOOL\n    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4\n    kernel.GetProcessTimes.restype = wintypes.BOOL\n    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)\n    kernel.CloseHandle.restype = wintypes.BOOL\n    handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION only.\n    if not handle:\n        return False if ctypes.get_last_error() == 87 else None\n    try:\n        code = wintypes.DWORD()\n        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):\n            return None\n        if code.value != 259:  # STILL_ACTIVE\n            return False\n        creation, exit_time, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))\n        if not kernel.GetProcessTimes(handle, *(ctypes.byref(x) for x in (creation, exit_time, kernel_time, user_time))):\n            return None\n        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime\n        epoch = ticks / 10_000_000 - 11_644_473_600\n        return abs(epoch - started.timestamp()) <= 30\n    finally:\n        kernel.CloseHandle(handle)\n\n\ndef monitor_factory(control: Path):\n    """Load the installed private parser; do not call any registry writer."""\n    if Path(control) != CONTROL:\n        raise ValueError("unapproved_control_root")\n    source = plain(PARSER_SOURCE, CONTROL)\n    if source.stat().st_size > 128 * 1024:\n        raise ValueError("bounded_parser")\n    raw = source.read_bytes()\n    if hashlib.sha256(raw).hexdigest() != PARSER_SHA256:\n        raise ValueError("private_parser_drift")\n    # Compile the verified bytes, preventing a second mutable read by a loader.\n    module = types.ModuleType("own_readonly_connection_parser")\n    module.__file__ = str(source)\n    exec(compile(raw, str(source), "exec"), module.__dict__)\n    return module.ConnectionMonitor\n\n\ndef observe_row(record: object, control: Path, *, make_monitor=None,\n                alive=process_alive, max_bytes=MAX_LOG_BYTES) -> dict:\n    row = dict(record) if isinstance(record, dict) else {}\n    saved_url = row.get("url", "")\n    saved_url = saved_url if isinstance(saved_url, str) and URL_RE.fullmatch(saved_url) else ""\n    result = {**row, "enabled": False, "url": saved_url, "connection_status": "unknown"}\n    try:\n        if Path(control) != CONTROL:\n            raise ValueError("unapproved_control_root")\n        pid = row.get("pid")\n        conversation = row.get("conversation_id")\n        token = row.get("session_token")\n        if type(pid) is not int or pid <= 0 or pid > 0xFFFFFFFF:\n            raise ValueError("invalid_pid")\n        if not isinstance(conversation, str) or not re.fullmatch(UUID, conversation):\n            raise ValueError("invalid_conversation")\n        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}|" + UUID, token):\n            raise ValueError("invalid_token")\n        started = datetime.fromisoformat(row.get("started_utc", ""))\n        if started.tzinfo is None:\n            raise ValueError("invalid_start_time")\n        directory = CONTROL / "runtime/remote-sessions" / PROJECT\n        value = row.get("log_file")\n        if not isinstance(value, str):\n            raise ValueError("invalid_log")\n        path = plain(Path(value), directory)\n        name = LOG_RE.fullmatch(path.name)\n        if (path.parent != directory or name is None\n                or name.group(2) != token.replace("-", "")\n                ):\n            raise ValueError("unowned_log")\n        stamped = datetime.strptime(name.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)\n        if not 0 <= (started.astimezone(timezone.utc)-stamped).total_seconds() <= 60:\n            raise ValueError("unowned_log_time")\n        if path.stat().st_size > max_bytes:\n            raise ValueError("log_exceeds_read_budget")\n        live = alive(pid, started)\n        if live is False or row.get("connection_status") == "stopped":\n            result["connection_status"] = "disconnected"\n            result["process_status"] = "stopped"\n            return result\n        if live is not True:\n            raise ValueError("process_liveness_unverified")\n        factory = make_monitor if make_monitor is not None else monitor_factory(control)\n        monitor = factory(pid, WORKSPACE, conversation)\n        polls = max(1, (max_bytes + monitor.MAX_POLL_BYTES - 1) // monitor.MAX_POLL_BYTES)\n        state = {"enabled": False, "connection_status": "unknown", "url": ""}\n        for _ in range(polls):\n            state = monitor.poll(path)\n            if monitor.offset == path.stat().st_size:\n                break\n        else:\n            raise ValueError("log_exceeds_read_budget")\n        if monitor.conversations != {conversation}:\n            raise ValueError("native_conversation_unverified")\n        url = state.get("url", "")\n        result.update(enabled=state.get("enabled") is True,\n                      connection_status=state.get("connection_status", "unknown"),\n                      url=url if isinstance(url, str) and URL_RE.fullmatch(url) else saved_url)\n        return result\n    except Exception:\n        return result\n\n\ndef observe_remote(remote: object, project: str | None, control: Path, **options) -> dict:\n    """Return an overlay for rendering; peers and the source are left untouched."""\n    result = dict(remote) if isinstance(remote, dict) else {}\n    if project != PROJECT:\n        return result\n    rows = result.get("sessions", {})\n    rows = dict(rows) if isinstance(rows, dict) else {}\n    rows[PROJECT] = observe_row(rows.get(PROJECT), Path(control), **options)\n    result["sessions"] = rows\n    return result\n'

def generated_remote_observer(project, workspace, private, release, parser_sha256):
    """Specialize literals for one validated sealed release; no environment reads."""
    substitutions={'__PROJECT__':project,'__WORKSPACE__':str(workspace),'__CONTROL__':str(private),
        '__PARSER_SOURCE__':str(release/'chat/session-runtime/remote_registry.py'),
        '__PARSER_SHA256__':parser_sha256}
    body=REMOTE_OBSERVER
    for token,value in substitutions.items():
        body=body.replace(token,repr(value))
    return body

