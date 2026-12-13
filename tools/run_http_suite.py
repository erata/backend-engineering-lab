#!/usr/bin/env python3
"""HTTP benchmark suite for all eight labs and all three backends.

For every *phase* (one backend configuration) the script:
  1. stops every other lab backend, recreates the selected one under docker-compose.cpu.yml limits;
  2. waits until the catalogue is warm and records /lab/threads/info;
  3. runs each k6 experiment twice: an unreported warm-up and the measured run (constant arrival rate);
  4. samples `docker stats` of the backend container in the middle of the measured run;
  5. runs deterministic correctness probes and the CPU-scaling probe where configured.

Raw k6 summaries, probe output, environment and a Markdown report are written to reports/http-runs/<UTC>/.
k6 runs in a container on the Compose network, so no local k6 installation is needed.
"""
import argparse
import collections
import concurrent.futures
import datetime
import json
import os
import platform
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT.name
NETWORK = f'{PROJECT}_default'
K6_IMAGE = 'grafana/k6:1.3.0'
BACKENDS = {  # service, host port env, host port, compose profile; second instance for the Redis experiments (Lab 08)
    'spring': dict(service='app', port_env='LAB_PORT', port=18080, profile=None, second='app2', port2_env='LAB_PORT2', port2=18083),
    'jakarta': dict(service='jakarta', port_env='JAKARTA_PORT', port=18081, profile='jakarta', second='jakarta2', port2_env='JAKARTA_PORT2', port2=18084),
    'dotnet': dict(service='dotnet', port_env='DOTNET_PORT', port=18082, profile='dotnet', second='dotnet2', port2_env='DOTNET_PORT2', port2=18085),
}
PORT2 = {backend['port']: backend['port2'] for backend in BACKENDS.values()}

# ---- experiment catalogue ------------------------------------------------------------------------
def k6(experiment_id, lab, path, rate, method='GET', duration='30s', vus=100, max_vus=1000, note=''):
    return dict(kind='k6', id=experiment_id, lab=lab, path=path, rate=rate, method=method, duration=duration, vus=vus, max_vus=max_vus, note=note)


CATALOG = [k6('catalog-get', '01', '/api/products/42', 2000, vus=200),
           k6('catalog-page', '01', '/api/products?page=500&size=20', 50)]
IO = [k6(f'io-{io_mode}', '03', f'/lab/io/{io_mode}', 50) for io_mode in ('blocking', 'sequential-async', 'concurrent')]
SATURATION = [k6('io-blocking-400rps', '04', '/lab/io/blocking', 400, vus=400, max_vus=3000,
                 note='0.6 s blocking upstream chain; needs ~240 requests in flight')]
DI = [k6(f'di-{scope_mode}', '06', f'/lab/di/instances?mode={scope_mode}', 50) for scope_mode in ('request', 'shared')]
EVENTS = [k6(f'events-{event_mode}', '07', f'/lab/events/price-change?mode={event_mode}&id=7&cents=999', 200, method='POST') for event_mode in ('direct', 'event')]
RESERVE = [k6(f'reserve-{reserve_mode}', '02', f'/lab/concurrency/reserve?mode={reserve_mode}&stock=1000&requests=2000', 50, method='POST') for reserve_mode in ('atomic', 'lock')]
# Saturation runs last: an overloaded server keeps draining its queue after k6 stops and would contaminate later rows.
FULL = CATALOG + IO + DI + EVENTS + RESERVE + SATURATION

DBPOOL = [k6(f'dbpool-{pool_size}-{target_rps}rps', '08', f'/lab/resources/db?pool={pool_size}&ms=30', target_rps, vus=100, max_vus=1500,
             note=f'real pool of {pool_size}, 30 ms per connection: capacity ~{pool_size * 1000 // 30} req/s') for pool_size in (5, 20) for target_rps in (100, 300)]
EVENTS_INLINE = [k6('events-event-inline', '07', '/lab/events/price-change?mode=event-inline&id=7&cents=999', 200, method='POST', duration='20s',
                    note='Spring: pool deadlock; Jakarta: compare JTA behaviour')]
JAKARTA_VT = [k6(f'io-blocking-async-{executor_name}-400rps', '04', f'/lab/io/blocking-async?executor={executor_name}', 400, vus=400, max_vus=3000,
                 note='blocking chain on a managed executor, JAX-RS async response') for executor_name in ('virtual', 'default')]
REDIS_GET = [k6('redis-get', '08', '/lab/redis/product/42?mode=distributed', 2000, vus=200, note='cache hit served from Redis (network hop)')]


def phase(phase_id, backend, env=None, experiments=(), probes=(), cpus=4, title='', repeat=1, extra_ports=()):
    return dict(id=phase_id, backend=backend, env=env or {}, experiments=list(experiments), probes=list(probes), cpus=cpus, title=title or phase_id,
                repeat=repeat, extra_ports=list(extra_ports))


