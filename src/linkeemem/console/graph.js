/* LinkeeMem 内置页面：图谱全图的布局。纯计算，不碰页面，也不依赖任何库。
 *
 * 力导向布局：相连的实体互相吸引，实体之间互相排斥，再往画布中心收。起点和迭代次数都由数据决定，
 * 同一份图谱每次算出来都一样。没有任何关系的实体不参与计算，排在画布底部。
 * 坐标单位就是 SVG 的 viewBox 单位。和管理平台控制台里的那份是同一套算法。
 *
 * 浏览器里挂在 window.LinkeeGraph 上；用 node 跑测试时走 module.exports。 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.LinkeeGraph = api;
}(typeof self === "undefined" ? this : self, function () {
  "use strict";

  const GRAPH_WIDTH = 960;
  const GRAPH_HEIGHT = 600;

  const MARGIN = 34;
  const NODE_FONT = 12;
  const EDGE_FONT = 11;
  const LABEL_HEIGHT = 14;
  // 实体超过这个数就不写名称，免得压成一片；关系超过这个数就不写关系名。悬停和选中时再显示。
  const NODE_LABEL_LIMIT = 70;
  const EDGE_LABEL_LIMIT = 120;
  const NAME_LIMIT = 12;
  const ISOLATED_NAME_LIMIT = 10;
  const ISOLATED_SLOT = 150;
  const ISOLATED_ROW = 28;
  // 同一对实体之间每多一条关系，多弯开这么多像素。
  const BEND_STEP = 24;
  const K_FACTOR = 0.9;
  const GRAVITY = 0.04;
  const SCALE_CAP = 2.6;

  const PALETTE = ["#102A6B", "#3D6CB8", "#0F8F86", "#C98A2E", "#7C5CBF", "#B5484A", "#4E8A3C", "#0E7490", "#A16207", "#64748B"];

  const byText = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
  const clamp = (value, low, high) => Math.max(low, Math.min(high, value));

  /** 没有量过字体，按汉字一个字宽、西文 0.58 个字宽估，够判断标签压没压上。 */
  function textWidth(text, font) {
    let width = 0;
    for (const ch of text) width += ch.charCodeAt(0) > 0x2e7f ? font : font * 0.58;
    return width;
  }

  const clip = (text, limit) => (text.length > limit ? `${text.slice(0, limit - 1)}…` : text);

  /** 每种实体类型一个颜色。类型按数量从多到少排，同数量按名称排，同一个库每次拿到的颜色都一样。 */
  function typeColors(counts) {
    const types = Object.keys(counts).sort((a, b) => counts[b] - counts[a] || byText(a, b));
    return Object.fromEntries(types.map((type, index) => [type, PALETTE[index % PALETTE.length]]));
  }

  const inside = (box, width, height) => box.left >= 2 && box.top >= 2 && box.right <= width - 2 && box.bottom <= height - 2;
  const boxesOverlap = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;

  function hitsCircle(box, x, y, r) {
    return Math.hypot(x - clamp(x, box.left, box.right), y - clamp(y, box.top, box.bottom)) < r;
  }

  const hitsAnything = (box, nodes, placed) =>
    nodes.some(node => hitsCircle(box, node.x, node.y, node.r + 2)) || placed.some(other => boxesOverlap(box, other));

  /** 从 (x1, y1) 到 (x2, y2) 的线段有没有穿过这个方框（Liang–Barsky 裁剪）。 */
  function crossesBox(x1, y1, x2, y2, box, margin = 0) {
    const dx = x2 - x1, dy = y2 - y1;
    box = { left: box.left - margin, top: box.top - margin, right: box.right + margin, bottom: box.bottom + margin };
    let enter = 0, leave = 1;
    const clip = (direction, distance) => {
      if (direction === 0) return distance >= 0;
      const t = distance / direction;
      if (direction < 0) { if (t > leave) return false; enter = Math.max(enter, t); }
      else { if (t < enter) return false; leave = Math.min(leave, t); }
      return true;
    };
    return clip(-dx, x1 - box.left) && clip(dx, box.right - x1) && clip(-dy, y1 - box.top) && clip(dy, box.bottom - y1);
  }

  /** 实体名称的方框。默认写在圆的下方，压到别的实体或已放的名称时换到另一侧。 */
  function nodeLabel(node, side = node.labelAt) {
    const half = textWidth(node.name, NODE_FONT) / 2, gap = node.r + 5, top = side === "below" ? node.y + gap : node.y - gap - LABEL_HEIGHT;
    if (side === "right") return { box: { left: node.x + gap, top: node.y - LABEL_HEIGHT / 2, right: node.x + gap + half * 2, bottom: node.y + LABEL_HEIGHT / 2 }, x: node.x + gap, y: node.y, anchor: "start" };
    if (side === "left") return { box: { left: node.x - gap - half * 2, top: node.y - LABEL_HEIGHT / 2, right: node.x - gap, bottom: node.y + LABEL_HEIGHT / 2 }, x: node.x - gap, y: node.y, anchor: "end" };
    return { box: { left: node.x - half, top, right: node.x + half, bottom: top + LABEL_HEIGHT }, x: node.x, y: top, anchor: "middle" };
  }

  /** 关系线上 t 处的点（0 是起点，1 是终点）。 */
  function edgePoint(edge, t) {
    if (edge.straight) return [edge.x1 + (edge.x2 - edge.x1) * t, edge.y1 + (edge.y2 - edge.y1) * t];
    const u = 1 - t;
    return [u * u * edge.x1 + 2 * u * t * edge.cx + t * t * edge.x2, u * u * edge.y1 + 2 * u * t * edge.cy + t * t * edge.y2];
  }

  /** 关系名在线上的候选位置（线上的位置，垂直于线的偏移）：先试中点，压到东西就往两头挪，再试线的两侧。都放不下时再试两个实体的外侧。 */
  const LABEL_SPOTS = [[0.5, 0], [0.5, 9], [0.5, -9], [0.4, 0], [0.6, 0], [0.34, 0], [0.66, 0], [0.4, 9], [0.6, -9], [0.28, 0], [0.72, 0], [0.2, 0], [0.8, 0]];
  /** 离线最远的两个位置。离自己的线远了容易看成旁边那条线的，只在别的位置都放不下时用。 */
  const FAR_SPOTS = [[0.5, 16], [0.5, -16]];

  /**
   * 算出每个实体放在哪、每条关系怎么画、关系名写在哪。
   * 返回 { nodes, edges, labels, showNames }：nodes 比输入多出 x、y、r、degree、labelAt、name；
   * edges 比输入多出起止点和控制点；labels 是放得下的关系名，edge 是它在 edges 里的序号。
   */
  function layoutGraph(graph, width = GRAPH_WIDTH, height = GRAPH_HEIGHT) {
    const nodes = graph.nodes.map(node => ({ ...node, x: 0, y: 0, r: 6, degree: 0, labelAt: "below", name: clip(node.label, NAME_LIMIT) }));
    const at = new Map(nodes.map((node, index) => [node.id, index]));
    const edges = [];
    // 同一对实体之间的关系统计在一起，后面挨个弯开。键里两个标识按大小排，方向相反的两条也算同一对。
    const groups = new Map();
    for (const edge of graph.edges) {
      if (!at.has(edge.source) || !at.has(edge.target)) continue;
      const loop = edge.source === edge.target;
      edges.push({ ...edge, x1: 0, y1: 0, x2: 0, y2: 0, cx: 0, cy: 0, straight: true, loop });
      nodes[at.get(edge.source)].degree += 1;
      if (loop) continue;
      nodes[at.get(edge.target)].degree += 1;
      const key = pairKey(edge.source, edge.target);
      groups.set(key, [...(groups.get(key) ?? []), edges.length - 1]);
    }
    if (!nodes.length) return { nodes, edges, labels: [], showNames: true };

    const topDegree = Math.max(1, ...nodes.map(node => node.degree));
    for (const node of nodes) node.r = 6 + 6 * Math.sqrt(node.degree / topDegree);

    // 孤立的实体排在底部，一行放不下就多排几行；上面剩下的地方给连着的实体。
    const isolated = nodes.filter(node => node.degree === 0).sort((a, b) => byText(a.id, b.id));
    const perRow = Math.max(1, Math.floor((width - 2 * MARGIN) / ISOLATED_SLOT));
    const rows = Math.ceil(isolated.length / perRow);
    const strip = isolated.length ? rows * ISOLATED_ROW + 10 : 0;
    isolated.forEach((node, index) => {
      const row = Math.floor(index / perRow), inRow = Math.min(perRow, isolated.length - row * perRow);
      node.x = width / 2 + ((index % perRow) - (inRow - 1) / 2) * ISOLATED_SLOT;
      node.y = height - MARGIN / 2 - ISOLATED_ROW / 2 - (rows - 1 - row) * ISOLATED_ROW;
      node.labelAt = "right";
      node.name = clip(node.label, ISOLATED_NAME_LIMIT);
    });

    const linked = nodes.filter(node => node.degree > 0);
    simulate(linked, edges, width, height, strip);
    spread(linked, width, height, strip);
    const bends = new Map();
    for (const members of groups.values()) {
      const sorted = members.slice().sort((a, b) => byText(edges[a].source + "\u0000" + edges[a].relation + "\u0000" + edges[a].target, edges[b].source + "\u0000" + edges[b].relation + "\u0000" + edges[b].target));
      sorted.forEach((index, position) => {
        const offset = (position - (sorted.length - 1) / 2) * BEND_STEP;
        const edge = edges[index];
        bends.set(index, edge.source < edge.target ? offset : -offset);
      });
    }
    edges.forEach((edge, index) => geometry(edge, nodes[at.get(edge.source)], nodes[at.get(edge.target)], bends.get(index) ?? 0));

    // 连接多的实体先挑名称放哪一侧。
    const showNames = nodes.length <= NODE_LABEL_LIMIT;
    const placed = [];
    if (showNames) {
      for (const node of linked.slice().sort((a, b) => b.degree - a.degree || byText(a.id, b.id))) {
        // 四侧里在画布内、没有压到实体和名称的，挑连线穿过得最少的一侧；一样多时保持下方优先。
        const sides = ["below", "right", "above", "left"].map(side => {
          const box = nodeLabel(node, side).box;
          return { side, box, free: inside(box, width, height) && !hitsAnything(box, nodes, placed), crossed: edges.filter(edge => !edge.loop && crossesBox(nodes[at.get(edge.source)].x, nodes[at.get(edge.source)].y, nodes[at.get(edge.target)].x, nodes[at.get(edge.target)].y, box, 3)).length };
        });
        const best = sides.filter(item => item.free).sort((a, b) => a.crossed - b.crossed)[0];
        node.labelAt = best ? best.side : "below";
        placed.push(nodeLabel(node).box);
      }
    }

    // 关系名：都放得下才写；放不下的不写，悬停和选中实体时再显示。
    const labels = [];
    if (edges.length <= EDGE_LABEL_LIMIT) {
      const taken = placed.slice();
      // 别的连线画成折线，用来数它有没有从关系名上穿过。
      const polylines = edges.map(edge => edge.loop ? [] : Array.from({ length: 13 }, (_, step) => edgePoint(edge, step / 12)));
      const crossed = (box, index) => polylines.reduce((sum, points, other) => {
        if (other === index || !points.length) return sum;
        for (let step = 1; step < points.length; step++) {
          if (crossesBox(points[step - 1][0], points[step - 1][1], points[step][0], points[step][1], box)) return sum + 1;
        }
        return sum;
      }, 0);
      const shortestFirst = edges.map((_, index) => index).sort((a, b) => {
        const length = index => Math.hypot(edges[index].x2 - edges[index].x1, edges[index].y2 - edges[index].y1);
        return length(a) - length(b) || a - b;
      });
      for (const index of shortestFirst) {
        const edge = edges[index];
        if (edge.loop) continue;
        const half = textWidth(edge.relation, EDGE_FONT) / 2;
        const candidates = [];
        const consider = (x, y) => {
          const box = { left: x - half - 2, top: y - LABEL_HEIGHT / 2 - 1, right: x + half + 2, bottom: y + LABEL_HEIGHT / 2 + 1 };
          if (!hitsAnything(box, nodes, taken)) candidates.push({ box, rank: candidates.length });
        };
        const along = spots => {
          for (const [t, offset] of spots) {
            const [x, y] = edgePoint(edge, t);
            // 沿线方向的法线：取线上一小段的方向，转 90 度。
            const [ax, ay] = edgePoint(edge, Math.max(0, t - 0.02)), [bx, by] = edgePoint(edge, Math.min(1, t + 0.02));
            const length = Math.hypot(bx - ax, by - ay) || 1;
            consider(x - ((by - ay) / length) * offset, y + ((bx - ax) / length) * offset);
          }
        };
        along(LABEL_SPOTS);
        // 两个实体的外侧：起点背后，或者箭头前面。
        const source = nodes[at.get(edge.source)], target = nodes[at.get(edge.target)];
        const dx = target.x - source.x, dy = target.y - source.y, distance = Math.hypot(dx, dy) || 1, ux = dx / distance, uy = dy / distance;
        consider(source.x - ux * (source.r + 14), source.y - uy * (source.r + 14));
        consider(target.x + ux * (target.r + 28), target.y + uy * (target.r + 28));
        along(FAR_SPOTS);
        // 先按上面的顺序，被别的连线穿过一次就往后让四位：宁可离线的远近合适，也不挑一个会被线盖住的位置。
        const best = candidates.map(item => ({ ...item, cost: item.rank + 4 * crossed(item.box, index) })).sort((a, b) => a.cost - b.cost)[0];
        if (best) {
          labels.push({ edge: index, x: (best.box.left + best.box.right) / 2, y: (best.box.top + best.box.bottom) / 2, text: edge.relation });
          taken.push(best.box);
        }
      }
    }
    return { nodes, edges, labels, showNames };
  }

  function pairKey(a, b) {
    return a < b ? `${a}\u0000${b}` : `${b}\u0000${a}`;
  }

  /** 力导向：迭代次数固定，温度线性降到零。 */
  function simulate(nodes, edges, width, height, strip) {
    const count = nodes.length;
    if (!count) return;
    const left = MARGIN, right = width - MARGIN, top = MARGIN, bottom = height - MARGIN - strip;
    const cx = (left + right) / 2, cy = (top + bottom) / 2;
    // k 是相连的两个实体稳定下来的距离，实体越多越密。
    const k = Math.sqrt(((right - left) * (bottom - top)) / count) * K_FACTOR;
    const at = new Map(nodes.map((node, index) => [node.id, index]));
    const neighbours = nodes.map(() => []);
    for (const edge of edges) {
      if (edge.loop) continue;
      neighbours[at.get(edge.source)].push(at.get(edge.target));
      neighbours[at.get(edge.target)].push(at.get(edge.source));
    }
    // 起点：从连接最多的实体出发按层遍历，相邻的实体挨着放到螺旋上，一开始就大致成形。
    const ranking = nodes.map((_, index) => index).sort((a, b) => nodes[b].degree - nodes[a].degree || byText(nodes[a].id, nodes[b].id));
    const seen = new Array(count).fill(false);
    const order = [];
    for (const root of ranking) {
      if (seen[root]) continue;
      seen[root] = true;
      const queue = [root];
      for (let cursor = 0; cursor < queue.length; cursor++) {
        const current = queue[cursor];
        order.push(current);
        for (const next of neighbours[current].slice().sort((a, b) => byText(nodes[a].id, nodes[b].id))) {
          if (!seen[next]) { seen[next] = true; queue.push(next); }
        }
      }
    }
    order.forEach((index, position) => {
      const radius = 16 * Math.sqrt(position + 0.6), angle = position * 2.399963229728653;
      nodes[index].x = cx + radius * Math.cos(angle);
      nodes[index].y = cy + radius * Math.sin(angle);
    });

    const fx = new Float64Array(count), fy = new Float64Array(count);
    const steps = count > 150 ? 260 : 420;
    for (let step = 0; step < steps; step++) {
      fx.fill(0); fy.fill(0);
      for (let i = 0; i < count; i++) {
        for (let j = i + 1; j < count; j++) {
          const dx = nodes[j].x - nodes[i].x, dy = nodes[j].y - nodes[i].y, distance = Math.hypot(dx, dy) || 0.01;
          const push = Math.min((k * k) / distance, 2 * k), ux = (dx / distance) * push, uy = (dy / distance) * push;
          fx[i] -= ux; fy[i] -= uy; fx[j] += ux; fy[j] += uy;
        }
      }
      for (const edge of edges) {
        if (edge.loop) continue;
        const a = at.get(edge.source), b = at.get(edge.target);
        const dx = nodes[b].x - nodes[a].x, dy = nodes[b].y - nodes[a].y, distance = Math.hypot(dx, dy) || 0.01;
        const pull = (distance * distance) / k, ux = (dx / distance) * pull, uy = (dy / distance) * pull;
        fx[a] += ux; fy[a] += uy; fx[b] -= ux; fy[b] -= uy;
      }
      for (let i = 0; i < count; i++) {
        fx[i] += (cx - nodes[i].x) * GRAVITY;
        fy[i] += (cy - nodes[i].y) * GRAVITY;
      }
      const temperature = k * 1.1 * (1 - step / steps);
      for (let i = 0; i < count; i++) {
        const force = Math.hypot(fx[i], fy[i]) || 1e-6, move = Math.min(force, temperature);
        nodes[i].x += (fx[i] / force) * move;
        nodes[i].y += (fy[i] / force) * move;
      }
    }
  }

  /** 缩放进画布，再把叠在一起的实体推开。 */
  function spread(nodes, width, height, strip) {
    const count = nodes.length;
    if (!count) return;
    const xs = nodes.map(node => node.x), ys = nodes.map(node => node.y);
    const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys);
    const left = MARGIN, right = width - MARGIN, top = MARGIN, bottom = height - MARGIN - strip;
    const scale = Math.min((right - left) / Math.max(maxX - minX, 1), (bottom - top) / Math.max(maxY - minY, 1), SCALE_CAP);
    for (const node of nodes) {
      node.x = (left + right) / 2 + (node.x - (minX + maxX) / 2) * scale;
      node.y = (top + bottom) / 2 + (node.y - (minY + maxY) / 2) * scale;
    }
    for (let pass = 0; pass < 80; pass++) {
      let moved = false;
      for (let i = 0; i < count; i++) {
        for (let j = i + 1; j < count; j++) {
          const a = nodes[i], b = nodes[j];
          let dx = b.x - a.x, dy = b.y - a.y, distance = Math.hypot(dx, dy);
          const wanted = a.r + b.r + 12;
          if (distance >= wanted) continue;
          // 完全重合时推不开，按编号给一个固定的方向。
          if (distance < 1e-3) { dx = Math.cos((i * 7 + j * 13) * 0.7); dy = Math.sin((i * 7 + j * 13) * 0.7); distance = 1; }
          const shift = (wanted - distance) / 2, ux = dx / distance, uy = dy / distance;
          a.x -= ux * shift; a.y -= uy * shift; b.x += ux * shift; b.y += uy * shift;
          moved = true;
        }
      }
      for (const node of nodes) {
        node.x = clamp(node.x, left + node.r, right - node.r);
        node.y = clamp(node.y, top + node.r, bottom - node.r);
      }
      if (!moved) break;
    }
  }

  /** 起止点缩到实体圆的边上，终点再让出箭头的位置；bend 是这条线中点垂直于连线方向的偏移。 */
  function geometry(edge, source, target, bend) {
    if (edge.loop) {
      edge.x1 = edge.x2 = source.x - 5;
      edge.y1 = edge.y2 = source.y - source.r;
      edge.cx = source.x;
      edge.cy = source.y - source.r - 34;
      edge.straight = false;
      return;
    }
    const dx = target.x - source.x, dy = target.y - source.y, distance = Math.hypot(dx, dy) || 1;
    const ux = dx / distance, uy = dy / distance;
    edge.x1 = source.x + ux * (source.r + 1); edge.y1 = source.y + uy * (source.r + 1);
    edge.x2 = target.x - ux * (target.r + 8); edge.y2 = target.y - uy * (target.r + 8);
    edge.straight = bend === 0;
    if (!edge.straight) {
      // 二次曲线在中点处只偏离弦的一半，控制点要偏两倍。
      edge.cx = (edge.x1 + edge.x2) / 2 - uy * bend * 2;
      edge.cy = (edge.y1 + edge.y2) / 2 + ux * bend * 2;
    }
  }

  return { GRAPH_WIDTH, GRAPH_HEIGHT, layoutGraph, nodeLabel, edgePoint, textWidth, typeColors };
}));
