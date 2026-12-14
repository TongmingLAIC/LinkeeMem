"""知识库页面状态映射：执行实际渲染函数，避免向量提供方误报为未建索引。"""
import shutil
import subprocess
import unittest
from pathlib import Path

NODE = shutil.which("node")
SCRIPT = Path(__file__).resolve().parents[1] / "src/linkeemem/console/app.js"
CHECK = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const script = fs.readFileSync(process.argv[1], 'utf8');
new vm.Script(script);
const start = script.indexOf('function viewKb(');
const end = script.indexOf('/* ---- 数据表 ---- */', start);
const view = script.slice(start, end);
function render(data) {
  const tiles = [];
  const node = (tag, attrs, ...children) => ({tag, attrs, children:children.flat().filter(Boolean), append(child) {this.children.push(child);}});
  vm.runInNewContext(view + '; viewKb({}, 1);', {
    load: (_view, _ticket, _requests, draw) => draw(data),
    api: x => x, library: x => x, head: () => null,
    h: node, notice: () => null,
    tile: (...args) => { const result = node('tile', {}); result.args = args; tiles.push(result); return result; },
  });
  return Object.fromEntries(tiles.map(tile => [tile.args[0], tile]));
}
const base = {documentCount:5, fileCount:5, chunks:5, indexedDocuments:5,
  documents:[], available:true, provider:'chroma', embeddingProvider:'openai',
  embeddingModel:'fake-model', indexStatus:'ready'};
let tiles = render(base);
assert.equal(tiles['分块'].args[1], 5);
assert.equal(tiles['检索状态'].args[1], '已建立索引');
assert.equal(tiles['检索状态'].args[2], '5 份文档 · 5 个分块可供检索');
const details = tiles['检索状态'].children[0];
assert.equal(details.tag, 'details');
assert.equal(details.attrs.open, undefined);
assert.match(JSON.stringify(details), /Chroma/);
assert.match(JSON.stringify(details), /OpenAI 兼容接口/);
assert.match(JSON.stringify(details), /fake-model/);
assert.doesNotMatch(tiles['检索状态'].args.join(' '), /Chroma|openai|fake-model/);
tiles = render({...base, chunks:null, indexedDocuments:null, available:false, indexStatus:'unknown'});
assert.equal(tiles['分块'].args[2], '暂无法统计');
assert.equal(tiles['检索状态'].args[1], '状态待确认');
tiles = render({...base, provider:'', indexStatus:'missing'});
assert.equal(tiles['检索状态'].args[1], '尚未建立索引');
tiles = render({...base, chunks:0, indexedDocuments:0, indexStatus:'empty'});
assert.equal(tiles['检索状态'].args[1], '索引为空');
tiles = render({...base, provider:'keyword', embeddingProvider:'keyword', embeddingModel:''});
assert.match(JSON.stringify(tiles['检索状态'].children), /关键词检索/);
assert.doesNotMatch(JSON.stringify(tiles['检索状态'].children), /向量接口|向量模型/);
"""


class KnowledgePageTests(unittest.TestCase):
    @unittest.skipUnless(NODE, "node is required for the page rendering check")
    def test_index_states_and_embedding_details(self):
        subprocess.run([NODE, "-e", CHECK, str(SCRIPT)], check=True, capture_output=True, text=True)
