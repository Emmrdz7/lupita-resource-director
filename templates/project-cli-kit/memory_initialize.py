"""One local MCP initialization; never reads or copies an existing namespace."""
from __future__ import annotations
import json
import os
from pathlib import Path
import sys
from datetime import datetime, timezone

EMPTY_STATE_SHA = 'b76d04415e25f0d7ef967398404bd4e7fbf48f771b301dc2b0430792d764918c'

def unpack(result):
    if result.is_error:
        text = ' '.join(getattr(c, 'text', '') for c in result.content)
        return {'ok':False, 'category':'conflict' if 'Revision conflict' in text else 'missing' if 'Memory file does not exist' in text else 'rejected'}
    return {'ok':True, 'data':result.structured_content} if isinstance(result.structured_content, dict) else {'ok':False, 'category':'unavailable'}

async def initialize(client, namespace):
    path = f'projects/{namespace}/STATE.md'
    read_args = {'path':path, 'max_chars':1400}
    before = unpack(await client.call_tool('get_memory_fragment', read_args))
    if before.get('category') != 'missing':
        raise ValueError('New namespace already exists or cannot be proven absent')
    # The MCP rejects empty text fields. These neutral markers contain no
    # imported facts, objective, source context or business knowledge.
    args = {'project':namespace, 'objective':'_Not set._', 'status':'not started',
            'last_progress':'No project facts yet.', 'next_step':'Await current user objective.',
            'blockers':[], 'updated':datetime.now(timezone.utc).date().isoformat(),
            'expected_revision':'missing'}
    write = unpack(await client.call_tool('update_project_state', args))
    if write.get('category') == 'conflict':
        blank = unpack(await client.call_tool('get_memory_fragment', read_args))
        if blank.get('ok') is not True or blank['data'].get('path') != path or blank['data'].get('revision') != EMPTY_STATE_SHA:
            raise ValueError('Namespace collision or maintained state refused')
        args['expected_revision'] = EMPTY_STATE_SHA
        write = unpack(await client.call_tool('update_project_state', args))
    if write.get('ok') is not True or write['data'].get('project') != namespace:
        raise ValueError('Empty project initialization did not complete')
    return {'ok':True, 'namespace':namespace, 'created':True, 'initial_context':'empty',
            'method':'local MCP, absent read plus compare-and-swap', 'vault_delete_supported':False}

async def run(request):
    from mcp import Client, StdioServerParameters
    import anyio
    env = {k:os.environ[k] for k in ('SYSTEMROOT','SystemRoot','WINDIR','TEMP','TMP') if k in os.environ}
    env.update(WORK_MEMORY_VAULT=request['vault'], PYTHONUTF8='1')
    parameters = StdioServerParameters(command=request['python'], args=[request['server']],
        cwd=str(Path(request['server']).parent), env=env)
    with anyio.fail_after(10):
        async with Client(parameters) as client:
            return await initialize(client, request['namespace'])

if __name__ == '__main__':
    try:
        request=json.loads(sys.stdin.read(12000))
        import re
        if not re.fullmatch(r'cli-[a-z][a-z0-9-]{0,39}-[a-f0-9]{12}', request['namespace']) or len(request['namespace'])>64:
            raise ValueError('Invalid namespace')
        for key in ('python','server','vault'):
            if not Path(request[key]).is_absolute():
                raise ValueError('Invalid transport reference')
        import anyio
        output=anyio.run(run, request)
    except Exception:
        output={'ok':False, 'category':'empty_namespace_initialization_failed'}
    sys.stdout.write(json.dumps(output))