J25P = {'JAVA_VERSION': '25', 'LAB_VIRTUAL_THREADS': 'false', 'LAB_CACHE_STRATEGY': 'snapshot'}
# v2: repeatability (5 runs per configuration) and the experiments added after the first report.
V2_PHASES = [
    phase('v2-rep5-spring-j25-platform', 'spring', J25P, CATALOG[:1] + IO[::2] + EVENTS + SATURATION, repeat=5, title='Spring / Java 25 / platform, 5 repetitions'),
    phase('v2-rep5-spring-j25-virtual', 'spring', {**J25P, 'LAB_VIRTUAL_THREADS': 'true'}, CATALOG[:1] + SATURATION, repeat=5, title='Spring / Java 25 / virtual, 5 repetitions'),
    phase('v2-rep5-spring-j17-platform', 'spring', {**J25P, 'JAVA_VERSION': '17'}, CATALOG[:1] + SATURATION, repeat=5, title='Spring / Java 17 / platform, 5 repetitions'),
    phase('v2-rep5-jakarta', 'jakarta', {'LAB_CACHE_STRATEGY': 'snapshot'}, CATALOG[:1] + IO[2:], repeat=5, title='Jakarta EE, 5 repetitions'),
    phase('v2-rep5-dotnet10', 'dotnet', {'DOTNET_VERSION': '10.0', 'LAB_CACHE_STRATEGY': 'snapshot'}, CATALOG[:1] + IO[1:], repeat=5, title='.NET 10, 5 repetitions'),
    phase('v2-new-spring', 'spring', J25P, DBPOOL, ['di2', 'events'], title='Spring: real DB pool, DI captive/mutable, transactional events'),
    phase('v2-new-jakarta', 'jakarta', {}, DBPOOL + EVENTS + EVENTS_INLINE + JAKARTA_VT, ['di2', 'events'], title='Jakarta: real DB pool, JTA events, managed virtual threads, DI'),
    phase('v2-new-dotnet10', 'dotnet', {'DOTNET_VERSION': '10.0'}, DBPOOL + EVENTS, ['di2', 'events'], title='.NET 10: real DB pool, outbox events, DI'),
    phase('v2-pinning-j21', 'spring', {**J25P, 'JAVA_VERSION': '21'}, [], ['pinning'], title='Spring / Java 21: virtual-thread pinning'),
    phase('v2-pinning-j25', 'spring', J25P, [], ['pinning'], title='Spring / Java 25: virtual-thread pinning'),
    phase('v2-redis-spring', 'spring', J25P, CATALOG[:1] + REDIS_GET, ['redis'], extra_ports=[18083], title='Spring x2 + Redis: shared cache'),
    # v4: every experiment that calls the mock upstream, rerun after the mock became a thread-free asyncio server
    # (the threaded mock was the bottleneck for high-concurrency clients; see docs/VALIDATION_STATUS.md, F8).
    phase('v4-rep5-spring-j25-platform', 'spring', J25P, IO + SATURATION, repeat=5, title='Spring / Java 25 / platform, I/O, 5 repetitions'),
    phase('v4-rep5-spring-j25-virtual', 'spring', {**J25P, 'LAB_VIRTUAL_THREADS': 'true'}, IO[:1] + SATURATION, repeat=5, title='Spring / Java 25 / virtual, I/O, 5 repetitions'),
    phase('v4-rep5-spring-j17-platform', 'spring', {**J25P, 'JAVA_VERSION': '17'}, SATURATION, repeat=5, title='Spring / Java 17 / platform, I/O, 5 repetitions'),
    phase('v4-rep5-jakarta', 'jakarta', {}, IO, repeat=5, title='Jakarta EE, I/O, 5 repetitions'),
    phase('v4-rep3-jakarta-saturation', 'jakarta', {}, SATURATION + JAKARTA_VT, repeat=3, title='Jakarta EE, 400 req/s blocking: worker vs managed executors, 3 repetitions'),
    phase('v4-rep5-dotnet10', 'dotnet', {'DOTNET_VERSION': '10.0'}, IO, repeat=5, title='.NET 10, I/O, 5 repetitions'),
    phase('v4-rep3-dotnet-saturation', 'dotnet', {'DOTNET_VERSION': '10.0'}, SATURATION, repeat=3, title='.NET 10, 400 req/s sync-over-async, 3 repetitions'),
    phase('v4-dotnet11-saturation', 'dotnet', {'DOTNET_VERSION': '11.0'}, IO[1:] + SATURATION, repeat=3, title='.NET 11, I/O, 3 repetitions'),
    # v3: functional probes added in the final review (no load tests).
    phase('v3-spring', 'spring', J25P, [], ['ownership', 'failure', 'staleness', 'di2'], title='Spring: ownership, handler failure, cache staleness'),
    phase('v3-jakarta', 'jakarta', {}, [], ['ownership', 'failure', 'staleness'], title='Jakarta: ownership, request context in workers, handler failure, staleness'),
    phase('v3-dotnet10', 'dotnet', {'DOTNET_VERSION': '10.0'}, [], ['ownership', 'failure', 'staleness'], title='.NET 10: ownership, outbox retry, staleness'),
    phase('v3-redis-spring', 'spring', J25P, [], ['redis2'], extra_ports=[18083], title='Spring x2 + Redis: consistency, invalidation, failure'),
    # v5: the same Redis experiments on all three editions, to compare the clients (Lettuce, Jedis, StackExchange.Redis):
    # hit throughput, stampede coordination, consistency, and behaviour while Redis is stopped or frozen.
    phase('v5-redis-spring', 'spring', J25P, REDIS_GET, ['redis', 'redis2'], repeat=3, extra_ports=[18083], title='Spring x2 + Redis (Lettuce)'),
    phase('v5-redis-jakarta', 'jakarta', {}, REDIS_GET, ['redis', 'redis2'], repeat=3, extra_ports=[18084], title='Jakarta x2 + Redis (Jedis, pool 8)'),
    phase('v5-redis-jakarta-pool64', 'jakarta', {'REDIS_POOL_MAX': '64'}, REDIS_GET, ['redis'], repeat=3, extra_ports=[18084], title='Jakarta x2 + Redis (Jedis, pool 64)'),
    phase('v5-redis-dotnet10', 'dotnet', {'DOTNET_VERSION': '10.0'}, REDIS_GET, ['redis', 'redis2'], repeat=3, extra_ports=[18085], title='.NET 10 x2 + Redis (StackExchange.Redis)'),
    # v5b: WildFly is still warming up during the first 2,000 req/s run (also without Redis), so Jedis gets 5 repetitions;
    # and a check of the slow Jedis recovery after `docker stop` with the JVM negative DNS cache disabled (default 10 s).
    phase('v5b-redis-jakarta-rep5', 'jakarta', {}, REDIS_GET, [], repeat=5, extra_ports=[18084], title='Jakarta x2 + Redis (Jedis, pool 8), 5 repetitions'),
    phase('v5b-redis-jakarta-pool64-rep5', 'jakarta', {'REDIS_POOL_MAX': '64'}, REDIS_GET, [], repeat=5, extra_ports=[18084], title='Jakarta x2 + Redis (Jedis, pool 64), 5 repetitions'),
    phase('v5b-redis-jakarta-dns0', 'jakarta', {'LAB_JAVA_TOOL_OPTIONS': '-Dsun.net.inetaddr.negative.ttl=0'}, [], ['redis2'], extra_ports=[18084],
          title='Jakarta x2 + Redis (Jedis), JVM negative DNS cache off'),
    # v6: outage behaviour, 5 repetitions x 3 outage kinds (stop / pause / process kill), plus one setting per client
    # that the v5 explanations depend on: Lettuce disconnected behaviour, Jedis DNS cache, StackExchange.Redis heartbeat.
    phase('v6-outage-spring-queue', 'spring', J25P, [], ['outage'], extra_ports=[18083], title='Lettuce, default (queue while disconnected)'),
    phase('v6-outage-spring-reject', 'spring', {**J25P, 'LAB_REDIS_DISCONNECTED': 'reject'}, [], ['outage'], extra_ports=[18083], title='Lettuce, REJECT_COMMANDS'),
    phase('v6-outage-jakarta', 'jakarta', {}, [], ['outage'], extra_ports=[18084], title='Jedis, default JVM DNS cache'),
    # Invalid A/B kept for the record: the JDK's java.security sets networkaddress.cache.negative.ttl=10, so this
    # system property is ignored (same for v5b-redis-jakarta-dns0). v6b sets the security property itself.
    phase('v6-outage-jakarta-dns0', 'jakarta', {'LAB_JAVA_TOOL_OPTIONS': '-Dsun.net.inetaddr.negative.ttl=0'}, [], ['outage'], extra_ports=[18084],
          title='Jedis, sun.net.inetaddr.negative.ttl=0 (ignored by the JDK, see v6b)'),
    *[phase(f'v6-outage-dotnet-hb{heartbeat_ms}', 'dotnet', {'DOTNET_VERSION': '10.0', 'REDIS_HEARTBEAT_MS': str(heartbeat_ms)}, [], ['outage'], extra_ports=[18085],
            title=f'StackExchange.Redis, heartbeat {heartbeat_ms} ms') for heartbeat_ms in (1000, 500, 100)],
    # v6b: the JVM DNS cache A/B done correctly, through the security property (infrastructure/jvm/*.security).
    phase('v6b-outage-jakarta-neg0', 'jakarta', {'LAB_JAVA_TOOL_OPTIONS': '-Djava.security.properties=/lab-jvm/negative-ttl-0.security'}, [], ['outage'],
          extra_ports=[18084], title='Jedis, networkaddress.cache.negative.ttl=0'),
    phase('v6b-outage-jakarta-nocache', 'jakarta', {'LAB_JAVA_TOOL_OPTIONS': '-Djava.security.properties=/lab-jvm/no-dns-cache.security'}, [], ['outage'],
          extra_ports=[18084], title='Jedis, no JVM DNS cache (positive and negative TTL 0)'),
    # v7: regression checks after the v1.1.0 code review (atomic lock release, JSON serialization, single-flight under
    # an outage). Functional only; no load tests, so earlier benchmark results are unaffected.
    phase('v7-redis-regression-spring', 'spring', J25P, [], ['redis_regression'], extra_ports=[18083], title='Spring: Redis regression checks'),
    phase('v7-redis-regression-jakarta', 'jakarta', {}, [], ['redis_regression'], extra_ports=[18084], title='Jakarta: Redis regression checks'),
    phase('v7-redis-regression-dotnet10', 'dotnet', {'DOTNET_VERSION': '10.0'}, [], ['redis_regression'], extra_ports=[18085], title='.NET 10: Redis regression checks'),
]

