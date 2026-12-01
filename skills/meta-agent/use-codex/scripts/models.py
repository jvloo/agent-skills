"""Model resolution, same-tier fallback and CLI version checks. Standard library only.

Pure helpers except `list_available` (reads a local catalog file) and `cli_version_status`
(runs local version commands). Nothing here makes a model call.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import time

CODEX_TIERS = ('astra', 'sol', 'terra', 'luna')
CLAUDE_TIERS = ('fable', 'opus', 'sonnet', 'haiku')
EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
PACKAGES = {'codex': '@openai/codex', 'claude': '@anthropic-ai/claude-code'}
CACHE_MAX_AGE_SECONDS = 24 * 3600
CODEX_ID = re.compile(r'^gpt-(\d+(?:\.\d+)*)-(' + '|'.join(CODEX_TIERS) + r')$')
CLAUDE_ID = re.compile(r'^claude-(' + '|'.join(CLAUDE_TIERS) + r')-(\d+(?:-\d{1,2})*)(?:-(\d{8}))?$')
ACCESS_PATTERNS = {
    'codex': (r'model_not_found', r'model_not_in_accessible_catalog',
              r'model\b[^.\n]{0,120}\bis not supported', r'model\b[^.\n]{0,120}\bdoes not exist'),
    'claude': (r'not_found_error[^\n]{0,200}model', r'model[^\n]{0,200}not_found_error',
               r'issue with the selected model', r'invalid model', r'model[^.\n]{0,120}\bnot found',
               r'model[^.\n]{0,120}may not exist', r'model[^.\n]{0,120}\bnot available'),
}


def parse(model, provider):
    """Return family/tier/version; `routable` is False for IDs outside the tier scheme."""
    result = {'id': model, 'provider': provider, 'tier': None, 'version': None,
              'alias': False, 'routable': False}
    if not isinstance(model, str):
        return result
    if provider == 'codex':
        match = CODEX_ID.match(model)
        if match:
            result.update(tier=match.group(2), routable=True,
                          version=tuple(int(part) for part in match.group(1).split('.')))
    elif provider == 'claude':
        if model in CLAUDE_TIERS:
            result.update(tier=model, alias=True, routable=True)
        else:
            match = CLAUDE_ID.match(model)
            if match:
                version = tuple(int(part) for part in match.group(2).split('-'))
                result.update(tier=match.group(1), routable=True,
                              version=version + ((int(match.group(3)),) if match.group(3) else ()))
    else:
        raise ValueError('unknown provider')
    return result


def _key(version):
    parts = list(version or ())
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def codex_cache_path():
    return Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'models_cache.json'


def list_available(provider, cache_path=None, supplied=None, max_age=CACHE_MAX_AGE_SECONDS, now=None):
    """Return {'models', 'source', 'stale', 'age_seconds'}; never raises for a missing catalog.

    Codex reads the CLI's account model cache. Claude has no local catalog, so it uses the
    aliases plus any supplied list. An empty Codex list means the catalog is unknown.
    """
    supplied = [item for item in (supplied or []) if isinstance(item, str) and item]
    if provider == 'claude':
        return {'models': list(dict.fromkeys(supplied + list(CLAUDE_TIERS))),
                'source': 'aliases' + ('+supplied' if supplied else ''), 'stale': False, 'age_seconds': None}
    path = Path(cache_path) if cache_path else codex_cache_path()
    report = {'models': list(supplied), 'source': 'supplied' if supplied else None,
              'stale': None, 'age_seconds': None}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        age = (time.time() if now is None else now) - path.stat().st_mtime
    except (OSError, UnicodeError, ValueError):
        return report
    entries = data.get('models') if isinstance(data, dict) else data
    models = []
    efforts = {}
    for entry in entries if isinstance(entries, list) else []:
        slug = entry.get('slug') or entry.get('id') if isinstance(entry, dict) else entry
        if isinstance(slug, str) and slug:
            models.append(slug)
            levels = entry.get('supported_reasoning_levels') if isinstance(entry, dict) else None
            if isinstance(levels, list):
                efforts[slug] = [level.get('effort') if isinstance(level, dict) else level
                                 for level in levels if isinstance(level, (str, dict))]
    report.update(models=list(dict.fromkeys(supplied + models)), source='models_cache',
                  stale=age > max_age, age_seconds=round(age))
    if efforts:
        report['efforts'] = efforts
    return report


def resolve(spec, available, provider):
    """Resolve `auto:<tier>` to the newest available version; return an exact ID unchanged."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError('model is required')
    if not spec.startswith('auto:'):
        return spec
    tier = spec[5:]
    if tier not in (CODEX_TIERS if provider == 'codex' else CLAUDE_TIERS):
        raise ValueError('unknown tier for ' + provider + ': ' + tier)
    candidates = [parse(model, provider) for model in available]
    versioned = sorted((item for item in candidates if item['tier'] == tier and not item['alias']),
                       key=lambda item: _key(item['version']), reverse=True)
    if versioned:
        return versioned[0]['id']
    if tier in available and provider == 'claude':
        return tier
    raise ValueError('no available ' + provider + ' model in tier ' + tier)


