"""Deterministic network health monitoring service."""
import json
import os
import random
import socket
import struct
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

import requests

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CONFIG_PATH = _BACKEND_ROOT / "whatsup_config.json"

DEFAULT_DNS_QUERY = 'google.com'
_DNS_RCODES = {0: 'NOERROR', 1: 'FORMERR', 2: 'SERVFAIL', 3: 'NXDOMAIN', 4: 'NOTIMP', 5: 'REFUSED'}


def _dns_question(qname: str, qtype: int = 1):
    """A minimal DNS query packet (recursion desired) and its transaction id."""
    query_id = random.randint(0, 0xFFFF)
    header = struct.pack('>HHHHHH', query_id, 0x0100, 1, 0, 0, 0)
    labels = b''
    for label in qname.strip('.').split('.'):
        raw = label.encode('ascii')
        if not 0 < len(raw) < 64:
            raise ValueError(f'bad DNS label in {qname!r}')
        labels += bytes([len(raw)]) + raw
    return query_id, header + labels + b'\x00' + struct.pack('>HH', qtype, 1)


DEFAULT_CONNECTIVITY_PORTS = (22, 80, 443, 53, 3389, 8080, 8443)
DEFAULT_MONITOR_INTERVAL = 30


def _config_path() -> Path:
    override = os.environ.get("SENTINEL_WHATSUP_CONFIG")
    if override:
        path = Path(override)
        if not path.is_absolute():
            path = _BACKEND_ROOT / path
        return path
    return _DEFAULT_CONFIG_PATH


def load_whatsup_config() -> dict:
    """Load loopback/service/infrastructure probe lists from JSON config."""
    path = _config_path()
    try:
        if path.exists():
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle) or {}
                return {
                    "loopbacks": list(data.get("loopbacks") or []),
                    "services": list(data.get("services") or []),
                    "infrastructure": list(data.get("infrastructure") or []),
                }
    except Exception as exc:
        print(f"[WARN] Failed to load What's Up config from {path}: {exc}")

    return {"loopbacks": [], "services": [], "infrastructure": []}


def _default_lists():
    cfg = load_whatsup_config()
    return cfg["loopbacks"], cfg["services"], cfg["infrastructure"]


