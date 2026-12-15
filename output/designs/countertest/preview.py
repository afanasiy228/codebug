"""Run locally with .venv/bin/python output/designs/countertest/preview.py."""
from pathlib import Path
import json
import math
import sys
import tempfile
import threading
import time

from flask import Flask, abort, jsonify, request, send_from_directory

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]
sys.path.insert(0, str(PROJECT))
from counterexamples import run_program, completed

app = Flask(__name__, static_folder=None)
app.config['MAX_CONTENT_LENGTH'] = 5_000_000
tasks = {t['id']: t for t in json.loads((HERE / 'tasks.json').read_text())}
history = []
deadline = 0
lock = threading.Lock()
slots = threading.BoundedSemaphore(2)


def require(ok):
    if not ok:
        raise ValueError


def reference(key, data):
    if key == 'first':
        lines = data.strip().splitlines()
        require(len(lines) == 2 and lines[0].strip().isdigit())
        n = int(lines[0])
        values = lines[1].split()
        require(1 <= n <= 1000001 and len(values) == n and all(x in ('0', '1') for x in values))
        return values.index('1') + 1 if '1' in values else -1
    require(len(data) <= 50000)
    rows = [list(map(int, line.split())) for line in data.strip().splitlines()]
    require(rows and rows[0] and all(c in '0123456789- \r\n\t' for c in data))
    n = rows[0][0]
    if key == '1607B':
        require(len(rows) == 1 and len(rows[0]) == 2)
        x, jumps = rows[0]
        require(abs(x) <= 10**14 and 0 <= jumps <= 10**14)
        for step in range(jumps - jumps % 4 + 1, jumps + 1):
            x += step if x % 2 else -step
        return x
    require(len(rows[0]) == 1 and n >= 1)
    if key == '1619B':
        require(len(rows) == 1 and n <= 10**9)
        return math.isqrt(n) + sum(x**3 <= n and math.isqrt(x)**2 != x for x in range(2, 1001))
    if key == '1620E':
        require(n <= 500 and len(rows) == n + 1)
        out = []
        for op in rows[1:]:
            require(op and op[0] in (1, 2) and len(op) == op[0] + 1)
            require(all(1 <= x <= 500000 for x in op[1:]))
            if op[0] == 1:
                out.append(op[1])
            else:
                out = [op[2] if x == op[1] else x for x in out]
        require(out)
        return ' '.join(map(str, out))
    limit, low, high = {
        '1591A': (100, 0, 1), '1579E2': (200, -10**9, 10**9),
        '1591D': (200, 1, n), '1579G': (30, 1, 100), '1591F': (200, 1, 10**9)
    }[key]
    require(n <= limit and len(rows) == 2 and len(rows[1]) == n)
    a = rows[1]
    require(all(low <= x <= high for x in a))
    if key == '1591A':
        height = 1
        for i, x in enumerate(a):
            if x:
                height += 5 if i and a[i-1] else 1
            elif i and not a[i-1]:
                return -1
        return height
    if key == '1579E2':
        return sum(min(sum(y < x for y in a[:i]), sum(y > x for y in a[:i])) for i, x in enumerate(a))
    if key == '1591D':
        odd = sum(y > x for i, x in enumerate(a) for y in a[:i]) % 2
        return 'NO' if odd and len(set(a)) == n else 'YES'
    if key == '1579G':
        states = {0: 0}
        for d in a:
            nxt = {}
            for pos, width in states.items():
                for x in (pos - d, pos + d):
                    p = max(x, 0)
                    nxt[p] = min(nxt.get(p, 10**9), max(width, x) - min(0, x))
            states = nxt
        return min(states.values())
    dp = [1]
    for i in range(n):
        low = a[i]
        total = 0
        for j in range(i, -1, -1):
            low = min(low, a[j])
            total += (-1)**(i-j) * dp[j] * low
        dp.append(total % 998244353)
    return dp[-1]


@app.get('/')
@app.get('/<name>')
def page(name='train.html'):
    if name in ('site-shell.css', 'theme-dark.css', 'logo.png', 'training-background.js', 'training-grain.svg'):
        return send_from_directory(PROJECT, name)
    if name in ('train.html', 'problem.html', 'counter.css', 'split.js', 'catalog.js', 'menu.js', 'problem.js'):
        return send_from_directory(HERE, name)
    abort(404)


@app.get('/catalog')
def catalog():
    debug = []
    for path in (PROJECT.parent / 'taskscodebug/debug').glob('*/problem.json'):
        item = json.loads(path.read_text())
        if item.get('verificationStatus','approved') == 'approved' and item.get('visibility','public') == 'public':
            debug.append({k:item.get(k) for k in ('id','title','difficulty','language','kinds','mainTag')})
    return jsonify(debug=sorted(debug,key=lambda t:t['id']), tasks=list(tasks.values()))


@app.get('/state')
def state():
    with lock:
        return jsonify(history=history, wait=max(0, deadline-time.monotonic()))


def check(key, payload, submit, tmp):
    if 'generator' in payload:
        require(submit and isinstance(payload['generator'],str) and len(payload['generator']) <= 64000)
        result = run_program(tmp/'generator',payload['generator'],'cpp','',5)
        if not completed(result):
            return {'message':'Ошибка генератора C++17. Проверьте код и лимит времени.'}
        data = result.stdout
    else:
        data = payload.get('input')
    require(isinstance(data,str) and len(data.encode()) <= 2097152)
    expected = str(reference(key,data))
    result = run_program(tmp/'solution', tasks[key]['code'], 'cpp', data, 4)
    if not completed(result):
        return {'message':'Не удалось выполнить решение. Проверьте Docker.'}
    output = result.stdout.strip()
    if not submit:
        return {'message':output}
    if expected.split() == output.split():
        return {'message':'Ответы совпали', 'accepted':False}
    return {'message':'Контрпример найден', 'accepted':True, 'actual':output,'expected':expected}


@app.post('/<action>/<key>')
def execute(action,key):
    global deadline
    if action not in ('run','submit') or key not in tasks:
        abort(404)
    if request.host != '127.0.0.1:8765' or request.headers.get('Origin') != request.host_url.rstrip('/'):
        abort(403)
    payload = request.get_json()
    if not isinstance(payload,dict) or set(payload) not in ({'input'},{'generator'}):
        abort(400)
    submit = action == 'submit'
    if not submit and 'generator' in payload:
        abort(400)
    if not slots.acquire(False):
        return jsonify(message='Компилятор занят. Повторите запуск.'),503
    try:
        if submit:
            with lock:
                now = time.monotonic()
                if deadline > now:
                    return jsonify(wait=deadline-now,message='Подождите до следующей посылки.'),429
                deadline = now + 30
        try:
            with tempfile.TemporaryDirectory(dir=PROJECT/'.codebug_work') as tmp:
                result = check(key,payload,submit,Path(tmp))
        except ValueError:
            result = {'message':'Некорректный ввод. Проверьте формат и ограничения.'}
        if submit:
            with lock:
                history.insert(0,dict(id=key, time=time.strftime('%H:%M:%S'),
                    mode='C++17' if 'generator' in payload else 'Тест', **result))
        return jsonify(result)
    finally:
        slots.release()


if __name__ == '__main__':
    (PROJECT/'.codebug_work').mkdir(exist_ok=True)
    app.run(host='127.0.0.1', port=8765)
