"""内置页面图谱全图的布局（console/graph.js）：纯计算，用 node 跑；没装 node 就跳过。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GRAPH_JS = ROOT / "src" / "linkeemem" / "console" / "graph.js"
NODE = shutil.which("node")

CHECK = r"""
const assert = require("assert");
const g = require(process.argv[1]);
const { layoutGraph, nodeLabel, edgePoint, textWidth, typeColors, GRAPH_WIDTH: W, GRAPH_HEIGHT: H } = g;
const overlap = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
const inside = box => box.left >= 2 && box.top >= 2 && box.right <= W - 2 && box.bottom <= H - 2;
const labelBox = (label, font) => ({ left: label.x - textWidth(label.text, font) / 2 - 2, right: label.x + textWidth(label.text, font) / 2 + 2, top: label.y - 8, bottom: label.y + 8 });

// 居里一家：16 个实体、23 条关系，和课件里用的是同一份样例。
const P = '皮埃尔·居里', M = '玛丽·居里', I = '伊雷娜·约里奥-居里', F = '弗雷德里克·约里奥-居里', PARIS = '巴黎', WARSAW = '华沙';
const Y1859 = '1859年', Y1867 = '1867年', Y1897 = '1897年', Y1900 = '1900年', LAB = '巴黎镭研究所', WORK = '人工放射性的发现', POS = '科研国务次卿';
const N1903 = '1903年诺贝尔物理学奖', N1911 = '1911年诺贝尔化学奖', N1935 = '1935年诺贝尔化学奖';
const curie = { truncated: false, nodes: [
  [P, '人物'], [M, '人物'], [I, '人物'], [F, '人物'], [PARIS, '地点'], [WARSAW, '地点'], [Y1859, '年份'], [Y1867, '年份'], [Y1897, '年份'], [Y1900, '年份'],
  [LAB, '机构'], [WORK, '科研成果'], [N1903, '奖项'], [N1911, '奖项'], [N1935, '奖项'], [POS, '职务'],
].map(([id, type]) => ({ id, label: id, type })), edges: [
  [I, '出生地', PARIS], [I, '出生年份', Y1897], [I, '母亲', M], [I, '父亲', P], [I, '配偶', F], [I, '获得', N1935],
  [M, '出生地', WARSAW], [M, '出生年份', Y1867], [M, '获得', N1903], [M, '获得', N1911], [P, '出生年份', Y1859], [P, '获得', N1903],
  [F, '出生年份', Y1900], [F, '获得', N1935], [M, '配偶', P], [M, '工作于', LAB], [I, '工作于', LAB], [F, '工作于', LAB],
  [I, '出任', POS], [I, '共同完成', WORK], [F, '共同完成', WORK], [N1935, '表彰成果', WORK], [LAB, '位于', PARIS],
].map(([source, relation, target]) => ({ source, target, relation, weight: 1 })) };

// 空图
const empty = layoutGraph({ nodes: [], edges: [], truncated: false });
assert.deepStrictEqual(empty, { nodes: [], edges: [], labels: [], showNames: true });

// 居里一家：同一份图谱每次算出来都一样
const a = layoutGraph(curie), b = layoutGraph(JSON.parse(JSON.stringify(curie)));
assert.deepStrictEqual(a, b);
assert.strictEqual(a.nodes.length, 16);
assert.strictEqual(a.edges.length, 23);
assert.strictEqual(a.labels.length, 23);
assert.strictEqual(a.showNames, true);

// 实体都在画布里，两两不叠；连接越多圆越大
for (const node of a.nodes) {
  assert.ok(node.x >= node.r && node.x <= W - node.r && node.y >= node.r && node.y <= H - node.r, node.id);
}
for (let i = 0; i < a.nodes.length; i++) for (let j = i + 1; j < a.nodes.length; j++) {
  const p = a.nodes[i], q = a.nodes[j];
  assert.ok(Math.hypot(p.x - q.x, p.y - q.y) >= p.r + q.r, `${p.id} 压到了 ${q.id}`);
}
const degree = id => a.nodes.find(node => node.id === id).degree;
const radius = id => a.nodes.find(node => node.id === id).r;
assert.ok(degree(I) > degree(WARSAW) && radius(I) > radius(WARSAW));
assert.strictEqual(radius(I), 12);

