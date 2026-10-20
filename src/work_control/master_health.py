"""Evidence-based Master diagnostics; optional transport/memory reads cost no model turns."""
from pathlib import Path
from datetime import datetime, timezone
from .config import control_root, load_launch
from .master_bridge_health import bridge_health
from .master_memory import MasterMemory
from .master_telemetry import record


def health(workspace: Path, shared: Path, *, probe: bool = False) -> dict:
    from . import jev_director
    from .jev_router import load_config
    result = {'schema': 1, 'checked_at': datetime.now(timezone.utc).isoformat(),
              'project': 'lupita', 'model_turns': 0, 'replication_ready': False}
    cfg = load_config()
    result['director'] = {'authority': cfg.get('mode'), 'configured': jev_director.enabled('lupita'),
                          'shadow': 'observer_only', 'automatic_takeover': False,
                          'learning': 'journal_and_comparison_not_trained_model'}
    result['journal'] = jev_director.summary()
    launch = load_launch()
    result['execution'] = {'sandbox': 'workspace-write',
        'network_configured': launch.get('master_codex_network_access') is True,
        'network_live_verified': False,
        'note': 'Configuration is not proof of a successful worker network request.'}
    memory = MasterMemory(control_root())
    result['obsidian'] = {'configured': memory.configured, 'checked': probe, 'available': None}
    if probe:
        read = memory.retrieve()
        result['obsidian'].update(available=read.get('available') is True, category=read.get('category'))
    result['bridges'] = bridge_health(workspace, shared, probe_transport=probe)
    result['acceptance'] = 'pending_independent_end_to_end_checks'
    record('master', 'health_checked', status='checked', confirmed=False)
    return result


def render_health(workspace: Path, shared: Path, *, probe: bool = False) -> dict:
    import json
    result = health(workspace, shared, probe=probe)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print('El diagnostico distingue configuracion de pruebas reales; no declara 100% por tener conexiones registradas.')
    return result