class NetworkProbe:
    """Small probe interface for network checks."""

    def ping(self, host: str, timeout: float = 0.5, ports: Optional[Iterable[int]] = None):
        started = time.perf_counter()
        if host == '127.0.0.1':
            return {
                'success': True,
                'method': 'localhost',
                'response_time': 0.0,
                'error': None,
            }

        probe_ports = tuple(ports or DEFAULT_CONNECTIVITY_PORTS)
        last_error = 'no connectivity'
        for port in probe_ports:
            try:
                with socket.create_connection((host, port), timeout=timeout):
                    return {
                        'success': True,
                        'method': f'tcp:{port}',
                        'response_time': round((time.perf_counter() - started) * 1000, 2),
                        'error': None,
                    }
            except OSError as exc:
                last_error = str(exc)

        return {
            'success': False,
            'method': 'tcp',
            'response_time': None,
            'error': last_error,
        }

    def tcp_connect(self, host: str, port: int, timeout: float = 1.0):
        started = time.perf_counter()
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return {
                    'success': True,
                    'method': f'tcp:{port}',
                    'response_time': round((time.perf_counter() - started) * 1000, 2),
                    'error': None,
                }
        except OSError as exc:
            return {
                'success': False,
                'method': f'tcp:{port}',
                'response_time': None,
                'error': str(exc),
            }

    def dns_query(self, host, qname: str = DEFAULT_DNS_QUERY, port: int = 53, timeout: float = 1.0):
        """Ask a resolver a real question and require an answer.

        A TCP connect to :53 is not the same check: a resolver in dnsmasq's
        local-service mode accepts the connection and then ignores queries from
        other subnets, which is how a dead secondary resolver kept looking
        healthy. Failure here means it did not answer, not that it was offline.
        """
        try:
            query_id, packet = _dns_question(qname)
        except ValueError as exc:
            return {'success': False, 'method': f'dns:{port}', 'response_time': None,
                    'rcode': None, 'answers': 0, 'error': str(exc)}
        started = time.perf_counter()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(timeout)
                sock.sendto(packet, (host, port))
                data, _ = sock.recvfrom(1232)
        except OSError as exc:
            return {'success': False, 'method': f'dns:{port}', 'response_time': None,
                    'rcode': None, 'answers': 0, 'error': str(exc)}
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        if len(data) < 12:
            return {'success': False, 'method': f'dns:{port}', 'response_time': elapsed,
                    'rcode': None, 'answers': 0, 'error': 'short DNS response'}
        response_id, flags, _questions, answers = struct.unpack('>HHHH', data[:8])
        rcode_num = flags & 0x0F
        rcode = _DNS_RCODES.get(rcode_num, f'RCODE{rcode_num}')
        truncated = bool(flags & 0x0200)
        if response_id != query_id:
            error = 'DNS transaction id mismatch'
        elif not flags & 0x8000:
            error = 'not a DNS response'
        elif rcode_num != 0:
            error = f'DNS {rcode} for {qname}'
        elif answers == 0 and not truncated:
            error = f'DNS NOERROR but no answer for {qname}'
        else:
            error = None
        return {
            'success': error is None,
            'method': f'dns:{port}',
            'response_time': elapsed,
            'rcode': rcode,
            'answers': answers,
            'query': qname,
            'error': error,
        }

    def resolve(self, host: str):
        try:
            return socket.gethostbyname(host)
        except OSError:
            return None

    def http_check(self, host: str, port: int, path: str = '/', use_https: bool = False, timeout: float = 2.0):
        scheme = 'https' if use_https else 'http'
        url = f'{scheme}://{host}:{port}{path}'
        started = time.perf_counter()
        try:
            response = requests.get(url, timeout=timeout, verify=False)
            return {
                'success': response.status_code < 500,
                'status_code': response.status_code,
                'response_time': round((time.perf_counter() - started) * 1000, 2),
                'error': None,
            }
        except requests.RequestException as exc:
            return {
                'success': False,
                'status_code': None,
                'response_time': None,
                'error': str(exc),
            }


def _probe_in_parallel(probe_one, items, max_workers=12):
    """Run probe_one over items concurrently, preserving input order."""
    items = list(items)
    if not items:
        return []
    from concurrent.futures import ThreadPoolExecutor

    def _safe(item):
        try:
            return probe_one(item)
        except Exception as e:
            return {
                'name': item.get('name') if isinstance(item, dict) else str(item),
                'ip': item.get('ip') if isinstance(item, dict) else None,
                'status': 'down',
                'error': f'probe error: {e}',
                'checked_at': datetime.utcnow().isoformat(),
            }

    with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
        return list(pool.map(_safe, items))


