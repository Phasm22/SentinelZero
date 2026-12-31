import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '../../')))

import socket as socket_module
import struct
import threading

from src.services.whats_up import DEFAULT_DNS_QUERY, NetworkProbe, WhatsUpMonitor, _dns_question


class FakeProbe:
    def __init__(self):
        self.resolved = {'example.internal': '10.0.0.5'}

    def ping(self, host, timeout=0.5, ports=None):
        return {
            'success': host not in {'172.16.0.254', '10.0.0.9'},
            'method': f'tcp:{(ports or [80])[0]}',
            'response_time': 12.5,
            'error': None if host not in {'172.16.0.254', '10.0.0.9'} else 'timeout',
        }

    def tcp_connect(self, host, port, timeout=1.0):
        success = not (host == '10.0.0.9' and port == 443)
        return {
            'success': success,
            'method': f'tcp:{port}',
            'response_time': 7.1 if success else None,
            'error': None if success else 'connection refused',
        }

    def resolve(self, host):
        return self.resolved.get(host)

    def http_check(self, host, port, path='/', use_https=False, timeout=2.0):
        return {
            'success': True,
            'status_code': 200,
            'response_time': 25.0,
            'error': None,
        }

    def dns_query(self, host, qname=DEFAULT_DNS_QUERY, port=53, timeout=1.0):
        # 10.0.0.8 accepts the connection but refuses to answer: the case a
        # tcp:53 check calls healthy.
        answered = host != '10.0.0.8'
        return {
            'success': answered,
            'method': f'dns:{port}',
            'response_time': 4.2 if answered else None,
            'rcode': 'NOERROR' if answered else 'REFUSED',
            'answers': 2 if answered else 0,
            'query': qname,
            'error': None if answered else f'DNS REFUSED for {qname}',
        }


class FakeSocket:
    def __init__(self):
        self.emitted = []

    def emit(self, event, payload):
        self.emitted.append((event, payload))


def test_whats_up_monitor_builds_snapshot_with_expected_shape():
    monitor = WhatsUpMonitor(
        probe=FakeProbe(),
        loopbacks=[
            {'name': 'Localhost', 'ip': '127.0.0.1', 'interface': 'lo'},
            {'name': 'Sentinel', 'ip': '172.16.0.254', 'interface': 'dummy0'},
        ],
        services=[
            {'name': 'Internal API', 'domain': 'example.internal', 'port': 443, 'type': 'https', 'path': '/health'},
        ],
        infrastructure=[
            {'name': 'Edge VM', 'ip': '10.0.0.9', 'port': 443, 'type': 'https'},
        ],
    )

    snapshot = monitor.collect_snapshot()

    assert snapshot['total_checks'] == 4
    assert snapshot['layers']['loopbacks']['total'] == 2
    assert snapshot['layers']['services']['total'] == 1
    assert snapshot['layers']['infrastructure']['total'] == 1
    assert snapshot['categories']['loopbacks']['items'][0]['status'] == 'up'
    assert snapshot['categories']['loopbacks']['items'][1]['status'] == 'down'
    assert snapshot['categories']['services']['items'][0]['overall_status'] == 'up'
    assert snapshot['categories']['infrastructure']['items'][0]['status'] == 'up'


def test_whats_up_monitor_emits_snapshot_events():
    monitor = WhatsUpMonitor(
        probe=FakeProbe(),
        loopbacks=[{'name': 'Localhost', 'ip': '127.0.0.1', 'interface': 'lo'}],
        services=[],
        infrastructure=[],
    )
    socket = FakeSocket()

    payload = monitor.emit_snapshot(socket, monitor.collect_snapshot())

    emitted_events = [event for event, _ in socket.emitted]
    assert payload['total_checks'] == 1
    assert emitted_events == ['whats_up.snapshot']


def test_dns_typed_items_are_asked_a_real_question_not_just_connected():
    monitor = WhatsUpMonitor(
        probe=FakeProbe(),
        loopbacks=[],
        services=[{'name': 'Primary DNS', 'ip': '10.0.0.5', 'port': 53, 'type': 'dns', 'query': 'example.com'}],
        infrastructure=[
            {'name': 'Home Net DNS', 'ip': '10.0.0.7', 'port': 53, 'type': 'dns', 'query': 'example.com'},
            {'name': 'Refusing resolver', 'ip': '10.0.0.8', 'port': 53, 'type': 'dns', 'query': 'example.com'},
        ],
    )

    snapshot = monitor.collect_snapshot()

    service = snapshot['categories']['services']['items'][0]
    assert service['service']['method'] == 'dns:53'
    assert service['service']['query'] == 'example.com'
    assert service['overall_status'] == 'up'

    healthy, refusing = snapshot['categories']['infrastructure']['items']
    assert healthy['status'] == 'up'
    assert healthy['method'] == 'dns:53'
    assert refusing['status'] == 'down'
    assert 'REFUSED' in refusing['error']


def test_dns_query_reads_a_real_answer_off_the_wire():
    server = socket_module.socket(socket_module.AF_INET, socket_module.SOCK_DGRAM)
    server.bind(('127.0.0.1', 0))
    host, port = server.getsockname()

    def respond(answers: int):
        packet, address = server.recvfrom(1232)
        query_id = struct.unpack('>H', packet[:2])[0]
        header = struct.pack('>HHHHHH', query_id, 0x8180, 1, answers, 0, 0)
        server.sendto(header + packet[12:], address)

    probe = NetworkProbe()

    thread = threading.Thread(target=respond, args=(1,), daemon=True)
    thread.start()
    answered = probe.dns_query(host, qname='example.com', port=port, timeout=2.0)
    thread.join(timeout=3)
    assert answered['success'] is True
    assert answered['rcode'] == 'NOERROR'
    assert answered['answers'] == 1

    thread = threading.Thread(target=respond, args=(0,), daemon=True)
    thread.start()
    empty = probe.dns_query(host, qname='example.com', port=port, timeout=2.0)
    thread.join(timeout=3)
    assert empty['success'] is False
    assert 'no answer' in empty['error']

    server.close()
    unanswered = probe.dns_query('127.0.0.1', qname='example.com', port=port, timeout=0.3)
    assert unanswered['success'] is False
    assert unanswered['response_time'] is None


def test_dns_question_rejects_an_unusable_name():
    try:
        _dns_question('')
    except ValueError:
        pass
    else:
        raise AssertionError('empty label must be rejected')
