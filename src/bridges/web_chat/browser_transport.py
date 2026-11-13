"""Use the installed desktop CUA descriptor intact in a scoped courier.

No browser connection is made here. The official import shim and inherited
access controls remain in place; this is configuration discovery, not a bypass.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname


class TransportError(ValueError):
    pass


def regular(path: Path) -> Path:
    for item in (path, *path.parents):
        if item.exists() and (item.is_symlink() or getattr(item.lstat(), 'st_file_attributes', 0) & 0x400):
            raise TransportError('El transporte no admite enlaces ni junctions')
    return path


def _local_file(value: str) -> Path:
    parsed = urlparse(value)
    if parsed.scheme == 'file':
        if parsed.netloc not in ('', 'localhost') or parsed.query or parsed.fragment:
            raise TransportError('El import oficial debe ser un archivo local')
        return regular(Path(url2pathname(unquote(parsed.path))))
    return regular(Path(value))


def desktop_cua_overrides(plugin_root: Path | None = None) -> list[str]:
    root = plugin_root or Path.home()/'.codex/plugins/cache/openai-bundled/unified-computer-use'
    candidates = list(regular(root).glob('*/.mcp.json'))
    if not candidates:
        raise TransportError('No está disponible el transporte CUA instalado del escritorio')
    descriptor = regular(max(candidates, key=lambda p: p.stat().st_mtime_ns))
    if descriptor.stat().st_size > 262144:
        raise TransportError('Descriptor CUA demasiado grande')
    spec = json.loads(descriptor.read_text(encoding='utf-8-sig'))
    server = spec.get('mcpServers', {}).get('cua_repl')
    if not isinstance(server, dict) or server.get('enabled') is not True:
        raise TransportError('El transporte CUA del escritorio no está habilitado')
    command, args = server.get('command'), server.get('args')
    if not isinstance(command, str) or not regular(Path(command)).is_file() or not isinstance(args, list):
        raise TransportError('El ejecutable CUA instalado no está disponible')
    # Older descriptors had the entrypoint only. Current descriptors add the
    # official Node --import shim. Never strip or rewrite that shim.
    files = args if len(args) == 1 else args[1:] if len(args) == 3 and args[0] == '--import' else []
    if not files or not all(isinstance(v, str) and _local_file(v).is_file() for v in files):
        raise TransportError('Los argumentos oficiales CUA no son archivos locales válidos')
    values = {key: server[key] for key in ('command', 'args', 'enabled', 'enabled_tools',
        'startup_timeout_sec', 'env_vars', 'omit_tools_from') if key in server}
    limit = server.get('tools', {}).get('js', {}).get('output_token_limit')
    if limit is not None:
        if type(limit) is not int or not 1000 <= limit <= 100000:
            raise TransportError('Límite de salida CUA inválido')
        values['tools.js.output_token_limit'] = limit
    env = server.get('env', {})
    if not isinstance(env, dict):
        raise TransportError('Entorno CUA inválido')
    for key, value in env.items():
        if (not isinstance(value, str) or not re.fullmatch(
            r'(?:NODE_REPL_[A-Z_]+|SKY_CUA_[A-Z_]+|BROWSER_USE_[A-Z_]+|CUA_REPL_[A-Z_]+|CODEX_HOME|CODEX_CLI_PATH)', key)):
            raise TransportError('El entorno CUA contiene un campo no reconocido')
        values['env.'+key] = value
    # The Bridge has no native-app task. Restrict the child's tool surface to
    # browsers, avoiding unrelated app inventory and instructions. This grants
    # no browser permission and retains every installed access-control field.
    values['env.CUA_REPL_ENABLED_SURFACES'] = 'browser'
    return [item for key, value in values.items() for item in
        ('-c', 'mcp_servers.cua_repl.'+key+'='+json.dumps(value, ensure_ascii=False))]


AUTH_OVERRIDES = {'OPENAI_API_KEY','CODEX_API_KEY','OPENAI_ACCESS_TOKEN','OPENAI_AUTH_TOKEN',
    'CODEX_AUTH_TOKEN','CODEX_ACCESS_TOKEN','CHATGPT_ACCESS_TOKEN','OPENAI_BASE_URL',
    'OPENAI_ORG_ID','OPENAI_PROJECT_ID','CODEX_CHATGPT_AUTH_TOKEN','CODEX_AUTH_MODE','CODEX_EXTERNAL_AUTH'}


def courier_environment(config: dict, base: dict | None = None) -> dict:
    env = dict(os.environ if base is None else base)
    home = config.get('courier_account_home')
    if not isinstance(home, str) or not Path(home).is_absolute():
        raise TransportError('Falta el home explícito de Codex Personal para el mensajero')
    path = regular(Path(home))
    if not path.is_dir() or not (path/'config.toml').is_file():
        raise TransportError('El home seleccionado del mensajero no está configurado')
    if any(value and (key in {'OPENAI_IDENTITY_TOKEN_FILE','OPENAI_FEDERATION_RULE_ID'}
            or key.startswith('OPENAI_WORKLOAD_IDENTITY_')) for key,value in env.items()):
        raise TransportError('Identidad de carga administrada incompatible con el home explícito')
    for key in list(env):
        if key in AUTH_OVERRIDES or key.startswith('CODEX_EXTERNAL_AUTH_'):
            env.pop(key)
    env['CODEX_HOME'] = str(path)
    return env
