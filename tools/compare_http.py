"""Smoke contract checks against exactly one running edition; no performance ranking."""
import argparse
import json
import urllib.request
import urllib.error
import time
parser = argparse.ArgumentParser()
parser.add_argument('--url', default='http://localhost:8080')
args = parser.parse_args()
base = args.url.rstrip('/')


def call(path, method='GET', body=None):
    request = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=120) as response:
        data = response.read()
        return json.loads(data) if data else None


for attempt in range(60):
    try:
        page = call('/api/products?page=2&size=10')
        break
    except Exception:
        if attempt == 59:
            raise
        time.sleep(2)
assert len(page['items']) == 10 and page['items'][0]['id'] == 11
for mode in ['atomic', 'lock']:
    assert call('/lab/concurrency/reserve?mode=' + mode + '&stock=100&requests=200', 'POST')['correct']
sequential = call('/lab/cpu/sequential?count=10000&rounds=100')
parallel = call('/lab/cpu/parallel?count=10000&rounds=100&workers=4')
assert sequential['checksum'] == parallel['checksum']
assert call('/lab/resources/stampede?single=true')['loads'] == 1
assert call('/lab/resources/pool?permits=5')['peak'] <= 5
assert len(call('/lab/io/concurrent')) == 3
assert call('/lab/di/instances?mode=shared')['id'] == call('/lab/di/instances?mode=shared')['id']
assert call('/lab/di/instances?mode=request')['id'] != call('/lab/di/instances?mode=request')['id']
# Lab 06 extensions: captive dependency keeps one id; the fresh variant creates new ones; request-scoped user is correct.
fresh = 'scoped' if call('/lab/threads/info').get('threadPool') is not None else 'provider'
assert call('/lab/di/captive?mode=captured')['id'] == call('/lab/di/captive?mode=captured')['id']
assert call(f'/lab/di/captive?mode={fresh}')['id'] != call(f'/lab/di/captive?mode={fresh}')['id']
assert call('/lab/di/mutable?mode=request&user=smoke')['correct']
# Lab 08 real pool and Lab 07 transactional events (rollback must not leave an audit row or price behind).
assert call('/lab/resources/db?pool=5&ms=5')['pool'] == 5
event_product_id = int(time.time()) % 1000000 + 2000000
before = call(f'/lab/events/state?id={event_product_id}')['auditCount']
call(f'/lab/events/price-change?id={event_product_id}&cents=10&mode=direct', 'POST')
call(f'/lab/events/price-change?id={event_product_id}&cents=20&mode=event', 'POST')
try:
    call(f'/lab/events/price-change?id={event_product_id}&cents=99&mode=event&rollback=true', 'POST')
    raise AssertionError('rollback must fail')
except urllib.error.HTTPError as error:
    assert error.code == 500
for _ in range(20):
    state = call(f'/lab/events/state?id={event_product_id}')
    if state['auditCount'] - before == 2:
        break
    time.sleep(.25)
assert state['auditCount'] - before == 2 and state['cents'] == 20, state


def refresh():
    for attempt in range(20):
        try:
            return call('/lab/cache/refresh', 'POST')
        except urllib.error.HTTPError as error:
            if error.code != 409:
                raise
            time.sleep(.5)
    raise RuntimeError('refresh busy')


created = call('/api/products', 'POST', {'name': 'Null timestamp smoke'})
created_id = created['id']
refresh()
assert call(f'/api/products/{created_id}')['name'] == 'Null timestamp smoke'
call(f'/api/products/{created_id}', 'DELETE')
refresh()
print('PASS: HTTP pagination, stock, checksum, single-flight, pool, I/O, DI (lifetime, captive, mutable), DB pool, transactional events, null insert')