def fallback_chain(model, available, provider):
    """Older versions in the same tier, newest first. Never another tier or an alias."""
    current = parse(model, provider)
    if not current['routable'] or current['alias']:
        return []
    older = [item for item in (parse(other, provider) for other in dict.fromkeys(available))
             if item['tier'] == current['tier'] and not item['alias']
             and _key(item['version']) < _key(current['version'])]
    return [item['id'] for item in sorted(older, key=lambda item: _key(item['version']), reverse=True)]


def _texts(value):
    if isinstance(value, str):
        yield value
        try:
            nested = json.loads(value)
        except ValueError:
            return
        if not isinstance(nested, str):
            yield from _texts(nested)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def is_model_access_error(event_or_text, provider):
    """True only for unknown/inaccessible model errors, not for other task or turn failures."""
    if isinstance(event_or_text, dict):
        kind = event_or_text.get('type')
        failed = (kind in ('error', 'turn.failed') if provider == 'codex' else
                  kind == 'error' or kind == 'result' and (event_or_text.get('is_error') is True
                                                          or str(event_or_text.get('subtype', '')).startswith('error')))
        if not failed:
            return False
    text = '\n'.join(_texts(event_or_text)).lower()
    return any(re.search(pattern, text) for pattern in ACCESS_PATTERNS[provider])


def step_down_effort(requested, supported):
    """Return (effort, change). Change is None when unchanged; never drops a level silently."""
    if not requested or not supported or requested in supported:
        return requested, None
    known = [level for level in EFFORTS if level in supported]
    if requested not in EFFORTS or not known:
        return requested, None
    rank = EFFORTS.index(requested)
    lower = [level for level in known if EFFORTS.index(level) < rank]
    chosen = lower[-1] if lower else known[0]
    return chosen, {'from': requested, 'to': chosen, 'reason': 'effort not supported by the model'}


def _version(text):
    match = re.search(r'(\d+)\.(\d+)\.(\d+)', text or '')
    return tuple(int(part) for part in match.groups()) if match else None


def cli_version_status(provider, cli, npm='npm', timeout=15):
    """Compare installed and published CLI versions. Failures report unknown, never raise."""
    report = {'package': PACKAGES[provider], 'installed': None, 'latest': None, 'cli_outdated': None}

    def call(argv):
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout if result.returncode == 0 else None

    installed = _version(call([cli, '--version']))
    latest = _version(call([npm, 'view', PACKAGES[provider], 'version'])) if npm else None
    report['installed'] = '.'.join(map(str, installed)) if installed else None
    report['latest'] = '.'.join(map(str, latest)) if latest else None
    if installed and latest:
        report['cli_outdated'] = installed < latest
    return report


def upgrade_cli(provider, npm='npm', timeout=300):
    """Opt-in global upgrade. Call only before a worker starts, never while one runs."""
    try:
        result = subprocess.run([npm, 'install', '-g', PACKAGES[provider] + '@latest'],
                                capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        return {'attempted': True, 'succeeded': False, 'reason': type(error).__name__}
    return {'attempted': True, 'succeeded': result.returncode == 0,
            'reason': None if result.returncode == 0 else 'npm exited with ' + str(result.returncode)}