PHASES = [
    phase('spring-j25-platform-snapshot', 'spring', {'JAVA_VERSION': '25', 'LAB_VIRTUAL_THREADS': 'false', 'LAB_CACHE_STRATEGY': 'snapshot'}, FULL, ['correctness', 'cpu'],
          title='Spring Boot / Java 25 / platform threads / snapshot'),
    # Negative example in its own phase: the inline AFTER_COMMIT + REQUIRES_NEW listener exhausts the Hikari pool.
    phase('spring-j25-events-inline', 'spring', {'JAVA_VERSION': '25', 'LAB_VIRTUAL_THREADS': 'false'},
          [k6('events-event-inline', '07', '/lab/events/price-change?mode=event-inline&id=7&cents=999', 200, method='POST', duration='20s',
              note='negative example: connection-pool deadlock')], title='Spring Boot / inline after-commit listener (negative example)'),
    phase('spring-j25-virtual-snapshot', 'spring', {'JAVA_VERSION': '25', 'LAB_VIRTUAL_THREADS': 'true', 'LAB_CACHE_STRATEGY': 'snapshot'}, CATALOG[:1] + IO[:1] + SATURATION,
          title='Spring Boot / Java 25 / virtual threads / snapshot'),
    phase('spring-j17-platform-snapshot', 'spring', {'JAVA_VERSION': '17', 'LAB_VIRTUAL_THREADS': 'false', 'LAB_CACHE_STRATEGY': 'snapshot'}, CATALOG[:1] + SATURATION, ['cpu'],
          title='Spring Boot / Java 17 / platform threads / snapshot'),
    *[phase(f'spring-j25-platform-{cache_strategy}', 'spring', {'JAVA_VERSION': '25', 'LAB_VIRTUAL_THREADS': 'false', 'LAB_CACHE_STRATEGY': cache_strategy}, CATALOG,
            title=f'Spring Boot / Java 25 / platform threads / {cache_strategy}') for cache_strategy in ('synchronized', 'concurrent', 'caffeine')],
    phase('jakarta-j25-snapshot', 'jakarta', {'LAB_CACHE_STRATEGY': 'snapshot'}, FULL, ['correctness', 'cpu'], title='Jakarta EE (WildFly 42) / Java 25 / snapshot'),
    phase('dotnet10-snapshot', 'dotnet', {'DOTNET_VERSION': '10.0', 'LAB_CACHE_STRATEGY': 'snapshot'}, FULL, ['correctness', 'cpu'], title='ASP.NET Core / .NET 10 / snapshot'),
    phase('dotnet11-snapshot', 'dotnet', {'DOTNET_VERSION': '11.0', 'LAB_CACHE_STRATEGY': 'snapshot'}, CATALOG[:1] + SATURATION, ['cpu'], title='ASP.NET Core / .NET 11 / snapshot'),
    *[phase(f'cpu{cpu_quota}-{backend}', backend, env, [], ['cpu'], cpus=cpu_quota, title=f'{backend} CPU quota {cpu_quota}')
      for cpu_quota in (1, 2, 8)
      for backend, env in (('spring', {'JAVA_VERSION': '25', 'LAB_VIRTUAL_THREADS': 'false'}), ('jakarta', {}), ('dotnet', {'DOTNET_VERSION': '10.0'}))],
    *V2_PHASES,
]

# ---- helpers ---------------------------------------------------------------------------------------
def run_command(args, env=None, check=True, timeout=1800):
    process = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout)
    if check and process.returncode != 0:
        raise RuntimeError(f'{" ".join(args)} failed ({process.returncode}):\n{process.stdout[-3000:]}\n{process.stderr[-3000:]}')
    return process


def compose_env(phase_spec):
    env = dict(os.environ)
    env.update({'SPRING_PROFILES_ACTIVE': 'lab', 'LAB_CPUS': str(phase_spec['cpus']), 'LAB_MEMORY': '2g', 'LAB_CACHE_STRATEGY': 'snapshot',
                'REDIS_PORT': '16379', 'REDIS_POOL_MAX': '8'})
    for backend in BACKENDS.values():
        env[backend['port_env']] = str(backend['port'])
        env[backend['port2_env']] = str(backend['port2'])
    env.update(phase_spec['env'])
    return env


def compose(env, *args, profiles=('jakarta', 'dotnet'), timeout=1800):
    # The Redis overlay is always included so that app2/redis can be stopped; they only start when named explicitly.
    base = ['docker', 'compose', '-f', 'docker-compose.yml', '-f', 'docker-compose.cpu.yml', '-f', 'docker-compose.redis.yml']
    for profile in profiles:
        base += ['--profile', profile]
    return run_command(base + list(args), env=env, timeout=timeout)


def call(url, method='GET', timeout=120):
    request = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
        return json.loads(body) if body else None


def wait_ready(port, limit=300):
    end = time.time() + limit
    while time.time() < end:
        try:
            call(f'http://127.0.0.1:{port}/api/products/1', timeout=5)
            return
        except Exception:
            time.sleep(2)
    raise RuntimeError(f'backend on {port} not ready after {limit}s')


def start(phase_spec):
    env = compose_env(phase_spec)
    backend = BACKENDS[phase_spec['backend']]
    redis = bool(phase_spec['extra_ports'])
    others = [service for backend_name, other in BACKENDS.items() if backend_name != phase_spec['backend'] for service in (other['service'], other['second'])] + ([] if redis else [backend['second'], 'redis'])
    compose(env, 'stop', *others)
    compose(env, 'up', '-d', '--build', '--force-recreate', backend['service'], 'mock-api', *(['redis', backend['second']] if redis else []), timeout=3600)
    wait_ready(backend['port'])
    for port in phase_spec['extra_ports']:
        wait_ready(port)
    info = call(f'http://127.0.0.1:{backend["port"]}/lab/threads/info')
    container_image = run_command(['docker', 'inspect', '--format', '{{.Config.Image}} {{.Image}}', container(phase_spec)], check=False).stdout.strip()
    database_image = run_command(['docker', 'inspect', '--format', '{{.Config.Image}}', f'{PROJECT}-{ {"spring": "mysql", "jakarta": "jakarta-db", "dotnet": "dotnet-db"}[phase_spec["backend"]] }-1'], check=False).stdout.strip()
    info = {**(info or {}), 'image': container_image, 'db_image': database_image}
    return env, info


def settle(port, limit=300, fast_ms=200, needed=3):
    """Wait until the backend has drained queued work: `needed` consecutive fast catalogue reads."""
    end, fast_streak = time.time() + limit, 0
    while time.time() < end and fast_streak < needed:
        started = time.perf_counter()
        try:
            call(f'http://127.0.0.1:{port}/api/products/1', timeout=15)
            fast_streak = fast_streak + 1 if (time.perf_counter() - started) * 1000 < fast_ms else 0
        except Exception:
            fast_streak = 0
        time.sleep(1)
    return fast_streak >= needed


