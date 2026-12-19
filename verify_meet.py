"""Run from LangChain with Node on PATH or MEET_NODE set. No external model calls."""
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from werkzeug.serving import make_server

import agent
import app
import config


class LocalModel(FakeListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self

    def _stream(self, messages, **kwargs):
        expected = ['你好'] if self.i == 0 else ['你好', '第一轮', '继续']
        assert [m.content for m in messages if m.type != 'system'] == expected
        yield from super()._stream(messages, **kwargs)


CLIENT = '''
import {createServer} from 'vite'
import assert from 'node:assert/strict'
const server = await createServer({server:{host:'127.0.0.1',open:false,port:15173,strictPort:false}})
try {
  await server.listen()
  const http = globalThis.fetch
  globalThis.fetch = (path,opts) => http(new URL(path,server.resolvedUrls.local[0]),opts)
  const {api,backend,setToken} = await server.ssrLoadModule('/src/lib/api.js')
  const data = {email:'vite@example.org',password:'testing123',name:'Vite'}
  const auth = await api.register(data)
  setToken(auth.token)
  assert.equal((await api.me()).user.id,auth.user.id)
  const {id} = await api.createConversation()
  const chunks = []
  const reply = await api.streamMessage(id,'你好',{onDelta:t=>chunks.push(t)})
  assert.equal(chunks.join(''),'第一轮')
  assert.ok(chunks.length>1)
  await api.logout()
  await assert.rejects(api.me(),e=>e.status===401)
  setToken((await api.login(data)).token)
  const next = await api.streamMessage(id,'继续')
  assert.equal(next.content,'第二轮')
  assert.equal((await api.listConversations()).items[0].title,'你好')
  const hist = (await api.listMessages(id)).items
  assert.equal(hist.length,4)
  assert.equal(hist[1].id,reply.id)
  await api.deleteConversation(id)
  assert.equal((await api.listConversations()).items.length,0)
  assert.equal(backend.demo,false)
  console.log('Vite API PASS',server.resolvedUrls.local[0])
} finally { await server.close() }
'''


def check(api):
    c = api.test_client()
    user = dict(email='test@example.org', name='Tester', password='testing123')
    token = c.post('/api/auth/register', json=user).json['token']
    headers = {'Authorization': 'Bearer ' + token}
    base = '/api/chat/conversations'
    cid = c.post(base, headers=headers).json['id']
    url = base + '/' + cid + '/messages'
    with patch.object(config, 'LLM_API_KEY', None):
        assert c.post(url, json={'content': 'hello'}, headers=headers).status_code == 503
    assert c.post('/api/auth/register', json=user).status_code == 409
    assert c.post('/api/auth/login', json={**user, 'password': 'wrong'}).status_code == 401
    other = c.post('/api/auth/register', json={**user, 'email': 'other@example.org'}).json['token']
    oh = {'Authorization': 'Bearer ' + other}
    assert c.get(url, headers=oh).status_code == 404
    assert c.delete(base + '/' + cid, headers=oh).status_code == 404
    assert c.post(url, headers=oh, json={'content': 'hello'}).status_code == 404


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as folder:
        api = app.create_app(Path(folder) / 'test.db')
        check(api)
        model = LocalModel(responses=['第一轮', '第二轮'])
        with patch.object(agent, 'get_model', return_value=model), patch.object(config, 'LLM_API_KEY', 'local-test-only'):
            with make_server('127.0.0.1', 8787, api, threaded=True) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    subprocess.run([os.getenv('MEET_NODE', 'node'), '--input-type=module', '-e', CLIENT],
                                   cwd=Path(__file__).resolve().parents[1] / 'muhua-meet', check=True, timeout=30)
                finally:
                    server.shutdown()
