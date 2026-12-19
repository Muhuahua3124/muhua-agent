"""muhua-meet 同域 API。开发时由 Vite 转发 /api。"""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from flask import Flask, Response, abort, g, request
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

import config

SCHEMA = '''
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(
 id TEXT PRIMARY KEY, name TEXT, email TEXT UNIQUE, createdAt TEXT, password_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
 digest TEXT PRIMARY KEY, user_id TEXT REFERENCES users(id), expires INTEGER);
CREATE TABLE IF NOT EXISTS conversations(
 id TEXT PRIMARY KEY, owner TEXT REFERENCES users(id), title TEXT, createdAt TEXT, updatedAt TEXT);
CREATE INDEX IF NOT EXISTS recent ON conversations(owner, updatedAt DESC);
CREATE TABLE IF NOT EXISTS messages(
 id TEXT PRIMARY KEY, conversation TEXT REFERENCES conversations(id) ON DELETE CASCADE,
 role TEXT, content TEXT, createdAt TEXT);
CREATE INDEX IF NOT EXISTS history ON messages(conversation);
'''


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def database():
    if 'db' not in g:
        g.db = connect(g.path)
    return g.db


def field(key, maximum, minimum=1):
    body = request.get_json(silent=True)
    value = body.get(key) if isinstance(body, dict) else None
    if isinstance(value, str):
        if key != 'password':
            value = value.strip()
        if minimum <= len(value) <= maximum:
            return value
    abort(400, f'请检查{dict(name="昵称", email="邮箱", password="密码", content="消息")[key]}，长度应为 {minimum} 至 {maximum} 个字符')


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def sign_in(user):
    token = secrets.token_urlsafe(32)
    with database() as db:
        db.execute('DELETE FROM sessions WHERE expires<=?', (time.time(),))
        db.execute('INSERT INTO sessions VALUES (?,?,?)', (digest(token), user['id'], int(time.time()) + 7*86400))
    return {'token': token, 'user': user}


def history(db, cid):
    rows = db.execute('SELECT id,role,content,createdAt FROM messages WHERE conversation=? ORDER BY rowid', (cid,))
    return [dict(row) for row in rows]


@lru_cache(maxsize=1)
def web_agent():
    from agent import build_agent
    return build_agent()


def generate(messages):
    from agent import _text_of
    from langchain_core.messages import AIMessageChunk
    for chunk, metadata in web_agent().stream({'messages': messages}, stream_mode='messages'):
        if isinstance(chunk, AIMessageChunk) and metadata.get('langgraph_node') == 'model':
            text = _text_of(chunk)
            if text:
                yield text


def event(kind, **payload):
    return 'data: ' + json.dumps({'type': kind, **payload}, ensure_ascii=False) + '\n\n'


def stream(path, cid, owner, revision, previous, content, responder):
    # 仅回放当前会话的公开消息，不向模型传递账号、工具日志或数据库 ID。
    messages = [{'role': m['role'], 'content': m['content']} for m in previous]
    messages.append({'role': 'user', 'content': content})
    started = now()
    parts = []
    try:
        for part in responder(messages):
            parts.append(part)
            yield event('delta', text=part)
        answer = ''.join(parts)
        if not answer.strip():
            raise ValueError('empty reply')
        reply = dict(id=uuid4().hex, role='assistant', content=answer, createdAt=now())
        # 模型生成期间不持有写锁；删除或并发更新后不写入过期回复。
        with closing(connect(path)) as db, db:
            changed = db.execute('''UPDATE conversations SET updatedAt=?,
                title=CASE WHEN title='' THEN ? ELSE title END
                WHERE id=? AND owner=? AND updatedAt=?''',
                (reply['createdAt'], ' '.join(content.split())[:24], cid, owner, revision))
            if changed.rowcount != 1:
                raise LookupError('conversation changed')
            db.executemany('INSERT INTO messages VALUES (?,?,?,?,?)', [
                (uuid4().hex, cid, 'user', content, started),
                (reply['id'], cid, reply['role'], answer, reply['createdAt'])])
    except LookupError:
        yield event('error', error='会话已变更，请刷新后重试')
    except Exception as exc:
        app_log = __import__('logging').getLogger(__name__)
        app_log.warning('对话失败: %s', type(exc).__name__)
        yield event('error', error='回复失败，请检查模型配置或稍后重试')
    else:
        yield event('done', message=reply)
    yield 'data: [DONE]\n\n'