// 实体名称都在画布里，不压实体、不压别的名称
const nameBoxes = a.nodes.map(node => nodeLabel(node).box);
nameBoxes.forEach((box, index) => {
  assert.ok(inside(box), `${a.nodes[index].id} 的名称出了画布`);
  for (const node of a.nodes) {
    const near = Math.hypot(node.x - Math.max(box.left, Math.min(node.x, box.right)), node.y - Math.max(box.top, Math.min(node.y, box.bottom)));
    assert.ok(near >= node.r, `${a.nodes[index].id} 的名称压到了 ${node.id}`);
  }
  for (const other of nameBoxes) if (other !== box) assert.ok(!overlap(box, other), `${a.nodes[index].id} 的名称压到了别的名称`);
});

// 关系名都在画布里，不压实体、不压实体名称、不压别的关系名
const relationBoxes = a.labels.map(label => labelBox(label, 11));
a.labels.forEach((label, index) => {
  assert.ok(inside(relationBoxes[index]), `${label.text} 出了画布`);
  for (const node of a.nodes) {
    const near = Math.hypot(node.x - Math.max(relationBoxes[index].left, Math.min(node.x, relationBoxes[index].right)), node.y - Math.max(relationBoxes[index].top, Math.min(node.y, relationBoxes[index].bottom)));
    assert.ok(near >= node.r, `${label.text} 压到了 ${node.id}`);
  }
  for (const box of nameBoxes) assert.ok(!overlap(box, relationBoxes[index]), `${label.text} 压到了实体名称`);
  for (const other of relationBoxes) if (other !== relationBoxes[index]) assert.ok(!overlap(other, relationBoxes[index]), `${label.text} 压到了别的关系名`);
});

// 连线的起止点落在两个实体的圆边上
for (const edge of a.edges) {
  const source = a.nodes.find(node => node.id === edge.source), target = a.nodes.find(node => node.id === edge.target);
  assert.deepStrictEqual(edgePoint(edge, 0), [edge.x1, edge.y1]);
  assert.deepStrictEqual(edgePoint(edge, 1), [edge.x2, edge.y2]);
  assert.ok(Math.abs(Math.hypot(edge.x1 - source.x, edge.y1 - source.y) - (source.r + 1)) < 1e-6);
  assert.ok(Math.abs(Math.hypot(edge.x2 - target.x, edge.y2 - target.y) - (target.r + 8)) < 1e-6);
}
// 这份样例里没有同一对实体之间的多条关系，所以连线都是直的；两条“获得 1903 年奖”是两个不同的人得的，也各走各的直线
assert.ok(a.edges.every(edge => edge.straight && edge.loop === false));
const prize = a.edges.filter(edge => edge.target === N1903);
assert.strictEqual(prize.length, 2);
assert.deepStrictEqual(prize.map(edge => edge.source).sort(), [P, M].sort());

// 自己指向自己的关系画成圆上方的一段曲线；来回两条、同一对实体上的多条关系算同一对，各弯到连线的一侧
const loop = layoutGraph({ truncated: false, nodes: [{ id: "a", label: "甲", type: "x" }, { id: "b", label: "乙", type: "x" }], edges: [
  { source: "a", target: "a", relation: "自环" }, { source: "a", target: "b", relation: "去" }, { source: "b", target: "a", relation: "回" }] });
assert.strictEqual(loop.edges[0].loop, true);
assert.strictEqual(loop.edges[0].straight, false);
assert.ok(loop.edges[0].cy < loop.edges[0].y1);
const pair = loop.edges.slice(1);
assert.ok(pair.every(edge => !edge.straight && !edge.loop));
const side = edge => Math.sign((loop.nodes[1].x - loop.nodes[0].x) * (edge.cy - (edge.y1 + edge.y2) / 2) - (loop.nodes[1].y - loop.nodes[0].y) * (edge.cx - (edge.x1 + edge.x2) / 2));
assert.strictEqual(side(pair[0]) * side(pair[1]), -1);
assert.strictEqual(loop.nodes[0].degree, 3);