class WhatsUpMonitor:
    """Collect and emit lab-health snapshots."""

    def __init__(self, probe=None, loopbacks=None, services=None, infrastructure=None):
        self.probe = probe or NetworkProbe()
        default_loopbacks, default_services, default_infra = _default_lists()
        self.loopbacks = list(default_loopbacks if loopbacks is None else loopbacks)
        self.services = list(default_services if services is None else services)
        self.infrastructure = list(default_infra if infrastructure is None else infrastructure)
        self._last_snapshot = None
        self._lock = threading.Lock()

    def collect_snapshot(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_loop = pool.submit(self._collect_loopbacks)
            f_svc = pool.submit(self._collect_services)
            f_infra = pool.submit(self._collect_infrastructure)
            loopbacks = f_loop.result()
            services = f_svc.result()
            infrastructure = f_infra.result()
        snapshot = self._build_snapshot(loopbacks, services, infrastructure)
        with self._lock:
            self._last_snapshot = snapshot
        return snapshot

    def get_cached_snapshot(self):
        """Read the existing snapshot without ever starting network probes."""
        with self._lock:
            return self._last_snapshot

    def get_snapshot(self, refresh=False):
        with self._lock:
            if self._last_snapshot is not None and not refresh:
                return self._last_snapshot
        return self.collect_snapshot()

    def emit_snapshot(self, socketio, snapshot=None):
        payload = snapshot or self.get_snapshot(refresh=True)
        socketio.emit('whats_up.snapshot', payload)
        return payload

    def _collect_loopbacks(self):
        def probe_one(loopback):
            probe_result = self.probe.ping(loopback['ip'], timeout=0.5)
            return {
                'name': loopback['name'],
                'ip': loopback['ip'],
                'description': loopback.get('description', ''),
                'interface': loopback.get('interface', 'unknown'),
                'status': 'up' if probe_result['success'] else 'down',
                'response_time': probe_result.get('response_time'),
                'method': probe_result.get('method', 'unknown'),
                'error': None if probe_result['success'] else probe_result.get('error'),
                'checked_at': datetime.utcnow().isoformat(),
            }
        return _probe_in_parallel(probe_one, self.loopbacks)

    def _collect_services(self):
        def probe_one(service):
            target_host = service.get('domain') or service['ip']
            target_ip = self.probe.resolve(target_host) if service.get('domain') else service.get('ip')
            port = service.get('port', 80)
            service_type = service.get('type', 'ping')
            checked_at = datetime.utcnow().isoformat()

            dns_info = {
                'success': target_ip is not None,
                'ip': target_ip,
                'error': None if target_ip is not None else 'DNS resolution failed',
            }

            if target_ip is None and not service.get('domain'):
                dns_info = {'success': True, 'ip': target_host, 'error': None}
                target_ip = target_host

            ping_info = self.probe.ping(target_ip, timeout=0.5, ports=[port] if port else None) if target_ip else {
                'success': False,
                'method': 'unresolved',
                'response_time': None,
                'error': 'DNS resolution failed',
            }

            if target_ip and service_type in ('http', 'https'):
                service_info = self.probe.http_check(
                    target_host,
                    port,
                    path=service.get('path', '/'),
                    use_https=(service_type == 'https'),
                    timeout=2.0,
                )
            elif target_ip and service_type == 'dns':
                service_info = self.probe.dns_query(
                    target_ip,
                    qname=service.get('query') or DEFAULT_DNS_QUERY,
                    port=port or 53,
                    timeout=1.0,
                )
            elif target_ip:
                service_info = self.probe.tcp_connect(target_ip, port, timeout=1.0)
            else:
                service_info = {
                    'success': False,
                    'method': f'tcp:{port}',
                    'response_time': None,
                    'error': 'DNS resolution failed',
                }

            overall_success = dns_info['success'] and service_info['success']
            return {
                'name': service['name'],
                'domain': service.get('domain'),
                'ip': service.get('ip'),
                'port': port,
                'type': service_type,
                'path': service.get('path', '/'),
                'checked_at': checked_at,
                'dns': dns_info,
                'ping': {
                    'success': ping_info['success'],
                    'ip': target_ip,
                    'method': ping_info.get('method'),
                    'response_time_ms': ping_info.get('response_time'),
                    'attempts': 1,
                    'error': None if ping_info['success'] else ping_info.get('error'),
                },
                'service': service_info,
                'status': 'up' if overall_success else 'down',
                'overall_status': 'up' if overall_success else 'down',
            }
        return _probe_in_parallel(probe_one, self.services)

    def _collect_infrastructure(self):
        def probe_one(infra):
            port = infra.get('port')
            infra_type = infra.get('type', 'ping')
            checked_at = datetime.utcnow().isoformat()

            if infra_type in ('http', 'https') and port:
                probe_result = self.probe.http_check(
                    infra['ip'],
                    port,
                    path=infra.get('path', '/'),
                    use_https=(infra_type == 'https'),
                    timeout=2.0,
                )
            elif infra_type == 'dns':
                probe_result = self.probe.dns_query(
                    infra['ip'],
                    qname=infra.get('query') or DEFAULT_DNS_QUERY,
                    port=port or 53,
                    timeout=1.0,
                )
            elif port:
                probe_result = self.probe.tcp_connect(infra['ip'], port, timeout=1.0)
            else:
                probe_result = self.probe.ping(infra['ip'], timeout=0.5)

            return {
                'name': infra['name'],
                'ip': infra['ip'],
                'port': port,
                'type': infra_type,
                'status': 'up' if probe_result['success'] else 'down',
                'error': None if probe_result['success'] else probe_result.get('error'),
                'response_time': probe_result.get('response_time'),
                'method': probe_result.get('method', infra_type),
                'checked_at': checked_at,
            }
        return _probe_in_parallel(probe_one, self.infrastructure)

    @staticmethod
    def _build_snapshot(loopbacks, services, infrastructure):
        all_items = list(loopbacks) + list(services) + list(infrastructure)
        total_items = len(all_items)
        up_items = sum(1 for item in all_items if item.get('status') == 'up' or item.get('overall_status') == 'up')
        health_percentage = round((up_items / total_items) * 100, 1) if total_items else 0.0
        if health_percentage >= 80:
            overall_status = 'healthy'
        elif health_percentage >= 50:
            overall_status = 'degraded'
        elif total_items:
            overall_status = 'critical'
        else:
            overall_status = 'unknown'

        return {
            'overall_status': overall_status,
            'health_percentage': health_percentage,
            'total_items': total_items,
            'up_items': up_items,
            'down_items': total_items - up_items,
            'total_up': up_items,
            'total_checks': total_items,
            'timestamp': datetime.utcnow().isoformat(),
            'last_update': datetime.utcnow().isoformat(),
            'layers': {
                'loopbacks': {'total': len(loopbacks), 'up': sum(1 for item in loopbacks if item['status'] == 'up')},
                'services': {'total': len(services), 'up': sum(1 for item in services if item['overall_status'] == 'up')},
                'infrastructure': {'total': len(infrastructure), 'up': sum(1 for item in infrastructure if item['status'] == 'up')},
            },
            'categories': {
                'loopbacks': {
                    'total': len(loopbacks),
                    'up': sum(1 for item in loopbacks if item['status'] == 'up'),
                    'items': loopbacks,
                },
                'services': {
                    'total': len(services),
                    'up': sum(1 for item in services if item['overall_status'] == 'up'),
                    'items': services,
                },
                'infrastructure': {
                    'total': len(infrastructure),
                    'up': sum(1 for item in infrastructure if item['status'] == 'up'),
                    'items': infrastructure,
                },
            },
            'loopbacks': loopbacks,
            'services': services,
            'infrastructure': infrastructure,
        }


def whats_up_monitor(socketio, app, interval=DEFAULT_MONITOR_INTERVAL, stop_event=None):
    """Background loop for lab-health snapshots."""
    print("[INFO] What's Up monitoring started")
    monitor = app.extensions.get('whats_up_monitor')
    if monitor is None:
        monitor = DEFAULT_MONITOR
        app.extensions['whats_up_monitor'] = monitor

    while True:
        try:
            with app.app_context():
                snapshot = monitor.collect_snapshot()
                monitor.emit_snapshot(socketio, snapshot)
                print(
                    f"[INFO] What's Up Health: {snapshot['health_percentage']:.1f}% "
                    f"({snapshot['up_items']}/{snapshot['total_items']}) - {snapshot['overall_status']}"
                )
        except Exception as exc:
            print(f"[ERROR] What's Up monitoring error: {exc}")

        if stop_event is not None and stop_event.wait(interval):
            break
        if stop_event is None:
            time.sleep(interval)


def refresh_whats_up_snapshot(app=None):
    """Scheduler job: warm What's Up cache without emitting over Socket.IO."""
    monitor = get_monitor()
    if app is not None:
        with app.app_context():
            monitor.collect_snapshot()
    else:
        monitor.collect_snapshot()


def get_monitor():
    return DEFAULT_MONITOR


def get_loopbacks_data(refresh=True):
    snapshot = DEFAULT_MONITOR.get_snapshot(refresh=refresh)
    return snapshot['categories']['loopbacks']['items']


def get_services_data(refresh=True):
    snapshot = DEFAULT_MONITOR.get_snapshot(refresh=refresh)
    return snapshot['categories']['services']['items']


def get_infrastructure_data(refresh=True):
    snapshot = DEFAULT_MONITOR.get_snapshot(refresh=refresh)
    return snapshot['categories']['infrastructure']['items']


def get_summary_data(refresh=True):
    return DEFAULT_MONITOR.get_snapshot(refresh=refresh)


DEFAULT_MONITOR = WhatsUpMonitor()