def container(phase_spec):
    return f'{PROJECT}-{BACKENDS[phase_spec["backend"]]["service"]}-1'


def docker_stats(name):
    process = run_command(['docker', 'stats', '--no-stream', '--format', '{{json .}}', name], check=False, timeout=60)
    try:
        stats = json.loads(process.stdout.strip().splitlines()[-1])
        return {'cpu': stats.get('CPUPerc'), 'mem': stats.get('MemUsage')}
    except Exception:
        return {}


def run_k6(phase_spec, experiment, out_dir, measured=True, repetition=None):
    backend = BACKENDS[phase_spec['backend']]
    name = f'{phase_spec["id"]}__{experiment["id"]}' + (f'__r{repetition}' if repetition else '')
    # High-rate runs need a longer warm-up: WildFly's larger code path is still being JIT-compiled after 10 s.
    duration = experiment['duration'] if measured else ('30s' if experiment['rate'] >= 1000 else '10s')
    args = ['docker', 'run', '--rm', '--network', NETWORK, '-v', f'{ROOT / "benchmarks" / "k6"}:/scripts:ro', '-v', f'{out_dir}:/out',
            '-e', f'BASE_URL=http://{backend["service"]}:8080', '-e', f'LAB_PATH={experiment["path"]}', '-e', f'METHOD={experiment["method"]}',
            '-e', f'RATE={experiment["rate"]}', '-e', f'DURATION={duration}', '-e', f'VUS={experiment["vus"]}', '-e', f'MAX_VUS={experiment["max_vus"]}',
            K6_IMAGE, 'run', '--quiet', '--summary-export', f'/out/{name}.json' if measured else '/out/warmup.json', '/scripts/workload.js']
    sample = {}
    if measured:
        seconds = int(experiment['duration'].rstrip('s'))
        sampler = threading.Timer(seconds / 2, lambda: sample.update(docker_stats(container(phase_spec))))
        sampler.start()
    process = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=1800)
    if not measured:
        (out_dir / 'warmup.json').unlink(missing_ok=True)
        return None
    sampler.join()
    path = out_dir / f'{name}.json'
    if not path.exists():
        return {'error': f'k6 exit {process.returncode}: {process.stderr[-800:]}'}
    metrics = json.loads(path.read_text())['metrics']
    durations = metrics.get('http_req_duration', {})
    requests = metrics.get('http_reqs', {})
    failed = metrics.get('http_req_failed', {})
    dropped = metrics.get('dropped_iterations', {})
    return {'k6_exit': process.returncode, 'p50': durations.get('med'), 'p95': durations.get('p(95)'), 'p99': durations.get('p(99)'), 'max': durations.get('max'), 'avg': durations.get('avg'),
            'rps': requests.get('rate'), 'requests': requests.get('count'), 'failed_rate': failed.get('value'), 'dropped': dropped.get('count', 0),
            'vus_max': metrics.get('vus_max', {}).get('value'), 'container': sample}


def parallel(urls, method='GET', workers=100):
    """Fire all URLs at once (barrier) and return (json results, elapsed ms per call)."""
    barrier = threading.Barrier(min(len(urls), workers))

    def timed_call(url):
        try:
            barrier.wait(timeout=30)
        except threading.BrokenBarrierError:
            pass
        started = time.perf_counter()
        try:
            result = call(url, method, timeout=60)
        except Exception as error:
            result = {'error': str(error)}
        return result, (time.perf_counter() - started) * 1000
    with concurrent.futures.ThreadPoolExecutor(min(len(urls), workers)) as executor:
        results = list(executor.map(timed_call, urls))
    return [item[0] for item in results], [item[1] for item in results]


def probe_di2(port):
    """Lab 06: captive dependency identity and shared mutable state under 200 concurrent requests."""
    base = f'http://127.0.0.1:{port}'
    result = {}
    fresh_mode = 'scoped' if port == BACKENDS['dotnet']['port'] else 'provider'
    for mode in ('captured', fresh_mode):
        captive_ids = [call(f'{base}/lab/di/captive?mode={mode}')['id'] for _ in range(5)]
        result[f'captive_{mode}'] = {'calls': 5, 'distinct_ids': len(set(map(str, captive_ids)))}
    for mode in ('singleton', 'request'):
        wrong = total = 0
        for round_index in range(3):
            urls = [f'{base}/lab/di/mutable?mode={mode}&user=u{round_index}-{request_index}&delayMs=5' for request_index in range(200)]
            responses, _ = parallel(urls)
            answered = [response for response in responses if 'correct' in response]
            wrong += sum(not response['correct'] for response in answered)
            total += len(answered)
        result[f'mutable_{mode}'] = {'requests': total, 'wrong_user_returned': wrong}
    return result


def probe_events(port):
    """Lab 07: 100 concurrent event + 100 direct changes and 20 rollbacks on a fresh product id; audit must be exactly 200."""
    base = f'http://127.0.0.1:{port}'
    product_id = int(time.time()) % 1_000_000 + 100_000
    before = call(f'{base}/lab/events/state?id={product_id}')
    urls = [f'{base}/lab/events/price-change?id={product_id}&cents=500&mode={"event" if request_index % 2 else "direct"}' for request_index in range(200)]
    responses, latencies_ms = parallel(urls, 'POST', workers=50)
    errors = sum('error' in response for response in responses)
    rollback_responses, _ = parallel([f'{base}/lab/events/price-change?id={product_id}&cents=777&mode=event&rollback=true' for _ in range(20)], 'POST', workers=20)
    end = time.time() + 15
    state = None
    while time.time() < end:
        state = call(f'{base}/lab/events/state?id={product_id}')
        if state['auditCount'] - before['auditCount'] >= 200 - errors:
            break
        time.sleep(0.5)
    time.sleep(1)
    state = call(f'{base}/lab/events/state?id={product_id}')
    return {'product': product_id, 'committed_changes': 200 - errors, 'request_errors': errors, 'audit_delta': state['auditCount'] - before['auditCount'],
            'rollbacks_sent': 20, 'rollback_http_errors': sum('error' in response for response in rollback_responses), 'final_cents': state['cents'],
            'rolled_back_price_visible': state['cents'] == 777, 'p50_ms': statistics.median(latencies_ms)}


def probe_pinning(port):
    base = f'http://127.0.0.1:{port}'
    result = {}
    for mode in ('synchronized', 'reentrant'):
        url = f'{base}/lab/threads/pinning?mode={mode}&tasks=100&sleepMs=50'
        for _ in range(3):
            call(url)
        runs = [call(url) for _ in range(10)]
        result[mode] = {'median_ms': statistics.median(run['elapsedMs'] for run in runs), 'min_ms': min(run['elapsedMs'] for run in runs),
                     'max_ms': max(run['elapsedMs'] for run in runs), 'carriers': runs[0]['carriers'], 'runtime': runs[0]['runtime']}
    return result