// 没有任何关系的实体排在画布底部，名称写在右边；指向不存在实体的关系丢掉
const lonely = layoutGraph({ truncated: false, nodes: [
  { id: "a", label: "连着的甲", type: "x" }, { id: "b", label: "连着的乙", type: "x" },
  { id: "c", label: "孤立的丙", type: "x" }, { id: "d", label: "孤立的丁", type: "x" }], edges: [
  { source: "a", target: "b", relation: "认识" }, { source: "a", target: "ghost", relation: "不在" }] });
assert.strictEqual(lonely.edges.length, 1);
const bottom = lonely.nodes.filter(node => node.degree === 0);
assert.strictEqual(bottom.length, 2);
for (const node of bottom) {
  assert.ok(node.y > H - 80 && node.labelAt === "right", node.id);
  assert.ok(node.x > W / 2 - 200 && node.x < W / 2 + 200, node.id);
  assert.ok(lonely.nodes.filter(other => other.degree > 0).every(other => other.y < node.y - 20), `${node.id} 应该在连着的实体下面`);
}

// 实体太多不写名称，关系太多不写关系名；算得出来，也都在画布里
const wide = layoutGraph({ truncated: true, nodes: Array.from({ length: 300 }, (_, index) => ({ id: `n${index}`, label: `实体${index}`, type: "x" })),
  edges: Array.from({ length: 1500 }, (_, index) => ({ source: `n${index % 300}`, target: `n${(index * 7 + 1) % 300}`, relation: `r${index}`, weight: 1 })) });
assert.strictEqual(wide.showNames, false);
assert.strictEqual(wide.labels.length, 0);
for (const node of wide.nodes) assert.ok(node.x >= 0 && node.x <= W && node.y >= 0 && node.y <= H, node.id);
const many = layoutGraph({ truncated: false, nodes: Array.from({ length: 71 }, (_, index) => ({ id: `n${index}`, label: `实体${index}`, type: "x" })), edges: [] });
assert.strictEqual(many.showNames, false);

// 颜色按数量从多到少分，同数量按名称排，每次都一样
assert.deepStrictEqual(typeColors({ 地点: 2, 人物: 4, 年份: 4 }), typeColors({ 年份: 4, 人物: 4, 地点: 2 }));
assert.deepStrictEqual(Object.keys(typeColors({ 地点: 2, 人物: 4, 年份: 4 })), ["人物", "年份", "地点"]);
assert.strictEqual(new Set(Object.values(typeColors({ a: 1, b: 1, c: 1 }))).size, 3);

// 西文比汉字窄
assert.ok(textWidth("abcd", 12) < textWidth("四个汉字", 12));
console.log(JSON.stringify({ ok: true }));
"""

# node 的输出是 UTF-8，Windows 上也一样；只认最后一行的 JSON。


@unittest.skipIf(NODE is None, "没装 node，布局脚本跑不了")
class WholeGraphLayoutTests(unittest.TestCase):
    def run_check(self, script: str, *args: str) -> dict:
        result = subprocess.run([NODE, "-e", script, str(GRAPH_JS).replace("\\", "/"), *args], capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_layout_places_everything_without_overlap(self):
        self.assertEqual(self.run_check(CHECK), {"ok": True})

    def test_graph_script_is_plain_and_has_no_dom(self):
        # 浏览器里挂在 window.LinkeeGraph；在 node 里走 module.exports，两边是同一份代码。
        self.assertEqual(self.run_check(r"""
const assert = require("assert");
const g = require(process.argv[1]);
assert.deepStrictEqual(Object.keys(g).sort(), ["GRAPH_HEIGHT", "GRAPH_WIDTH", "edgePoint", "layoutGraph", "nodeLabel", "textWidth", "typeColors"]);
console.log(JSON.stringify({ keys: Object.keys(g).length }));
"""), {"keys": 7})


if __name__ == "__main__":
    unittest.main()
