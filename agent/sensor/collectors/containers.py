"""Docker container state — running and stopped, with restart counts.

Containers are off-books everywhere else: the twin watches Proxmox guests, and
systemd sees only the docker daemon, so a container that stopped days ago leaves
no trace anyone can query. Stopped containers are reported too — "when did it
stop" is the usual question, and only a stopped row can answer it.
"""
import json
import subprocess

_CAP = 60


def _docker(*args: str, timeout: int = 10) -> str | None:
    try:
        result = subprocess.run(
            ['docker', *args], capture_output=True, text=True, timeout=timeout,
        )
    except (FileNotFoundError, PermissionError, subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def collect_containers() -> list:
    # One `docker ps` for state, one `docker inspect` for restart counts and the
    # exit that stopped a container: two calls whatever the container count.
    listing = _docker('ps', '-a', '--no-trunc', '--format', '{{json .}}')
    if listing is None:
        return []

    rows = []
    for line in listing.splitlines():
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        name = item.get('Names') or item.get('Name') or ''
        if not name:
            continue
        rows.append({
            'name': name.split(',')[0],
            'id': (item.get('ID') or '')[:12],
            'image': item.get('Image'),
            'state': item.get('State'),
            'status': item.get('Status'),
            'created_at': item.get('CreatedAt'),
        })
        if len(rows) >= _CAP:
            break

    if not rows:
        return rows

    details = _docker(
        'inspect', '--format',
        # .State.Health is nil on a container with no healthcheck, and a bare
        # .State.Health.Status makes the whole inspect exit non-zero.
        '{{.Name}}\t{{.RestartCount}}\t{{.State.FinishedAt}}\t{{.State.ExitCode}}\t{{if .State.Health}}{{.State.Health.Status}}{{end}}',
        *[row['name'] for row in rows],
        timeout=15,
    )
    if details:
        by_name = {}
        for line in details.splitlines():
            parts = line.split('\t')
            if len(parts) < 4:
                continue
            by_name[parts[0].lstrip('/')] = parts
        for row in rows:
            parts = by_name.get(row['name'])
            if not parts:
                continue
            try:
                row['restart_count'] = int(parts[1])
            except ValueError:
                row['restart_count'] = None
            row['finished_at'] = parts[2] if not parts[2].startswith('0001-01-01') else None
            try:
                row['exit_code'] = int(parts[3])
            except ValueError:
                row['exit_code'] = None
            health = parts[4] if len(parts) > 4 else ''
            if health and health != '<no value>':
                row['health'] = health

    return rows