def probe_redis(port):
    """Lab 08: 50 concurrent misses on each of two instances (100 total) per mode; count loads in Redis."""
    port2 = PORT2[port]
    # Fallbacks to MySQL since startup, i.e. during the k6 runs of this phase (Redis errors or, for Jedis, pool waits > 500 ms).
    result = {'client_stats_after_k6': call(f'http://127.0.0.1:{port}/lab/redis/loads?id=1')}
    for mode in ('none', 'local', 'distributed'):
        loads, round_p50s = [], []
        for _ in range(5):
            call(f'http://127.0.0.1:{port}/lab/redis/reset?id=42', 'POST')
            urls = [f'http://127.0.0.1:{target_port}/lab/redis/product/42?mode={mode}' for target_port in (port, port2) for _ in range(50)]
            responses, latencies_ms = parallel(urls)
            loads.append(call(f'http://127.0.0.1:{port}/lab/redis/loads?id=42')['loads'])
            round_p50s.append(statistics.median(latencies_ms))
        result[mode] = {'requests_per_round': 100, 'instances': 2, 'loads_min': min(loads), 'loads_max': max(loads), 'loads': loads,
                     'client_p50_ms_median': statistics.median(round_p50s)}
    return result


def probe_ownership(port):
    """Lab 06: who disposes container-created objects? 100 objects per mode; counts created vs closed/disposed."""
    base = f'http://127.0.0.1:{port}'
    modes = {BACKENDS['spring']['port']: ('container', 'caller'), BACKENDS['jakarta']['port']: ('leak', 'destroy'), BACKENDS['dotnet']['port']: ('root', 'scope')}[port]
    result = {mode: call(f'{base}/lab/di/ownership?mode={mode}&n=100') for mode in modes}
    if port == BACKENDS['jakarta']['port']:
        result['background_plain'] = call(f'{base}/lab/di/background?mode=plain')
        result['background_activated'] = call(f'{base}/lab/di/background?mode=activated')
    return result


def probe_failure(port):
    """Lab 07: the audit side effect fails (failAudit=true) for 10 direct and 10 event changes on fresh products."""
    base = f'http://127.0.0.1:{port}'
    result = {}
    for mode in ('direct', 'event'):
        product_id = int(time.time() * 1000) % 1_000_000 + 3_000_000
        codes = []
        for attempt in range(10):
            try:
                call(f'{base}/lab/events/price-change?id={product_id}&cents={100 + attempt}&mode={mode}&failAudit=true', 'POST')
                codes.append(200)
            except urllib.error.HTTPError as error:
                codes.append(error.code)
        time.sleep(5)  # > outbox retry interval; after-commit listeners are long done
        state = call(f'{base}/lab/events/state?id={product_id}')
        result[mode] = {'http_status': sorted(set(codes)), 'price_committed': state['cents'] != -1, 'final_cents': state['cents'],
                     'audit_rows': state['auditCount'], 'outbox_pending': state.get('outboxPending')}
    return result


def probe_staleness(port, samples=5):
    """Lab 01: time from a committed rename until the cache serves it (journal refresh every 10 s, no manual refresh)."""
    base = f'http://127.0.0.1:{port}'
    delays_ms = []
    for sample_index in range(samples):
        name = f'Staleness {int(time.time() * 1000)}'
        body = json.dumps({'name': name}).encode()
        request = urllib.request.Request(f'{base}/api/products/77', data=body, method='PUT', headers={'Content-Type': 'application/json'})
        urllib.request.urlopen(request, timeout=30).read()
        renamed_at = time.perf_counter()
        while time.perf_counter() - renamed_at < 30:
            if call(f'{base}/api/products/77')['name'] == name:
                break
            time.sleep(0.05)
        delays_ms.append(round((time.perf_counter() - renamed_at) * 1000))
        time.sleep(1.7 * (sample_index + 1))  # de-correlate the samples from the 10 s refresh period
    return {'samples_ms': delays_ms, 'median_ms': statistics.median(delays_ms), 'max_ms': max(delays_ms), 'refresh_interval_s': 10}


def outage(base_url, kind):
    """Redis stopped (container gone: connection refused / name not resolvable) or paused (TCP still accepted, no
    replies): latency of the fallback path for 10 sequential and 50 concurrent requests, then the time until the
    client serves from Redis again."""
    redis_container = f'{PROJECT}-redis-1'
    url = f'{base_url}/lab/redis/product/42?mode=distributed'
    call(f'{base_url}/lab/redis/reset?id=42', 'POST')
    call(url)  # warm connection(s), value cached
    run_command(['docker', kind, redis_container], check=False, timeout=120)
    try:
        sequential = []
        for _ in range(10):
            started = time.perf_counter()
            response = call(url)
            sequential.append(((time.perf_counter() - started) * 1000, response['source'], response.get('error')))
        responses, latencies_ms = parallel([url] * 50)
        catalog_ok = call(f'{base_url}/api/products/42')['id'] == 42
    finally:
        run_command(['docker', {'stop': 'start', 'pause': 'unpause'}[kind], redis_container], check=False, timeout=120)
    restored_at = time.perf_counter()
    polls = 0
    recovered = None
    while time.perf_counter() - restored_at < 60:
        polls += 1
        try:
            if call(url, timeout=10)['source'] != 'db-fallback':
                recovered = round((time.perf_counter() - restored_at) * 1000)
                break
        except Exception:
            pass
        time.sleep(0.05)
    sequential_ms = [sample[0] for sample in sequential]
    return {'sequential_10': {'first_ms': round(sequential_ms[0], 1), 'median_ms': round(statistics.median(sequential_ms), 1), 'max_ms': round(max(sequential_ms), 1),
                              'sources': sorted({sample[1] for sample in sequential}), 'errors': sorted({str(sample[2]) for sample in sequential})},
            'concurrent_50': {'p50_ms': round(statistics.median(latencies_ms), 1), 'max_ms': round(max(latencies_ms), 1),
                              'sources': sorted({str(response.get('source', 'http-error')) for response in responses}), 'errors': sorted({str(response.get('error')) for response in responses})},
            'catalog_api_still_ok': catalog_ok, 'recovery_ms_after_restore': recovered, 'recovery_polls': polls}


def probe_redis2(port):
    """Lab 08: cross-instance consistency, explicit invalidation and Redis failure behaviour."""
    port2 = PORT2[port]
    first_base, second_base = f'http://127.0.0.1:{port}', f'http://127.0.0.1:{port2}'
    result = {}
    original = call(f'{first_base}/api/products/42')['name']

    def rename(name):
        request = urllib.request.Request(f'{first_base}/api/products/42', data=json.dumps({'name': name}).encode(), method='PUT', headers={'Content-Type': 'application/json'})
        urllib.request.urlopen(request, timeout=30).read()
    call(f'{first_base}/lab/redis/reset?id=42', 'POST')
    call(f'{first_base}/lab/redis/product/42')  # A loads and caches the old name
    new_name = f'Product 42 v{int(time.time())}'
    rename(new_name)  # DB write, no cache invalidation
    stale = json.loads(call(f'{second_base}/lab/redis/product/42')['value'])['name']
    call(f'{first_base}/lab/redis/invalidate?id=42', 'POST')
    fresh = json.loads(call(f'{second_base}/lab/redis/product/42')['value'])['name']
    result['consistency'] = {'db_value': new_name, 'instance_b_before_invalidate': stale, 'stale_read': stale != new_name,
                          'instance_b_after_invalidate': fresh, 'fresh_after_invalidate': fresh == new_name, 'ttl_s': 30}
    rename(original)
    call(f'{first_base}/lab/redis/reset?id=42', 'POST')
    result['redis_stopped'] = outage(first_base, 'stop')
    result['redis_paused'] = outage(first_base, 'pause')
    result['client'] = call(f'{first_base}/lab/redis/loads?id=42').get('client')
    return result


