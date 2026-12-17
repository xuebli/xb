import shutil
import subprocess

import pytest

from xb.utils.template_engine import TemplateEngine


def test_generated_socket_lifecycle(tmp_path):
    """跑实际客户端，用可控的时钟和连接模拟重连、网络失效和旧帧。"""
    node = shutil.which('node')
    if not node:
        pytest.skip('没有安装 Node.js')
    root = tmp_path / 'demo'
    TemplateEngine().render_project(target_dir=root, package_name='demo')
    script = r"""
import assert from 'node:assert/strict'
import { socketUrl, createSocket } from './src/services/websocket.js'
globalThis.window = { location: { origin: 'https://example.org:8443' } }
assert.equal(socketUrl('/api/events'), 'wss://example.org:8443/api/events')
assert.equal(socketUrl('/events', 'http://localhost:8080/api/'), 'ws://localhost:8080/api/events')
const timers = new Map()
globalThis.setTimeout = (fn, delay) => { timers.set(fn, delay); return fn }
globalThis.clearTimeout = id => timers.delete(id)
function tick(ms) {
  assert.equal(timers.size, 1)
  const [[fn, delay]] = timers
  assert.equal(ms, delay)
  timers.delete(fn)
  fn()
}
const connections = []
globalThis.WebSocket = class {
  static OPEN = 1
  sent = []
  constructor() { connections.push(this) }
  send(value) { this.sent.push(value) }
  open() { this.readyState = 1; this.onopen() }
  close(code=1006) { this.readyState = 3; this.onclose({code}) }
}
const socket = createSocket('/api/events', { heartbeatMs: 15000 })
const messages = []
const off = socket.on('message', data => messages.push(data))
socket.connect()
socket.connect()
assert.equal(connections.length,1)
const first = connections[0]
first.open()
tick(15000)
assert.deepEqual(first.sent, ['ping'])
first.onmessage({data:'pong'})
first.onmessage({data:'data'})
off()
first.onmessage({data:'ignored'})
assert.deepEqual(messages,['data'])
tick(15000)
tick(10000)
assert.equal(socket.status,'reconnecting')
assert.equal(socket.send('offline'),false)
tick(1000)
tick(10000) // 连接本身也有超时
tick(2000)
const active = connections[2]
active.open()
assert.deepEqual(active.sent,[])
socket.on('message', data => messages.push(data))
first.onmessage({data:'obsolete'})
first.close()
active.onmessage({data:'latest'})
assert.deepEqual(messages,['data','latest'])
active.close(4401)
assert.equal(socket.status,'closed')
assert.equal(timers.size,0)
socket.connect()
connections[3].close()
socket.close()
assert.equal(timers.size,0)
const terminal = createSocket('/api/terminal/ws', {reconnect:false})
terminal.connect()
connections[4].open()
terminal.sendJson({type:'connect'})
connections[4].close()
assert.deepEqual(connections[4].sent,['{"type":"connect"}'])
assert.equal(timers.size,0)
const service = createSocket('/api/device')
service.connect()
const device = connections[5]
device.open()
const one = service.requestJson({type:'read'})
const two = service.requestJson({type:'read'})
const ids = device.sent.map(text => JSON.parse(text).requestId)
device.onmessage({data: JSON.stringify({requestId:ids[1], value:'second'})})
device.onmessage({data: JSON.stringify({requestId:ids[0], value:'first'})})
assert.equal((await one).value, 'first')
assert.equal((await two).value, 'second')
const timeout = service.requestJson({type:'read'}, 55)
tick(55)
await assert.rejects(timeout, /超时/)
const interrupted = service.requestJson({type:'read'})
service.close()
await assert.rejects(interrupted, /断开/)
assert.equal(timers.size, 0)
"""
    subprocess.run([node, '--input-type=module', '-e', script], cwd=root / 'frontend', check=True)