def create_app(path=None, responder=None):
    app = Flask(__name__)
    app.config['MAX_CONTENT_LENGTH'] = 256 * 1024
    path = Path(path or os.getenv('MEET_DB_PATH') or Path(__file__).with_name('meet.sqlite')).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db:
        db.executescript(SCHEMA)

    @app.teardown_appcontext
    def close_db(_error):
        if 'db' in g:
            g.db.close()

    @app.errorhandler(HTTPException)
    def error(exc):
        hints = {405: '请求方法不支持', 413: '请求内容过大', 500: '服务暂时不可用'}
        return {'error': hints.get(exc.code, exc.description)}, exc.code

    @app.before_request
    def authenticate():
        g.path = path
        if request.endpoint in ('register', 'login'):
            return
        if not request.endpoint:
            abort(404, '接口不存在')
        scheme, _, token = request.headers.get('Authorization', '').partition(' ')
        if scheme.lower() != 'bearer' or not token:
            abort(401, '请先登录')
        g.digest = digest(token)
        row = database().execute('''SELECT id,name,email,createdAt FROM users JOIN sessions ON id=user_id
                                  WHERE digest=? AND expires>?''', (g.digest, time.time())).fetchone()
        if not row:
            abort(401, '登录已失效，请重新登录')
        g.user = dict(row)

    @app.post('/api/auth/register')
    def register():
        email = field('email', 120).lower()
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
            abort(400, '邮箱格式不正确')
        user = dict(id=uuid4().hex, name=field('name', 24, 2), email=email, createdAt=now())
        password_hash = generate_password_hash(field('password', 72, 8))
        try:
            with database() as db:
                db.execute('INSERT INTO users VALUES (:id,:name,:email,:createdAt,:hash)', {**user, 'hash': password_hash})
        except sqlite3.IntegrityError:
            abort(409, '该邮箱已注册')
        return sign_in(user)

    @app.post('/api/auth/login')
    def login():
        email, password = field('email', 120).lower(), field('password', 72)
        row = database().execute('SELECT * FROM users WHERE email=?', (email,)).fetchone()
        if not row or not check_password_hash(row['password_hash'], password):
            abort(401, '邮箱或密码不正确')
        return sign_in({key: row[key] for key in ('id', 'name', 'email', 'createdAt')})

    @app.get('/api/auth/me')
    def me():
        return {'user': g.user}

    @app.post('/api/auth/logout')
    def logout():
        with database() as db:
            db.execute('DELETE FROM sessions WHERE digest=?', (g.digest,))
        return {'ok': True}

    @app.route('/api/chat/conversations', methods=['GET', 'POST'])
    def conversations():
        owner = g.user['id']
        if request.method == 'POST':
            stamp = now()
            item = dict(id=uuid4().hex, title='', createdAt=stamp, updatedAt=stamp)
            with database() as db:
                db.execute('INSERT INTO conversations VALUES (?,?,?,?,?)', (item['id'], owner, '', stamp, stamp))
            return item
        rows = database().execute('SELECT id,title,createdAt,updatedAt FROM conversations WHERE owner=? ORDER BY updatedAt DESC', (owner,))
        return {'items': [dict(row) for row in rows]}

    @app.delete('/api/chat/conversations/<cid>')
    def delete(cid):
        with database() as db:
            if not db.execute('DELETE FROM conversations WHERE id=? AND owner=?', (cid, g.user['id'])).rowcount:
                abort(404, '会话不存在')
        return {'ok': True}

    @app.route('/api/chat/conversations/<cid>/messages', methods=['GET', 'POST'])
    def messages(cid):
        owner = g.user['id']
        row = database().execute('SELECT updatedAt FROM conversations WHERE id=? AND owner=?', (cid, owner)).fetchone()
        if not row:
            abort(404, '会话不存在')
        previous = history(database(), cid)
        if request.method != 'POST':
            return {'items': previous}
        content = field('content', 16000)
        if responder is None and not config.LLM_API_KEY:
            abort(503, '对话服务尚未配置模型密钥，请联系站点管理员')
        return Response(stream(path, cid, owner, row['updatedAt'], previous, content, responder or generate),
                        mimetype='text/event-stream', headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    return app


if __name__ == '__main__':
    create_app().run(host='127.0.0.1', port=8787, threaded=True)