OUTAGE_KINDS = {
    # kind: (break Redis, restore_command Redis). DNS = whether the name `redis` still resolves during the outage.
    'stop': (['docker', 'stop', '{c}'], ['docker', 'start', '{c}']),  # container gone, DNS fails
    'pause': (['docker', 'pause', '{c}'], ['docker', 'unpause', '{c}']),  # DNS ok, TCP open, no replies
    'kill': (['docker', 'exec', '{c}', 'redis-cli', 'shutdown', 'nosave'], ['docker', 'exec', '-d', '{c}', 'redis-server']),  # DNS ok, connection refused
}


def percentile(values, percent):
    """Nearest-rank percentile."""
    values = sorted(values)
    return values[min(len(values) - 1, max(0, -(-percent * len(values) // 100) - 1))]


def distribution(values):
    return {'n': len(values), 'median_ms': round(statistics.median(values), 1), 'p95_ms': round(percentile(values, 95), 1), 'p99_ms': round(percentile(values, 99), 1),
            'min_ms': round(min(values), 1), 'max_ms': round(max(values), 1)}


def probe_outage(port, repetitions=5):
    """Lab 08: each outage kind `repetitions` times. Per repetition: 10 sequential + 50 concurrent requests while Redis is
    down, then poll every 50 ms after the restore command has returned until a response is served from Redis
    (recovery time). DB fallback queries = growth of the instance's fallback counter (each fallback is one MySQL
    query; the recovery polls are included). Connected clients are read from Redis after recovery."""
    base = f'http://127.0.0.1:{port}'
    url = f'{base}/lab/redis/product/42?mode=distributed'
    redis_container = f'{PROJECT}-redis-1'

    def run(command):
        run_command([part.format(c=redis_container) for part in command], check=False, timeout=120)

    def timed_call(url):
        started = time.perf_counter()
        try:
            response = call(url, timeout=30)
        except Exception as error:
            response = {'error_http': type(error).__name__}
        return response, (time.perf_counter() - started) * 1000
    result = {'client': call(f'{base}/lab/redis/loads?id=42')}
    for kind, (break_command, restore_command) in OUTAGE_KINDS.items():
        runs = []
        for _ in range(repetitions):
            call(f'{base}/lab/redis/reset?id=42', 'POST')
            call(url)
            time.sleep(0.5)
            fallbacks_before = call(f'{base}/lab/redis/loads?id=42')['fallbacks']
            run(break_command)
            try:
                sequential = [timed_call(url) for _ in range(10)]
                responses, latencies_ms = parallel([url] * 50)
            finally:
                run(restore_command)
            restored_at = time.perf_counter()
            polls = 0
            recovered = None
            while time.perf_counter() - restored_at < 60:
                polls += 1
                response, _ = timed_call(url)
                if response.get('source') in ('redis', 'loaded-or-waited'):
                    recovered = (time.perf_counter() - restored_at) * 1000
                    break
                time.sleep(0.05)
            fallbacks_after = call(f'{base}/lab/redis/loads?id=42')['fallbacks']
            info = run_command(['docker', 'exec', redis_container, 'redis-cli', 'info', 'clients'], check=False).stdout
            clients = next((int(line.split(':')[1]) for line in info.splitlines() if line.startswith('connected_clients:')), None)
            all_responses = [sample[0] for sample in sequential] + responses
            runs.append({'seq_ms': [sample[1] for sample in sequential], 'conc_ms': latencies_ms, 'recovery_ms': recovered, 'polls': polls,
                         'http_errors': sum(1 for response in all_responses if 'error_http' in response or 'error' in response and 'source' not in response),
                         'db_fallback_responses': sum(1 for response in all_responses if response.get('source') == 'db-fallback'),
                         'db_fallback_queries': fallbacks_after - fallbacks_before, 'exceptions': sorted({str(response.get('error')) for response in all_responses if response.get('error')}),
                         'connected_clients_after': clients})
            time.sleep(2)
        recovery_times = [run['recovery_ms'] for run in runs if run['recovery_ms'] is not None]
        result[kind] = {'repetitions': repetitions, 'requests_per_rep': 60,
                     'sequential': distribution([value for run in runs for value in run['seq_ms']]), 'first_request_ms': [round(run['seq_ms'][0], 1) for run in runs],
                     'concurrent_50': distribution([value for run in runs for value in run['conc_ms']]),
                     'recovery_ms': {'values': [round(value) for value in recovery_times], 'median': round(statistics.median(recovery_times)) if recovery_times else None,
                                     'min': round(min(recovery_times)) if recovery_times else None, 'max': round(max(recovery_times)) if recovery_times else None, 'not_recovered': repetitions - len(recovery_times)},
                     'http_error_rate': sum(run['http_errors'] for run in runs) / (60 * repetitions),
                     'db_fallback_responses': sum(run['db_fallback_responses'] for run in runs),
                     'db_fallback_queries_incl_polls': sum(run['db_fallback_queries'] for run in runs),
                     'exceptions': sorted({exception_name for run in runs for exception_name in run['exceptions']}),
                     'connected_clients_after': [run['connected_clients_after'] for run in runs]}
    return result


def probe_redis_regression(port):
    """Lab 08 regression checks after the v1.1.0 review:
    1. lock release is atomic: a stale owner (expired lease) must not delete the next owner's lock;
    2. product names with quotes, backslashes, control characters and non-ASCII survive the Redis and the DB-fallback
       path as valid JSON;
    3. single-flight under an outage: 50 concurrent `local` misses, Redis is frozen while the leader loads; every
       follower must fall back to MySQL (no HTTP 500 from a wrapped leader exception);
    4. `distributed` still loads once per round across both instances."""
    base = f'http://127.0.0.1:{port}'
    second_base = f'http://127.0.0.1:{PORT2[port]}'
    redis_container = f'{PROJECT}-redis-1'
    result = {}
    result['lock_release'] = call(f'{base}/lab/redis/lock-check?id=42', 'POST')

    def rename(name):
        request = urllib.request.Request(f'{base}/api/products/42', data=json.dumps({'name': name}).encode(), method='PUT',
                                     headers={'Content-Type': 'application/json'})
        urllib.request.urlopen(request, timeout=30).read()
    original = call(f'{base}/api/products/42')['name']
    tricky = 'Laptop "Pro" \\ 15″\ttab\nline üß€'
    try:
        rename(tricky)
        call(f'{base}/lab/redis/reset?id=42', 'POST')
        via_redis = call(f'{base}/lab/redis/product/42?mode=distributed')
        cached = call(f'{second_base}/lab/redis/product/42?mode=distributed')  # second instance reads the cached JSON
        run_command(['docker', 'pause', redis_container], check=False, timeout=60)
        try:
            via_db = call(f'{base}/lab/redis/product/42?mode=distributed')
        finally:
            run_command(['docker', 'unpause', redis_container], check=False, timeout=60)

        def has_tricky_name(response):
            try:
                return json.loads(response['value'])['name'] == tricky
            except Exception:
                return False
        result['json_special_characters'] = {'loaded_ok': has_tricky_name(via_redis), 'cached_ok': has_tricky_name(cached) and cached['source'] == 'redis',
                                          'db_fallback_ok': has_tricky_name(via_db) and via_db['source'] == 'db-fallback'}
    finally:
        rename(original)
        time.sleep(1)

    rounds = []
    for _ in range(3):
        call(f'{base}/lab/redis/reset?id=42', 'POST')
        time.sleep(0.5)
        urls = [f'{base}/lab/redis/product/42?mode=local'] * 50
        holder = {}

        def fire():
            holder['r'] = parallel(urls, workers=50)
        firing_thread = threading.Thread(target=fire)
        firing_thread.start()
        time.sleep(0.05)  # leader is inside its 100 ms load
        run_command(['docker', 'pause', redis_container], check=False, timeout=60)
        firing_thread.join()
        run_command(['docker', 'unpause', redis_container], check=False, timeout=60)
        responses, latencies_ms = holder['r']
        rounds.append({'http_errors': sum('error' in response and 'source' not in response for response in responses),
                       'sources': dict(collections.Counter(str(response.get('source')) for response in responses)),
                       'fallback_p50_ms': round(statistics.median([latency for response, latency in zip(responses, latencies_ms) if response.get('source') == 'db-fallback'] or [0]), 1)})
        time.sleep(1.5)
    result['single_flight_outage'] = rounds

    loads = []
    for _ in range(3):
        call(f'{base}/lab/redis/reset?id=42', 'POST')
        parallel([f'{instance_base}/lab/redis/product/42?mode=distributed' for instance_base in (base, second_base) for _ in range(50)])
        loads.append(call(f'{base}/lab/redis/loads?id=42')['loads'])
    result['distributed_loads'] = loads
    result['passed'] = (result['lock_release'].get('correct') is True and all(result['json_special_characters'].values())
                     and all(round_result['http_errors'] == 0 for round_result in rounds) and loads == [1, 1, 1])
    return result


def probe_correctness(port):
    base = f'http://127.0.0.1:{port}'
    result = {}
    runs = [call(f'{base}/lab/concurrency/reserve?mode=unsafe&stock=100&requests=200', 'POST') for _ in range(30)]
    result['reserve_unsafe'] = {'runs': 30, 'incorrect': sum(not run['correct'] for run in runs), 'max_accepted': max(run['accepted'] for run in runs),
                             'min_remaining': min(run['remaining'] for run in runs)}
    for mode in ('lock', 'atomic'):
        runs = [call(f'{base}/lab/concurrency/reserve?mode={mode}&stock=100&requests=200', 'POST') for _ in range(30)]
        result[f'reserve_{mode}'] = {'runs': 30, 'incorrect': sum(not run['correct'] for run in runs)}
    for single in ('false', 'true'):
        for request_count in (32, 100):
            loads = [call(f'{base}/lab/resources/stampede?single={single}&requests={request_count}')['loads'] for _ in range(10)]
            result[f'stampede_single_{single}_{request_count}'] = {'requests': request_count, 'loads_min': min(loads), 'loads_max': max(loads)}
    for request_count in (32, 100):
        pool_runs = [call(f'{base}/lab/resources/pool?requests={request_count}&permits=5') for _ in range(5)]
        result[f'pool_{request_count}_permits5'] = {'peak_max': max(run['peak'] for run in pool_runs), 'rejected_min': min(run['rejected'] for run in pool_runs), 'rejected_max': max(run['rejected'] for run in pool_runs)}
    shared_first = call(f'{base}/lab/di/instances?mode=shared')
    shared_second = call(f'{base}/lab/di/instances?mode=shared')
    request_first = call(f'{base}/lab/di/instances?mode=request')
    request_second = call(f'{base}/lab/di/instances?mode=request')
    result['di'] = {'shared_same_id': shared_first['id'] == shared_second['id'], 'request_distinct_id': request_first['id'] != request_second['id']}
    return result


def probe_cpu(port, warmup_calls=5, measured_calls=15, count=100000, rounds=500):
    base = f'http://127.0.0.1:{port}'
    result = {}
    for label, query in [('sequential', 'sequential?'), *[(f'parallel-{workers}', f'parallel?workers={workers}&') for workers in (2, 4, 8)]]:
        url = f'{base}/lab/cpu/{query}count={count}&rounds={rounds}'
        for _ in range(warmup_calls):
            call(url)
        samples = [call(url) for _ in range(measured_calls)]
        elapsed_ms = sorted(float(sample['elapsedNs']) / 1e6 for sample in samples)
        result[label] = {'median_ms': statistics.median(elapsed_ms), 'min_ms': elapsed_ms[0], 'max_ms': elapsed_ms[-1], 'checksum': samples[0]['checksum'],
                      'checksums_equal': len({sample['checksum'] for sample in samples}) == 1, 'processors': samples[0]['processors']}
    result['all_checksums_equal'] = len({probe_value['checksum'] for probe_value in result.values() if isinstance(probe_value, dict)}) == 1
    return result

# ---- report ----------------------------------------------------------------------------------------
def format_number(value, decimals=1):
    return 'n/a' if value is None else (f'{value:.{decimals}f}' if isinstance(value, (int, float)) else str(value))


def write_report(run_dir, metadata, results):
    lines = ['# HTTP benchmark report — measured local results', '',
         'Indicative measurements of these lab implementations on one workstation. Not universal framework rankings.', '',
         f'- Run: `{run_dir.name}`  ', f'- Host: {metadata["processor"]}, {metadata["logical_cpu_count"]} logical CPUs, {metadata["os"]}  ',
         f'- Backend container quota: `cpus` per phase (default 4), `mem_limit` 2g. k6 {K6_IMAGE} in a container on the Compose network.  ',
         '- Each k6 row: constant-arrival-rate, 10 s unreported warm-up, then the measured duration. Latency in ms. Container CPU/memory sampled once mid-run.', '']
    lines += ['## Runtime identification', '', '| Phase | /lab/threads/info |', '|---|---|']
    for phase_result in results:
        lines.append(f'| {phase_result["id"]} | `{json.dumps(phase_result.get("info"))}` |')
    lines += ['', '## k6 results', '', '| Phase | Experiment | Lab | Target rps | Achieved rps | p50 | p95 | p99 | max | Failed | Dropped | Max VUs | CPU | Memory |',
          '|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|']
    for phase_result in results:
        for entry in phase_result['k6']:
            result = entry['result'] or {}
            if 'error' in result:
                lines.append(f'| {phase_result["id"]} | {entry["id"]} | {entry["lab"]} | {entry["rate"]} | ERROR: {result["error"][:120]} |||||||||')
                continue
            container_stats = result.get('container', {})
            lines.append(f'| {phase_result["id"]} | {entry["id"]} | {entry["lab"]} | {entry["rate"]} | {format_number(result["rps"])} | {format_number(result["p50"],2)} | {format_number(result["p95"],2)} | {format_number(result["p99"],2)} | {format_number(result["max"],1)} | '
                     f'{format_number((result["failed_rate"] or 0)*100,2)}% | {result["dropped"]} | {format_number(result["vus_max"],0)} | {container_stats.get("cpu","n/a")} | {container_stats.get("mem","n/a")} |')
    groups = {}
    for phase_result in results:
        for entry in phase_result['k6']:
            if entry.get('rep') and 'error' not in (entry['result'] or {}):
                groups.setdefault((phase_result['id'], entry['id'], entry['lab'], entry['rate']), []).append(entry['result'])
    if groups:
        lines += ['', '## Repeatability — median [min – max] over repetitions', '',
              '| Phase | Experiment | Lab | Target rps | n | Achieved rps | p50 ms | p99 ms | Dropped | Failed % |', '|---|---|---|---:|---:|---|---|---|---|---|']

        def median_range(values, decimals=1):
            values = [value for value in values if value is not None]
            return f'{format_number(statistics.median(values), decimals)} [{format_number(min(values), decimals)} – {format_number(max(values), decimals)}]' if values else 'n/a'
        for (phase_id, experiment_id, lab, rate), repeat_results in groups.items():
            lines.append(f'| {phase_id} | {experiment_id} | {lab} | {rate} | {len(repeat_results)} | {median_range([run_result["rps"] for run_result in repeat_results])} | {median_range([run_result["p50"] for run_result in repeat_results], 2)} | {median_range([run_result["p99"] for run_result in repeat_results], 2)} | '
                     f'{median_range([run_result["dropped"] for run_result in repeat_results], 0)} | {median_range([(run_result["failed_rate"] or 0) * 100 for run_result in repeat_results], 2)} |')
    for key, title in (('di2', 'DI captive / mutable state (Lab 06)'), ('events', 'Transactional events (Lab 07)'), ('pinning', 'Virtual-thread pinning (Lab 04)'), ('redis', 'Redis shared cache stampede (Lab 08)'), ('redis2', 'Redis consistency and outage (Lab 08)')):
        rows = [(phase_result, phase_result[key]) for phase_result in results if phase_result.get(key)]
        if rows:
            lines += ['', f'## Probe: {title}', '']
            for phase_result, probe_result in rows:
                lines += [f'### {phase_result["id"]}', '', '```json', json.dumps(probe_result, indent=1), '```', '']
    cpu_rows = [(phase_result, phase_result['cpu']) for phase_result in results if phase_result.get('cpu') and 'error' not in phase_result['cpu']]
    if cpu_rows:
        lines += ['', '## CPU probe (Lab 05) — elapsed ms per request, median of 15 after 5 warm-ups (count=100000, rounds=500)', '',
              '| Phase | CPU quota | Visible processors | sequential | parallel-2 | parallel-4 | parallel-8 | Speed-up 8 vs seq | Checksums equal |', '|---|---:|---:|---:|---:|---:|---:|---:|---|']
        for phase_result, cpu_result in cpu_rows:
            lines.append(f'| {phase_result["id"]} | {phase_result["cpus"]} | {cpu_result["sequential"]["processors"]} | ' + ' | '.join(format_number(cpu_result[column]["median_ms"], 1) for column in ('sequential', 'parallel-2', 'parallel-4', 'parallel-8')) +
                     f' | {cpu_result["sequential"]["median_ms"]/cpu_result["parallel-8"]["median_ms"]:.2f}x | {cpu_result["all_checksums_equal"]} |')
    correctness_rows = [(phase_result, phase_result['correctness']) for phase_result in results if phase_result.get('correctness')]
    if correctness_rows:
        lines += ['', '## Correctness probes (Labs 02, 06, 08)', '']
        for phase_result, correctness in correctness_rows:
            lines += [f'### {phase_result["id"]}', '', '```json', json.dumps(correctness, indent=1), '```', '']
    lines += ['', 'Raw k6 summaries (`*.json`), `probes.json` and `environment.json` are stored next to this report.']
    (run_dir / 'REPORT.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--only', default='', help='comma-separated phase ids (prefix match)')
    parser.add_argument('--list', action='store_true')
    parser.add_argument('--note', default='')
    args = parser.parse_args()
    phases = [phase_spec for phase_spec in PHASES if not args.only or any(phase_spec['id'].startswith(prefix) for prefix in args.only.split(','))]
    if args.list:
        for phase_spec in phases:
            print(phase_spec['id'], '-', phase_spec['title'], '-', [experiment['id'] for experiment in phase_spec['experiments']], phase_spec['probes'])
        return
    run_dir = ROOT / 'reports' / 'http-runs' / datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    run_dir.mkdir(parents=True)
    metadata = {'utc': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'os': platform.platform(), 'processor': args.note or platform.processor(),
            'logical_cpu_count': os.cpu_count(), 'docker': run_command(['docker', 'version', '--format', '{{.Server.Version}}'], check=False).stdout.strip(),
            'k6_image': K6_IMAGE, 'phases': [phase_spec['id'] for phase_spec in phases], 'status': 'running',
            'git_commit': run_command(['git', 'rev-parse', 'HEAD'], check=False).stdout.strip(),
            'git_dirty_files': len([line for line in run_command(['git', 'status', '--porcelain'], check=False).stdout.splitlines() if line.strip()]),
            'workload': {'products': 100000, 'warmup': '10 s (30 s for >= 1000 req/s), one per experiment', 'measure': 'per experiment, usually 30 s',
                         'executor': 'k6 constant-arrival-rate', 'backend_limits': 'cpus per phase (default 4), mem_limit 2g',
                         'upstream_mock': '100/200/300 ms', 'repetitions': {phase_spec['id']: phase_spec.get('repeat', 1) for phase_spec in phases}}}
    (run_dir / 'environment.json').write_text(json.dumps(metadata, indent=2))
    run_command(['docker', 'pull', '-q', K6_IMAGE], check=False, timeout=600)
    results = []
    try:
        for phase_spec in phases:
            print(f'== {phase_spec["id"]}', flush=True)
            env, info = start(phase_spec)
            port = BACKENDS[phase_spec['backend']]['port']
            phase_result = {'id': phase_spec['id'], 'title': phase_spec['title'], 'cpus': phase_spec['cpus'], 'env': phase_spec['env'], 'info': info, 'k6': []}
            repetitions = phase_spec.get('repeat', 1)
            for experiment in phase_spec['experiments']:
                settle(port)
                run_k6(phase_spec, experiment, run_dir, measured=False)  # one warm-up per experiment, then `repetitions` measured runs
                for repetition in range(1, repetitions + 1):
                    if repetition > 1:
                        settle(port)
                    result = run_k6(phase_spec, experiment, run_dir, repetition=repetition if repetitions > 1 else None)
                    result['settled_after'] = settle(port)
                    print(f'   {experiment["id"]}{f" r{repetition}" if repetitions > 1 else ""}: {json.dumps(result)}', flush=True)
                    phase_result['k6'].append({**experiment, 'rep': repetition if repetitions > 1 else None, 'result': result})
            settle(port)
            probes = {'correctness': probe_correctness, 'cpu': probe_cpu, 'di2': probe_di2, 'events': probe_events, 'pinning': probe_pinning, 'redis': probe_redis,
                      'ownership': probe_ownership, 'failure': probe_failure, 'staleness': probe_staleness, 'redis2': probe_redis2,
                      'outage': probe_outage, 'redis_regression': probe_redis_regression}
            for name in phase_spec['probes']:
                try:
                    phase_result[name] = probes[name](port)
                except Exception as error:
                    phase_result[name] = {'error': repr(error)}
                print(f'   probe {name}: {json.dumps(phase_result[name])[:400]}', flush=True)
            results.append(phase_result)
            (run_dir / 'probes.json').write_text(json.dumps(results, indent=1))
            write_report(run_dir, metadata, results)
        metadata['status'] = 'completed'
    except BaseException as error:
        metadata['status'] = f'failed: {error}'
        raise
    finally:
        metadata['finished_utc'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        (run_dir / 'environment.json').write_text(json.dumps(metadata, indent=2))
        if results:
            write_report(run_dir, metadata, results)
        print(run_dir / 'REPORT.md')


if __name__ == '__main__':
    main()
