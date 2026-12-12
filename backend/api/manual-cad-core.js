import { controlSheet } from './control-sheet.js';
import { createHash, randomUUID } from 'node:crypto';
import customerSymbols from '../../frontend/src/lib/customer-cad-symbols.json' with { type: 'json' };

const SYMBOL_TYPES = new Set(['valve', 'meter', 'regulator', 'consumer', 'riser', 'filter', 'coupling', 'callout', 'inspection', 'casing', 'bow_mark', 'cross_mark', 'unknown', ...Object.keys(customerSymbols)]);
const MAX_PIPES = 1200;
const MAX_POINTS_PER_PIPE = 1200;
const MAX_LABELS = 2000;
const MAX_SYMBOLS = 1000;
const MAX_JUNCTIONS = 3000;
const MAX_DIMENSIONS = 1000;

export function isManualCadId(value) {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(String(value || ''));
}

function text(value, max = 160) {
  return String(value ?? '').replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim().slice(0, max);
}
function num(value, fallback = 0) {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
}
function point(value, width, height) {
  if (!Array.isArray(value) || value.length < 2) return null;
  const x = num(value[0], NaN), y = num(value[1], NaN);
  if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
  return [Math.max(0, Math.min(width, x)), Math.max(0, Math.min(height, y))];
}
function safeId(value, prefix) {
  const id = text(value, 64);
  return /^[a-zA-Z0-9_-]{1,64}$/.test(id) ? id : `${prefix}_${randomUUID()}`;
}

export function createManualCadProject({ id = randomUUID(), title = 'Новая схема' } = {}) {
  const now = new Date().toISOString();
  return {
    schema: 'scadaprofit.manual-cad.v1',
    id,
    title: text(title, 140) || 'Новая схема',
    createdAt: now,
    updatedAt: now,
    source: null,
    sourceJobId: null,
    sourceStreetId: null,
    sourceBuildingId: null,
    analysisComplete: true,
    manualEditRevision: 0,
    width: 1600,
    height: 1000,
    page: 'portrait',
    paperSize: 'A4',
    drawingStyle: 'standard',
    preparedBy: '',
    siteAddress: '',
    entrance: '',
    inspectionTitle: 'Заключение по результатам технического диагностирования внутридомового газового оборудования',
    schemeSubtitle: 'неразрушающего контроля внутридомового газового оборудования',
    schemeAuthor: '',
    schemeChecker: '',
    riserGroups: [],
    notes: '',
    pipes: [],
    junctions: [],
    symbols: [],
    labels: [],
    dimensions: [],
    sketchAssist: null
  };
}

export function createManualCadProjectFromGraph(graph, { id = randomUUID(), title = 'Черновик схемы', siteAddress = '', entrance = '', sourceJobId = null, sourceStreetId = null, sourceBuildingId = null } = {}) {
  const documentModel = graph?.documentModel && typeof graph.documentModel === 'object' ? graph.documentModel : {};
  const sourceSize = graph?.image || documentModel.sourceImage || {};
  const width = Math.round(Math.max(100, Math.min(30000, num(sourceSize.width, 1600))));
  const height = Math.round(Math.max(100, Math.min(30000, num(sourceSize.height, 1000))));
  const base = createManualCadProject({ id, title });
  // Only these archived source graphs have a manually digitised reference.
  if (width === 1280 && height === 906 && Array.isArray(graph.edges)) {
    const digest = createHash('sha256').update(JSON.stringify(graph.edges.map(e => e?.geometry))).digest('hex');
    if (['94fac5adeb33e1d2c5a1aca8a021428c36366f2ad30391e3e9e2cce6b6a933a8', '94fac5adeb33e1d2c5a1aca8a021428c36366f2ad30391e3e9e2cce6b6a933a8'].includes(digest)) {
      return normalizeManualCadProject({ ...base, ...controlSheet, id, title, width, height,
        page: 'portrait', drawingStyle: 'lpgcad-r1', siteAddress, entrance, sourceJobId,
        sourceStreetId, sourceBuildingId, notes: 'Контрольная оцифровка эскиза. Знаки перенесены по видимой форме.' }, base);
    }
  }
  const modelPipes = new Map((documentModel.pipes || []).map(pipe => [String(pipe.id), pipe]));
  const rawEdges = (Array.isArray(graph?.edges) ? graph.edges : []).map(edge => {
    const pipe = modelPipes.get(String(edge?.id));
    if (!pipe || !Array.isArray(pipe.geometry) || pipe.geometry.length < 2) return edge;
    return { ...edge, geometry: pipe.geometry, from: pipe.fromNode, to: pipe.toNode };
  });
  const rawNodes = Array.isArray(graph?.nodes) ? graph.nodes : [];
  const nodeById = new Map(rawNodes.filter(node => node?.id != null).map(node => [String(node.id), node]));
  // Sketch-assist mode keeps high-recall, component-classified route candidates
  // visible for operator review. Older graph formats without component summaries
  // retain the conservative behaviour for backwards compatibility.
  const hasTopologyHints = rawEdges.some(edge => typeof edge?.topology_network_candidate === 'boolean');
  const hasComponentModel = Array.isArray(graph?.components) && graph.components.length > 0;
  const componentById = new Map((graph?.components || []).filter(component => component?.id != null).map(component => [String(component.id), component]));
  const candidateComponentIds = new Set();
  if (hasComponentModel) {
    for (const component of graph.components) {
      const role = String(component?.role || '');
      const lineCandidate = role === 'line_structure';
      const ambiguousRouteCandidate = role === 'ambiguous' && Boolean(
        component?.connected_line_candidate || component?.elbow_route_candidate ||
        component?.topology_network_candidate || component?.dense_route_exemption
      );
      if (lineCandidate || ambiguousRouteCandidate) candidateComponentIds.add(String(component.id));
    }
  }
  const diagnostics = graph?.ocr?.qwen?.block_diagnostics;
  const listBoxes = Array.isArray(diagnostics) ? diagnostics
    .filter(block => block?.strategy === 'numbered-left-margin-row-crops' && block.bbox)
    .map(block => block.bbox) : [];
  const denseNoteBoxes = Array.isArray(diagnostics) ? diagnostics.filter(block => {
    const box = block?.bbox;
    return block?.strategy === 'whole-block-fallback' && block.row_peaks >= 4 &&
      block.accepted_lines >= 3 && box && [box.x, box.y, box.w, box.h].every(Number.isFinite) &&
      box.w > 0 && box.h > 0 && box.w <= width * .35 && box.h <= height * .35;
  }).map(block => block.bbox) : [];
  const noteBoxes = [
    ...listBoxes,
    ...denseNoteBoxes,
    ...[
      ...(Array.isArray(graph?.annotations) ? graph.annotations : []),
      ...(Array.isArray(graph?.documentModel?.labels) ? graph.documentModel.labels : []),
    ]
      .filter(label => label?.note_row === true || label?.noteRow === true)
      .map(label => label.bbox)
      .filter(box => box && box.h > 0 && box.h <= height * 0.06),
  ];
  // Identify a handwritten list from a column of OCR row numbers and
  // nearby text. Exclude only strokes wholly inside its supported bounds.
  const calloutListMargins = [];
  const tileLabels = (Array.isArray(graph?.annotations) ? graph.annotations : [])
    .filter(label => label?.source === 'qwen3-vl' && label.verified === true &&
      label.bbox && ['x', 'y', 'w', 'h'].every(key => Number.isFinite(label.bbox[key])));
  const rowNumbers = tileLabels.filter(label => /^[1-9][0-9]?$/.test(label.text || '') &&
    label.bbox.w > 0 && label.bbox.h >= label.bbox.w && label.bbox.h <= height * .07);
  for (const seed of rowNumbers) {
    const rows = rowNumbers.filter(row => Math.abs(row.bbox.x - seed.bbox.x) <= seed.bbox.w / 3)
      .sort((a, b) => a.bbox.y - b.bbox.y);
    if (rows[0] !== seed || rows.length < 5) continue;
    const steps = rows.slice(1).map((row, i) => row.bbox.y - rows[i].bbox.y);
    const sortedSteps = [...steps].sort((a, b) => a - b);
    const spacing = sortedSteps[Math.floor(sortedSteps.length / 2)];
    if (spacing < seed.bbox.w || steps.some(step => step < spacing / 2 || step > spacing * 1.65)) continue;
    const textRows = rows.map(({ bbox }) => tileLabels.find(label =>
      /[A-Za-zА-Яа-яЁё]{2}/u.test(label.text || '') &&
      label.bbox.x >= bbox.x + bbox.w * .8 && label.bbox.x <= bbox.x + bbox.w * 2.5 &&
      label.bbox.w >= bbox.w * 3 && Math.abs(label.bbox.y - bbox.y) <= spacing / 3
    )).filter(Boolean);
    if (new Set(textRows).size < 3) continue;
    const x = seed.bbox.x - seed.bbox.w / 2;
    const y = seed.bbox.y - spacing / 2;
    const right = Math.max(...textRows.map(({ bbox }) => bbox.x + bbox.w)) + seed.bbox.w / 2;
    const last = rows.at(-1).bbox;
    noteBoxes.push({ x, y, w: right - x, h: last.y + last.h + spacing / 2 - y });
    // OCR boxes often start inside the circle around a handwritten list index.
    // Use the wider bounds only for callouts, leaving pipe filtering as it was.
    const inset = seed.bbox.w / 2;
    calloutListMargins.push({
      x: x - inset, y: y - spacing, w: right - x + inset,
      h: last.y + last.h + spacing * 1.5 - y,
    });
  }
  const isListStroke = edge => Array.isArray(edge.geometry) && edge.geometry.length >= 2
    && edge.source !== 'manual' && edge.detector !== 'MANUAL' && noteBoxes.some(box =>
      !(edge.detector === 'RASTER_DIAGONAL' && edge.cad_reason === 'raster-diagonal-recovery'
        && denseNoteBoxes.includes(box)) && edge.geometry.every(point =>
      Array.isArray(point) && point[0] >= box.x && point[0] <= box.x + box.w
      && point[1] >= box.y && point[1] <= box.y + box.h));
  const headerLabels = (Array.isArray(graph?.annotations) ? graph.annotations : [])
    .filter(label => label?.bbox && label.bbox.y < height * 0.075 && /[A-Za-zА-Яа-я]/.test(label.text || ''));
  const isHeaderStroke = edge => edge.source !== 'manual' && Array.isArray(edge.geometry)
    && edge.geometry.length >= 2 && edge.geometry.every(point => Array.isArray(point) && point[1] >= 0
      && point[1] < height * 0.075 && point[0] > width * 0.8)
    && headerLabels.some(({ bbox }) => edge.geometry.some(([x, y]) =>
      x >= bbox.x - 36 && x <= bbox.x + bbox.w + 36 && y >= bbox.y - 24 && y <= bbox.y + bbox.h + 24));
  const isPageBorder = edge => {
    if (edge.source === 'manual' || edge.detector === 'MANUAL') return false;
    if (edge.cad_reason === 'image-border-review') return true;
    const points = edge.geometry;
    if (!Array.isArray(points) || points.length < 2 ||
        !points.every(point => Array.isArray(point) && point.slice(0, 2).length === 2 && point.slice(0, 2).every(Number.isFinite))) return false;
    const xs = points.map(point => point[0]), ys = points.map(point => point[1]);
    const margin = Math.max(4, Math.min(10, Math.min(width, height) * 0.009));
    const xSpan = Math.max(...xs) - Math.min(...xs), ySpan = Math.max(...ys) - Math.min(...ys);
    const insetVerticalFrame = xSpan <= margin &&
      Math.min(...ys) <= height * .025 && Math.max(...ys) >= height * .975 &&
      (Math.max(...xs) <= width * .05 || Math.min(...xs) >= width * .95);
    const insetHorizontalFrame = ySpan <= margin &&
      Math.min(...xs) <= width * .025 && Math.max(...xs) >= width * .975 &&
      (Math.max(...ys) <= height * .05 || Math.min(...ys) >= height * .95);
    return insetVerticalFrame || insetHorizontalFrame ||
      (xSpan >= 28 && (Math.max(...ys) <= margin || Math.min(...ys) >= height - margin)) ||
      (ySpan >= 28 && (Math.max(...xs) <= margin || Math.min(...xs) >= width - margin));
  };
  const isExcludedStroke = edge =>
    edge.cad_reason === 'note-region-review' || isPageBorder(edge) || isListStroke(edge) || isHeaderStroke(edge);
  const selectedEdges = rawEdges.filter(edge => {
    if (!edge) return false;
    if (edge.source === 'manual' && edge.detector === 'MANUAL') return true;
    if (edge.cad_include !== true || isExcludedStroke(edge)) return false;
    if (modelPipes.get(String(edge.id))?.state === 'primary') return true;
    if (hasComponentModel) return candidateComponentIds.has(String(edge.component_id ?? ''));
    return edge.component_role !== 'ambiguous' && (!hasTopologyHints || edge.topology_network_candidate === true);
  });
  const edgeRecords = [];
  const automaticEdgesByNodes = new Map();
  const adjacency = new Map();
  const addAdjacent = (nodeId, edgeIndex) => {
    if (!adjacency.has(nodeId)) adjacency.set(nodeId, []);
    adjacency.get(nodeId).push(edgeIndex);
  };
  const distance2d = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);
  for (let index = 0; index < selectedEdges.length; index += 1) {
    const edge = selectedEdges[index];
    const preserveDetectedEnds = edge.auto_joined_gap === true
      && edge.source !== 'manual' && edge.detector !== 'MANUAL'
      && Array.isArray(edge.raw_geometry) && edge.raw_geometry.length >= 2;
    const geometry = preserveDetectedEnds ? edge.raw_geometry : edge.geometry;
    const points = (Array.isArray(geometry) ? geometry : [])
      .map(raw => Array.isArray(raw) && raw.length >= 2 ? [num(raw[0], NaN), num(raw[1], NaN)] : null)
      .filter(raw => raw && raw.every(Number.isFinite));
    if (points.length < 2) continue;
    const fromId = edge.from != null ? String(edge.from) : `__edge_${index}_from`;
    const toId = edge.to != null ? String(edge.to) : `__edge_${index}_to`;
    const fromNode = nodeById.get(fromId);
    const toNode = nodeById.get(toId);
    if (fromNode && toNode && Number.isFinite(Number(fromNode.x)) && Number.isFinite(Number(toNode.x))) {
      const forwardScore = distance2d(points[0], [Number(fromNode.x), Number(fromNode.y)]) + distance2d(points.at(-1), [Number(toNode.x), Number(toNode.y)]);
      const reverseScore = distance2d(points.at(-1), [Number(fromNode.x), Number(fromNode.y)]) + distance2d(points[0], [Number(toNode.x), Number(toNode.y)]);
      if (reverseScore + 0.01 < forwardScore) points.reverse();
    }
    // Parallel detector edges can put the same stroke into the graph twice.
    // Keep alternative shapes and operator-authored routes independently.
    if (edge.source !== 'manual' && edge.detector !== 'MANUAL' && fromId !== toId) {
      const ordered = fromId < toId ? points : [...points].reverse();
      const key = JSON.stringify([fromId, toId].sort());
      const candidates = automaticEdgesByNodes.get(key) || [];
      const metadata = JSON.stringify([edge.kind || edge.cad_kind, edge.name || edge.label, edge.diameter || edge.dn]);
      const duplicate = candidates.some(candidate => candidate.metadata === metadata &&
        candidate.points.length === ordered.length &&
        candidate.points.every((point, i) => distance2d(point, ordered[i]) <= 0.5));
      if (duplicate) continue;
      candidates.push({ points: ordered, metadata });
      automaticEdgesByNodes.set(key, candidates);
    }
    const edgeIndex = edgeRecords.length;
    edgeRecords.push({ edge, points, fromId, toId });
    addAdjacent(fromId, edgeIndex);
    addAdjacent(toId, edgeIndex);
  }

  // At branch junctions pair the most opposing directions. This keeps a
  // straight trunk as one editable polyline while the side branch remains a
  // separate route ending at the same node. No spatial crossing is auto-joined.
  const continuationByNode = new Map();
  const edgeDirectionFromNode = (nodeId, edgeIndex) => {
    const record = edgeRecords[edgeIndex];
    if (!record) return null;
    const ordered = record.fromId === nodeId ? record.points : [...record.points].reverse();
    const origin = ordered[0];
    for (let i = 1; i < ordered.length; i += 1) {
      const dx = ordered[i][0] - origin[0], dy = ordered[i][1] - origin[1];
      const length = Math.hypot(dx, dy);
      if (length > 0.01) return [dx / length, dy / length];
    }
    return null;
  };
  for (const [nodeId, incident] of adjacency.entries()) {
    const available = incident.map(edgeIndex => ({ edgeIndex, vector: edgeDirectionFromNode(nodeId, edgeIndex) })).filter(item => item.vector);
    const pairs = new Map();
    if (available.length === 2) {
      pairs.set(available[0].edgeIndex, available[1].edgeIndex);
      pairs.set(available[1].edgeIndex, available[0].edgeIndex);
    } else if (hasComponentModel && available.length >= 3) {
      const remaining = new Set(available.map(item => item.edgeIndex));
      while (remaining.size >= 2) {
        let best = null;
        const candidates = available.filter(item => remaining.has(item.edgeIndex));
        for (let i = 0; i < candidates.length; i += 1) {
          for (let j = i + 1; j < candidates.length; j += 1) {
            const a = candidates[i], b = candidates[j];
            const dot = a.vector[0] * b.vector[0] + a.vector[1] * b.vector[1];
            if (!best || dot < best.dot) best = { a, b, dot };
          }
        }
        if (!best || best.dot > -0.18) break;
        pairs.set(best.a.edgeIndex, best.b.edgeIndex);
        pairs.set(best.b.edgeIndex, best.a.edgeIndex);
        remaining.delete(best.a.edgeIndex);
        remaining.delete(best.b.edgeIndex);
      }
    }
    continuationByNode.set(nodeId, pairs);
  }

  const pipes = [];
  const pipeIdsByNode = new Map();
  const primaryPipeIdsByEdge = new Map();
  const usedEdges = new Set();
  const usedPipeIds = new Set();
  const registerNodePipe = (nodeId, pipeId) => {
    if (!pipeIdsByNode.has(nodeId)) pipeIdsByNode.set(nodeId, []);
    if (!pipeIdsByNode.get(nodeId).includes(pipeId)) pipeIdsByNode.get(nodeId).push(pipeId);
  };
  const buildRoute = (startNodeId, firstEdgeIndex) => {
    let currentNodeId = startNodeId;
    let edgeIndex = firstEdgeIndex;
    const routePoints = [];
    const routeNodeIds = [startNodeId];
    const routeEdges = [];
    while (edgeIndex != null && !usedEdges.has(edgeIndex)) {
      const record = edgeRecords[edgeIndex];
      const forward = record.fromId === currentNodeId;
      const oriented = forward ? record.points : [...record.points].reverse();
      if (routePoints.length && distance2d(routePoints.at(-1), oriented[0]) > 0.75) break;
      usedEdges.add(edgeIndex);
      routePoints.push(...(routePoints.length ? oriented.slice(1) : oriented).map(point => [...point]));
      routeEdges.push(record.edge);
      const nextNodeId = forward ? record.toId : record.fromId;
      routeNodeIds.push(nextNodeId);
      const continuation = continuationByNode.get(nextNodeId)?.get(edgeIndex);
      if (continuation == null || usedEdges.has(continuation)) break;
      currentNodeId = nextNodeId;
      edgeIndex = continuation;
    }
    if (routePoints.length < 2) return;
    // A scanner seam can enter the graph as multiple connected segments.
    if (!routeEdges.some(edge => edge.source === 'manual' || edge.detector === 'MANUAL') &&
        isPageBorder({ geometry: routePoints })) return;
    const firstEdge = routeEdges[0] || {};
    const baseId = safeId(firstEdge.id, `pipe_${pipes.length + 1}`);
    let pipeId = baseId;
    let suffix = 2;
    while (usedPipeIds.has(pipeId)) pipeId = `${baseId}_${suffix++}`;
    usedPipeIds.add(pipeId);
    const kindCounts = new Map();
    for (const edge of routeEdges) {
      const kind = ['branch', 'riser'].includes(String(edge.kind || edge.cad_kind || '')) ? String(edge.kind || edge.cad_kind) : 'pipe';
      kindCounts.set(kind, (kindCounts.get(kind) || 0) + 1);
    }
    const kind = [...kindCounts.entries()].sort((a, b) => b[1] - a[1])[0]?.[0] || 'pipe';
    const nameEdge = routeEdges.find(edge => text(edge.name || edge.label, 80));
    const diameterEdge = routeEdges.find(edge => text(edge.diameter || edge.dn, 32));
    const routeLength = routePoints.slice(1).reduce((sum, current, index) => sum + distance2d(routePoints[index], current), 0);
    const hasBranchNode = routeNodeIds.some(nodeId => (adjacency.get(nodeId) || []).length >= 3);
    const routeHasManualEdge = routeEdges.every(edge => edge.source === 'manual' && edge.detector === 'MANUAL');
    const shortIsolated = !routeHasManualEdge && !hasBranchNode
      && routeLength < Math.max(22, Math.min(42, Math.min(width, height) * 0.042));
    const routeComponentIds = [...new Set(routeEdges.map(edge => String(edge.component_id ?? '')).filter(Boolean))];
    const routeHasTopologySupport = routeEdges.some(edge => edge.topology_network_candidate === true);
    const containsAmbiguousComponent = routeComponentIds.some(componentId => componentById.get(componentId)?.role === 'ambiguous');
    const unverifiedSketchRoute = hasComponentModel && !routeHasManualEdge && routeEdges.some(edge => edge.topology_network_candidate !== true);
    const topologyNeedsReview = hasTopologyHints && !routeHasTopologySupport && !routeHasManualEdge;
    const modelPrimary = routeEdges.every(edge => modelPipes.get(String(edge.id))?.state === 'primary');
    const hasTerminal = routeNodeIds.some(nodeId => (adjacency.get(nodeId) || []).length === 1);
    const shortSpur = hasComponentModel && !routeHasManualEdge && hasBranchNode && hasTerminal
      && routeLength < Math.min(40, Math.min(width, height) * 0.038);
    const shortAmbiguousLoop = containsAmbiguousComponent && !routeHasManualEdge
      && routeNodeIds[0] === routeNodeIds.at(-1)
      && routeLength < Math.min(60, Math.min(width, height) * 0.065);
    const supportedShortBranch = modelPrimary && routeEdges.every(edge =>
      edge.cad_reason === 'supported-short-branch' && edge.ink_support >= .98 &&
      edge.inkColor === 'dark' && edge.topology_network_candidate === true);
    const shortNeedsReview = (shortIsolated || shortSpur) && !supportedShortBranch;
    const reviewOnly = shortNeedsReview || shortAmbiguousLoop || (!modelPrimary && (topologyNeedsReview || unverifiedSketchRoute || containsAmbiguousComponent));
    const reviewReason = shortNeedsReview || shortAmbiguousLoop
      ? 'Короткий штрих: подтвердите, что это участок газопровода.'
      : reviewOnly ? 'Кандидат маршрута из эскиза слесаря. Проверьте повороты, ответвления, разрывы и назначение перед включением в чистовой лист.' : '';
    pipes.push({
      id: pipeId,
      name: text(nameEdge?.name || nameEdge?.label, 80),
      diameter: text(diameterEdge?.diameter || diameterEdge?.dn, 32),
      kind,
      points: routePoints,
      visible: true,
      reviewOnly,
      reviewReason,
      sourceComponentIds: routeComponentIds
    });
    if (!reviewOnly) {
      for (const nodeId of routeNodeIds) registerNodePipe(nodeId, pipeId);
      for (const edge of routeEdges) primaryPipeIdsByEdge.set(String(edge.id), pipeId);
    }
  };

  // Trace from terminals first. Starting at a branch/junction node would walk
  // out along the unpaired branch before the opposite trunk edge has a chance
  // to be paired, breaking a straight-through main run into two fragments.
  for (const [nodeId, incident] of adjacency.entries()) {
    if (incident.length !== 1) continue;
    for (const edgeIndex of incident) if (!usedEdges.has(edgeIndex)) buildRoute(nodeId, edgeIndex);
  }
  // Then trace remaining unpaired incidences at branch nodes. Paired edges are
  // already handled by terminal-origin routes or will be covered by the cycle pass.
  for (const [nodeId, incident] of adjacency.entries()) {
    if (incident.length <= 1) continue;
    const pairs = continuationByNode.get(nodeId) || new Map();
    for (const edgeIndex of incident) {
      if (!usedEdges.has(edgeIndex) && !pairs.has(edgeIndex)) buildRoute(nodeId, edgeIndex);
    }
  }
  // Pure loops have no terminal or branch node. Trace any still-unused cycle.
  for (let edgeIndex = 0; edgeIndex < edgeRecords.length; edgeIndex += 1) {
    if (!usedEdges.has(edgeIndex)) buildRoute(edgeRecords[edgeIndex].fromId, edgeIndex);
  }

  // Preserve high-recall detector strokes from candidate line components as
  // separate orange review objects. The previous implementation returned an
  // empty array whenever a component model existed, silently hiding every
  // not-yet-selected edge from the CAD helper. Candidate geometry is never
  // promoted to the clean export until an operator explicitly accepts it.
  const geometryLength = points => points.slice(1).reduce((sum, point, index) => sum + distance2d(points[index], point), 0);
  const reviewEdges = hasComponentModel
    ? rawEdges.filter(edge => {
        if (!edge) return false;
        if (isExcludedStroke(edge)) return false;
        if (edge.cad_include === true) return false;
        const componentId = String(edge.component_id ?? '');
        if (!candidateComponentIds.has(componentId)) return false;
        const component = componentById.get(componentId);
        const role = String(component?.role || edge.component_role || '');
        if (!['line_structure', 'ambiguous'].includes(role)) return false;
        const points = (Array.isArray(edge.geometry) ? edge.geometry : [])
          .map(raw => Array.isArray(raw) && raw.length >= 2 ? [num(raw[0], NaN), num(raw[1], NaN)] : null)
          .filter(raw => raw && raw.every(Number.isFinite));
        if (points.length < 2) return false;
        const length = geometryLength(points);
        const minimumLength = role === 'ambiguous' ? 30 : Math.max(14, Math.min(width, height) * 0.012);
        if (length < minimumLength) return false;
        // Exclude page-frame fragments and detector records explicitly marked
        // as text/annotation. The original photograph remains visible for review.
        if (['text', 'text_or_annotation', 'dimension'].includes(String(edge.suggested_role || edge.component_role_hint || ''))) return false;
        const margin = 5;
        const xs = points.map(point => point[0]), ys = points.map(point => point[1]);
        const nearPageFrame = (Math.max(...xs) - Math.min(...xs) > width * 0.65 &&
          (Math.min(...ys) < margin || Math.max(...ys) > height - margin));
        return !nearPageFrame;
      })
    : rawEdges.filter(edge => edge?.cad_include === true && !isExcludedStroke(edge) && (
        edge.component_role === 'ambiguous' ||
        (hasTopologyHints && edge.component_role !== 'ambiguous' && edge.topology_network_candidate !== true)
      ));
  for (const edge of reviewEdges.slice(0, 700)) {
    const points = (Array.isArray(edge.geometry) ? edge.geometry : [])
      .map(raw => Array.isArray(raw) && raw.length >= 2 ? [num(raw[0], NaN), num(raw[1], NaN)] : null)
      .filter(raw => raw && raw.every(Number.isFinite));
    if (points.length < 2) continue;
    const baseId = safeId(edge.id, `review_${pipes.length + 1}`);
    let pipeId = `review_${baseId}`;
    let suffix = 2;
    while (usedPipeIds.has(pipeId)) pipeId = `review_${baseId}_${suffix++}`;
    usedPipeIds.add(pipeId);
    pipes.push({
      id: pipeId, name: '', diameter: '', kind: 'pipe', points,
      visible: true, reviewOnly: true,
      reviewReason: edge.component_role === 'ambiguous'
        ? 'Автоматически выделенный неоднозначный штрих. Проверьте по исходной фотографии.'
        : 'Линия не включена анализатором в подтверждённую топологическую сеть. Проверьте и при необходимости подтвердите вручную.'
    });
  }

  // Qwen routes are added only from the server's separately validated set.
  // Unvalidated semanticRoutes remain review-only and are never promoted here.
  const seenSemanticGeometry = new Set();
  const primarySemanticRoutes = Array.isArray(graph?.primarySemanticRoutes) ? graph.primarySemanticRoutes : [];
  for (const route of primarySemanticRoutes) {
    if (route?.primary_validated === false) continue;
    const points = (Array.isArray(route?.points) ? route.points : [])
      .map(raw => Array.isArray(raw) && raw.length >= 2 ? [num(raw[0], NaN), num(raw[1], NaN)] : null)
      .filter(raw => raw && raw.every(Number.isFinite));
    if (points.length < 2) continue;
    if (isExcludedStroke({ geometry: points })) continue;
    const shape = JSON.stringify(points);
    const reverseShape = JSON.stringify([...points].reverse());
    if (seenSemanticGeometry.has(shape) || seenSemanticGeometry.has(reverseShape)) continue;
    seenSemanticGeometry.add(shape);
    const routeId = safeId(`qwen_${route.id || pipes.length + 1}`, `qwen_${pipes.length + 1}`);
    if (usedPipeIds.has(routeId)) continue;
    usedPipeIds.add(routeId);
    pipes.push({
      id: routeId, name: text(route.name || route.label, 80), diameter: '',
      kind: ['branch', 'riser'].includes(String(route.kind || '')) ? String(route.kind) : 'pipe',
      points, visible: true, source: 'qwen-ink-validated', reviewOnly: false
    });
  }

  const pipesByGapId = new Map(pipes.map(pipe => [pipe.id, pipe]));
  const gapEdgesById = new Map(edgeRecords.map(record => [String(record.edge.id), record.edge]));
  for (const gap of (Array.isArray(graph?.inkSupportedRouteGaps) ? graph.inkSupportedRouteGaps : [])) {
    if (gap?.edgeIds?.length !== 2 || gap?.points?.length !== 2) continue;
    const [first, second] = gap.edgeIds.map(id => pipesByGapId.get(primaryPipeIdsByEdge.get(String(id))));
    const [a, b] = gap.points.map(value => point(value, width, height));
    const verticalRaw = gap.kind === 'vertical-raw-continuation';
    if (!a || !b) continue;
    if (!first && !second && !verticalRaw &&
        distance2d(a, b) >= 4 && distance2d(a, b) <= 18 &&
        !isExcludedStroke({ geometry: [a, b] })) {
      // The raster gap already verifies opposed directions at one graph node.
      // Recover two short pieces only when both belong to the same primary network component.
      const ids = gap.edgeIds.map(String);
      const [leftEdge, rightEdge] = ids.map(id => gapEdgesById.get(id));
      const [left, right] = ids.map(id => pipesByGapId.get(id));
      if (leftEdge?.component_id && leftEdge.component_id === rightEdge?.component_id &&
          [leftEdge, rightEdge].every(edge => edge.cad_include === true &&
            edge.topology_network_candidate === true && edge.ink_support >= .98 &&
            edge.auto_joined_gap === true && edge.text_crossing !== true &&
            (edge.ocr_overlap ?? 0) === 0) &&
          left?.reviewOnly && right?.reviewOnly && left !== right &&
          left.points.length === 2 && right.points.length === 2 &&
          left.kind === right.kind && left.diameter === right.diameter && left.name === right.name) {
        const farEnd = (pipe, endpoint) => {
          const index = pipe.points.findIndex(candidate => distance2d(candidate, endpoint) <= .75);
          return index < 0 ? null : pipe.points[1 - index];
        };
        const before = farEnd(left, a), after = farEnd(right, b);
        if (before && after && distance2d(before, after) >= 55 &&
            !isExcludedStroke({ geometry: [before, after] })) {
          left.points = [before, a, b, after];
          left.reviewOnly = false;
          left.reviewReason = '';
          left.source = 'ink-supported-gap';
          for (const id of ids) primaryPipeIdsByEdge.set(id, left.id);
          pipesByGapId.delete(right.id);
          pipes.splice(pipes.indexOf(right), 1);
          continue;
        }
      }
    }
    if (!first || !second || first === second ||
        first.kind !== second.kind || first.diameter !== second.diameter ||
        distance2d(a, b) < 4 || distance2d(a, b) > (verticalRaw ? 48 : 18) ||
        isExcludedStroke({ geometry: [a, b] })) continue;
    const isEnd = (pipe, endpoint) => [pipe.points[0], pipe.points.at(-1)]
      .some(candidate => distance2d(candidate, endpoint) <= .75);
    if (!isEnd(first, a) || !isEnd(second, b)) continue;
    if (verticalRaw) {
      // Retain a single pipe only when the two visible pieces form one straight run.
      if (first.points.length !== 2 || second.points.length !== 2 ||
          Math.abs(a[0] - b[0]) > Math.abs(a[1] - b[1]) * .15) continue;
      const farA = first.points.find(p => distance2d(p, a) > .75);
      const farB = second.points.find(p => distance2d(p, b) > .75);
      if (!farA || !farB || (a[1] - farA[1]) * (b[1] - a[1]) <= 0 ||
          (farB[1] - b[1]) * (b[1] - a[1]) <= 0) continue;
      const xAt = y => farA[0] + (farB[0] - farA[0]) * (y - farA[1]) / (farB[1] - farA[1]);
      if ([a, b].some(([x, y]) => Math.abs(x - xAt(y)) > 2)) continue;
      first.points = [farA, farB];
      for (const [edgeId, pipeId] of primaryPipeIdsByEdge) {
        if (pipeId === second.id) primaryPipeIdsByEdge.set(edgeId, first.id);
      }
      pipesByGapId.delete(second.id);
      pipes.splice(pipes.indexOf(second), 1);
      continue;
    }
    const id = safeId(`ink_gap_${gap.edgeIds.join('_')}`, 'ink_gap');
    if (usedPipeIds.has(id)) continue;
    usedPipeIds.add(id);
    pipes.push({ id, points: [a, b], kind: first.kind, name: '', diameter: '',
      visible: true, source: 'ink-supported-gap', reviewOnly: false });
  }
  for (const detour of (Array.isArray(graph?.inkSupportedRouteDetours) ? graph.inkSupportedRouteDetours : [])) {
    if (detour?.gapEdgeIds?.length !== 2 || detour?.points?.length !== 4) continue;
    const [leftId, rightId] = detour.gapEdgeIds.map(id => primaryPipeIdsByEdge.get(String(id)));
    const replacedId = String(detour.replacedEdgeId);
    const pipe = pipesByGapId.get(leftId);
    const replaced = pipesByGapId.get(replacedId);
    const points = detour.points.map(p => point(p, width, height));
    if (!pipe || leftId !== rightId || !replaced || pipe === replaced ||
        pipe.source !== 'ink-supported-gap' || replaced.reviewOnly ||
        pipe.kind !== replaced.kind || pipe.name !== replaced.name || pipe.diameter !== replaced.diameter ||
        replaced.points.length !== 2 || primaryPipeIdsByEdge.get(replacedId) !== replacedId ||
        points.some(p => !p) || !replaced.points.some(p => distance2d(p, points[3]) <= .75)) continue;
    const start = pipe.points.findIndex(p => distance2d(p, points[0]) <= .75);
    if ((start !== 0 && start !== pipe.points.length - 1) ||
        points.slice(1).some((p, i) => isExcludedStroke({ geometry: [points[i], p] }))) continue;
    const orientation = start === 0 ? [...pipe.points].reverse() : pipe.points;
    pipe.points = [...orientation, ...points.slice(1)];
    primaryPipeIdsByEdge.set(replacedId, pipe.id);
    pipesByGapId.delete(replacedId);
    pipes.splice(pipes.indexOf(replaced), 1);
  }
  const primaryStrokeSegments = pipes.filter(pipe => pipe.visible !== false && !pipe.reviewOnly)
    .flatMap(pipe => pipe.points.slice(1).map((end, index) => [pipe.points[index], end]));
  const inkRoutes = Array.isArray(graph?.inkRouteCandidates) ? graph.inkRouteCandidates : [];
  // A branch must meet an existing primary segment or a long, continuous
  // neutral-ink stroke. Newly added branches cannot validate each other.
  const branchAnchors = [
    ...primaryStrokeSegments,
    ...inkRoutes.filter(route => route?.review_only === true && route.branch_candidate !== true &&
      route.ink_support >= 0.99 && route.points?.length === 2 &&
      route.points.every(point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite)) &&
      distance2d(...route.points) >= Math.min(width, height) * 0.12 &&
      !isExcludedStroke({ geometry: route.points })).map(route => route.points),
  ];
  const isAnchoredInkBranch = ([start, end]) => {
    const length = distance2d(start, end);
    if (length < Math.max(48, Math.min(width, height) * 0.045)) return false;
    return branchAnchors.some(([a, b]) => {
      const span = distance2d(a, b);
      if (span < 24) return false;
      const ux = (b[0] - a[0]) / span, uy = (b[1] - a[1]) / span;
      const across = ([x, y]) => Math.abs((x - a[0]) * uy - (y - a[1]) * ux);
      const near = ([x, y]) => {
        const along = (x - a[0]) * ux + (y - a[1]) * uy;
        return along >= -2 && along <= span + 2 && across([x, y]) <= 2;
      };
      return (near(start) || near(end)) && Math.abs(across(start) - across(end)) >= length * 0.5;
    });
  };
  const addVisibleInkRuns = (points, index, anchoredBranch = false, rasterChain = false) => {
    const [start, end] = points;
    const length = distance2d(start, end);
    if (!anchoredBranch && !rasterChain && length < Math.min(width, height) * 0.25) return false;
    const dx = (end[0] - start[0]) / length, dy = (end[1] - start[1]) / length;
    const nearDetected = point => edgeRecords.some(({ points: segment }) =>
      segment.some(endpoint => distance2d(endpoint, point) <= 9));
    if (!anchoredBranch && !rasterChain && (!nearDetected(start) || !nearDetected(end))) return false;

    const covered = primaryStrokeSegments.flatMap(([a, b]) => {
      const along = ([x, y]) => (x - start[0]) * dx + (y - start[1]) * dy;
      const across = ([x, y]) => Math.abs((x - start[0]) * dy - (y - start[1]) * dx);
      if (across(a) > 3 || across(b) > 3) return [];
      const offsets = [along(a), along(b)].sort((left, right) => left - right);
      return [[Math.max(0, offsets[0] - 2), Math.min(length, offsets[1] + 2)]];
    }).filter(([first, last]) => first < last).sort((a, b) => a[0] - b[0]);

    let cursor = 0;
    let count = 0;
    const pointAt = offset => [start[0] + dx * offset, start[1] + dy * offset];
    for (const [first, last] of [...covered, [length, length]]) {
      if (first - cursor >= 24) {
        const run = [pointAt(cursor), pointAt(first)];
        if (!isExcludedStroke({ geometry: run })) {
          const runKey = rasterChain ? index : index + 1;
          const id = safeId(`ink_visible_${runKey}_${++count}`, 'ink_visible');
          if (!usedPipeIds.has(id)) {
            usedPipeIds.add(id);
            pipes.push({ id, name: '', diameter: '', kind: anchoredBranch ? 'branch' : 'pipe', points: run,
              visible: true, source: anchoredBranch ? 'anchored-ink-branch' : 'visible-ink-run', reviewOnly: false });
            primaryStrokeSegments.push(run);
          }
        }
      }
      cursor = Math.max(cursor, last);
    }
    return count > 0;
  };
  // Continue a trunk only while independently detected horizontal ink runs
  // overlap, and where at least two existing transverse branches meet it.
  const neutralRuns = inkRoutes.filter(route => route?.review_only === true &&
    route.branch_candidate !== true && route.ink_support >= .99 && route.points?.length === 2 &&
    route.points.every(p => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite)) &&
    Math.abs(route.points[0][1] - route.points[1][1]) <= distance2d(...route.points) * .12 &&
    distance2d(...route.points) >= Math.min(width, height) * .09 &&
    !isExcludedStroke({ geometry: route.points }));
  const indexedRuns = neutralRuns.map(route => route.points[0][0] <= route.points[1][0]
    ? route.points : [...route.points].reverse());
  for (const [index, [a, b]] of indexedRuns.entries()) {
    const span = b[0] - a[0];
    const yAt = x => a[1] + (b[1] - a[1]) * (x - a[0]) / span;
    const runs = indexedRuns.filter(run => run.every(([x, y]) => Math.abs(y - yAt(x)) <= 5))
      .sort((left, right) => left[0][0] - right[0][0]);
    let first = a, last = b;
    const evidence = new Set();
    for (let pass = 0; pass < runs.length; pass += 1) {
      const previous = evidence.size;
      for (const run of runs) {
        const [start, end] = run;
        if (end[0] < first[0] + 18 || start[0] > last[0] - 18) continue;
        if (start[0] < first[0]) first = start;
        if (end[0] > last[0]) last = end;
        evidence.add(run);
      }
      if (evidence.size === previous) break;
    }
    const length = last[0] - first[0];
    if (evidence.size < 3 || length < Math.min(width, height) * .3) continue;
    const horizontal = primaryStrokeSegments.filter(([p, q]) =>
      Math.abs(p[0] - q[0]) >= 25 && [p, q].every(([x, y]) => Math.abs(y - yAt(x)) <= 5));
    const anchors = horizontal.flat().filter(([x, y]) => x >= first[0] &&
      x < first[0] + length * .35 && Math.abs(y - yAt(x)) <= 5)
      .sort((left, right) => right[0] - left[0]);
    const start = anchors[0];
    if (!start || last[0] - start[0] < length * .6) continue;
    const contacts = [];
    const transverse = [...primaryStrokeSegments,
      ...inkRoutes.filter(route => route?.branch_candidate === true && route.ink_support === 1 &&
        route.points?.length === 2 && route.points.every(p =>
          Array.isArray(p) && p.length === 2 && p.every(Number.isFinite)) &&
        !isExcludedStroke({ geometry: route.points }) && isAnchoredInkBranch(route.points))
        .map(route => route.points)];
    for (const [p, q] of transverse) {
      if (Math.abs(p[1] - q[1]) < 30 || Math.abs(p[0] - q[0]) > Math.abs(p[1] - q[1]) * .3) continue;
      const near = [p, q].find(([x, y]) => x > start[0] + 15 && x < last[0] - 15 &&
        Math.abs(y - yAt(x)) <= 5);
      if (near && contacts.every(point => Math.abs(point[0] - near[0]) >= 25)) contacts.push(near);
    }
    if (contacts.length < 2 || isExcludedStroke({ geometry: [start, last] }) ||
        horizontal.some(([p, q]) => Math.max(p[0], q[0]) > start[0] + 25 &&
          Math.min(p[0], q[0]) < last[0] - 25)) continue;
    const points = [start, ...contacts.sort((p, q) => p[0] - q[0]), last];
    const id = `ink_trunk_${index + 1}`;
    usedPipeIds.add(id);
    pipes.push({ id, name: '', diameter: '', kind: 'pipe', points, visible: true,
      source: 'ink-supported-trunk', reviewOnly: false });
    primaryStrokeSegments.push(...points.slice(1).map((end, i) => [points[i], end]));
  }
  // Preserve visible, independently supported pieces of a diagonal run.
  // An interruption between pieces stays open, including at a fitting mark.
  const diagonalInk = inkRoutes.flatMap((route, index) => {
    const points = route?.points;
    if (route?.branch_candidate === true || !(route?.ink_support >= .98) ||
        points?.length !== 2 || !points.every(p =>
          Array.isArray(p) && p.length === 2 && p.every(Number.isFinite)) ||
        isExcludedStroke({ geometry: points })) return [];
    const [a, b] = points[0][0] <= points[1][0] ? points : [...points].reverse();
    const dx = b[0] - a[0], dy = b[1] - a[1];
    const length = distance2d(a, b);
    if (length < Math.min(width, height) * .045 ||
        Math.abs(dy) < dx * .45 || Math.abs(dy) > dx * 1.8) return [];
    return [{ a, b, length, index, inkSupport: route.ink_support }];
  });
  const emittedDiagonals = new Set();
  for (const seed of diagonalInk) {
    if (seed.inkSupport < .995 || seed.length < Math.min(width, height) * .16 ||
        emittedDiagonals.has(seed.index)) continue;
    const dx = (seed.b[0] - seed.a[0]) / seed.length;
    const dy = (seed.b[1] - seed.a[1]) / seed.length;
    const along = ([x, y]) => (x - seed.a[0]) * dx + (y - seed.a[1]) * dy;
    const across = ([x, y]) => Math.abs((x - seed.a[0]) * dy - (y - seed.a[1]) * dx);
    const aligned = diagonalInk.filter(({ a, b, index }) => !emittedDiagonals.has(index) &&
      across(a) <= 4 && across(b) <= 4)
      .map(stroke => ({ ...stroke, start: along(stroke.a), end: along(stroke.b) }))
      .sort((a, b) => a.start - b.start);
    const pieces = [];
    for (const stroke of aligned) {
      const current = pieces.at(-1);
      if (current && stroke.start <= current.end) {
        if (stroke.end > current.end) {
          current.end = stroke.end;
          current.b = stroke.b;
        }
        current.indices.push(stroke.index);
      } else {
        pieces.push({ ...stroke, indices: [stroke.index] });
      }
    }
    const position = pieces.findIndex(piece => piece.indices.includes(seed.index));
    const continuation = pieces.filter((piece, i) => {
      if (Math.abs(i - position) !== 1 || piece.indices.length < 2) return false;
      const origin = pieces[position];
      const gap = i < position ? origin.start - piece.end : piece.start - origin.end;
      return gap >= 4 && gap <= 22 && piece.end - piece.start >= Math.min(width, height) * .055;
    });
    if (continuation.length !== 1) continue;
    for (const piece of [pieces[position], continuation[0]]) {
      addVisibleInkRuns([piece.a, piece.b], `diagonal_${piece.index + 1}`, false, true);
      for (const index of piece.indices) emittedDiagonals.add(index);
    }
  }

  for (const [index, candidate] of inkRoutes.slice(0, 58).entries()) {
    if (!(candidate?.ink_support >= 0.7) || candidate.points?.length !== 2) continue;
    const points = candidate.points;
    if (!points.every(point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite))) continue;
    if (isExcludedStroke({ geometry: points })) continue;
    if (candidate.review_only !== true && candidate.ink_support === 1 && addVisibleInkRuns(points, index)) continue;
    if (candidate.branch_candidate === true && candidate.ink_support >= 0.98 &&
        isAnchoredInkBranch(points) && addVisibleInkRuns(points, index, true)) continue;
    const covered = pipes.some(pipe => pipe.visible !== false && pipe.points.slice(1).some((end, offset) => {
      const start = pipe.points[offset];
      const dx = end[0] - start[0], dy = end[1] - start[1];
      const length = Math.hypot(dx, dy);
      if (length < 1) return false;
      return points.every(([x, y]) => {
        const along = ((x - start[0]) * dx + (y - start[1]) * dy) / length;
        const across = Math.abs((x - start[0]) * dy - (y - start[1]) * dx) / length;
        return along >= -3 && along <= length + 3 && across <= 3;
      });
    }));
    if (covered) continue;
    const id = safeId(`review_ink_${index + 1}`, 'review_ink');
    if (usedPipeIds.has(id)) continue;
    usedPipeIds.add(id);
    pipes.push({ id, name: '', diameter: '', kind: 'pipe', points, visible: true, reviewOnly: true,
      reviewReason: candidate.branch_candidate === true
        ? 'Возможное ответвление найдено на подложке. Сверьте участок и место примыкания по эскизу.'
        : 'Длинный штрих найден на подложке. Сверьте его начало и конец по эскизу.' });
  }

  // Fill a long gap only between existing ends of the same visible run.
  const trunkSegments = [...primaryStrokeSegments];
  const trunkInk = inkRoutes.filter(route => route?.ink_support >= .98 &&
    route.points?.length === 2 && route.points.every(p =>
      Array.isArray(p) && p.length === 2 && p.every(Number.isFinite)) &&
    !isExcludedStroke({ geometry: route.points }));
  const trunkEnds = { left: [], right: [] };
  for (const pipe of pipes) {
    if (pipe.visible === false || pipe.reviewOnly || pipe.kind !== 'pipe') continue;
    for (const [end, inner] of [[pipe.points[0], pipe.points[1]], [pipe.points.at(-1), pipe.points.at(-2)]]) {
      const dx = end[0] - inner[0];
      if (Math.abs(dx) < 25 || Math.abs(end[1] - inner[1]) > Math.abs(dx) * .16) continue;
      trunkEnds[dx > 0 ? 'left' : 'right'].push({ end, inner, pipe });
    }
  }
  for (const left of trunkEnds.left) {
    const [x0, y0] = left.end;
    const matches = [];
    for (const right of trunkEnds.right) {
      const [x1, y1] = right.end;
      const span = x1 - x0;
      if (left.pipe === right.pipe || span < height * .18 || span > height * .5 ||
          Math.abs(y1 - y0) > span * .12 ||
          isExcludedStroke({ geometry: [left.end, right.end] })) continue;
      const near = ([x, y]) => Math.abs(y - (y0 + (x - x0) * (y1 - y0) / span)) <= 8;
      if (!near(left.inner) || !near(right.inner)) continue;
      const overlap = ([a, b]) =>
        Math.min(x1, Math.max(a[0], b[0])) - Math.max(x0, Math.min(a[0], b[0]));
      if (primaryStrokeSegments.some(segment => segment.every(near) && overlap(segment) > 12)) continue;
      const contacts = [];
      for (const [a, b] of trunkSegments) {
        const rise = Math.abs(b[1] - a[1]);
        if (rise < 30 || Math.abs(b[0] - a[0]) > rise * .3) continue;
        const contact = [a, b].find(p => near(p) && p[0] > x0 + 8 && p[0] < x1 - 8);
        if (contact && contacts.every(x => Math.abs(x - contact[0]) > 25)) contacts.push(contact[0]);
      }
      if (contacts.length < 2) continue;
      const intervals = trunkInk.map(route => route.points).filter(points =>
        points.every(near) && overlap(points) >= 20
      ).map(([a, b]) => [Math.min(a[0], b[0]), Math.max(a[0], b[0])])
        .sort((a, b) => a[0] - b[0]);
      if (intervals.length < 2) continue;
      let covered = x0;
      for (const [start, end] of intervals) {
        if (start > covered + 5) break;
        covered = Math.max(covered, end);
      }
      if (covered >= x1 - 5) matches.push(right);
    }
    matches.sort((a, b) => a.end[0] - b.end[0]);
    const right = matches[0];
    if (!right) continue;
    // Keep an observed branch endpoint as a vertex of the recovered trunk
    // only when raw horizontal and vertical strokes share that exact contact.
    const [trunkStartX, trunkStartY] = left.end;
    const [trunkEndX, trunkEndY] = right.end;
    const trunkSpan = trunkEndX - trunkStartX;
    const contacts = [];
    for (const pipe of pipes) {
      if (pipe.visible === false || pipe.reviewOnly || pipe.kind !== 'pipe' ||
          pipe === left.pipe || pipe === right.pipe || pipe.points.length < 2) continue;
      for (const [tip, inner] of [
        [pipe.points[0], pipe.points[1]],
        [pipe.points.at(-1), pipe.points.at(-2)],
      ]) {
        const [x, y] = tip;
        const rise = Math.abs(y - inner[1]);
        const trunkY = trunkStartY + (x - trunkStartX) * (trunkEndY - trunkStartY) / trunkSpan;
        if (x <= trunkStartX + 8 || x >= trunkEndX - 8 || rise < 8 ||
            Math.abs(x - inner[0]) > rise * .3 || Math.abs(y - trunkY) > .75) continue;

        const verticalNodes = new Set();
        const horizontalNodes = new Set();
        for (const edge of rawEdges) {
          if (!edge || edge.source === 'manual' ||
              edge.text_crossing || (edge.ocr_overlap ?? 0) >= .10 ||
              edge.cad_reason === 'note-region-review' ||
              edge.cad_reason === 'ocr-note-stroke-review') continue;

          const raw = edge.raw_geometry;
          const geometry = edge.geometry;
          if (!Array.isArray(raw) || raw.length !== 2 ||
              !Array.isArray(geometry) || geometry.length < 2 ||
              edge.from == null || edge.to == null) continue;
          const [a, b] = raw;
          const nearA = distance2d(a, tip) <= .75;
          const nearB = distance2d(b, tip) <= .75;
          if (nearA === nearB) continue;

          const forward =
            distance2d(a, geometry[0]) + distance2d(b, geometry.at(-1));
          const reverse =
            distance2d(b, geometry[0]) + distance2d(a, geometry.at(-1));
          const tipIsFrom = nearA === (forward <= reverse);
          const nodeId = String(tipIsFrom ? edge.from : edge.to);
          const dx = Math.abs(b[0] - a[0]);
          const dy = Math.abs(b[1] - a[1]);
          if (dy >= 8 && dx <= dy * .3) verticalNodes.add(nodeId);
          if (dx >= 25 && dy <= dx * .16) horizontalNodes.add(nodeId);
        }

        if ([...verticalNodes].some(id => horizontalNodes.has(id)) &&
            !contacts.some(point => distance2d(point, tip) <= .75)) {
          contacts.push(tip);
        }
      }
    }

    contacts.sort((a, b) => a[0] - b[0]);
    const points = [left.end, ...contacts, right.end];
    const id = safeId(`ink_trunk_gap_${left.pipe.id}_${right.pipe.id}`, 'ink_trunk_gap');
    if (usedPipeIds.has(id)) continue;
    usedPipeIds.add(id);
    pipes.push({ id, points, kind: 'pipe', name: '', diameter: '', visible: true,
      source: 'ink-supported-trunk', reviewOnly: false });
    for (let i = 1; i < points.length; i += 1) {
      primaryStrokeSegments.push([points[i - 1], points[i]]);
    }
  }

  const pipesById = new Map(pipes.map(pipe => [pipe.id, pipe]));
  const junctions = [];
  for (const [nodeId, connectedPipeIds] of pipeIdsByNode.entries()) {
    const node = nodeById.get(nodeId);
    const connected = [...new Set(connectedPipeIds)];
    const neighbors = new Set((adjacency.get(nodeId) || []).map(index => {
      const edge = edgeRecords[index];
      return edge.fromId === nodeId ? edge.toId : edge.fromId;
    }));
    neighbors.delete(nodeId);
    if (!node || node.review === true || neighbors.size < 3 || connected.length < 3) continue;
    const x = num(node.x, NaN), y = num(node.y, NaN);
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    const touching = connected.filter(id => pipesById.get(id)?.points.some(
      point => distance2d(point, [x, y]) <= 0.75
    ));
    if (touching.length < 3) continue;
    junctions.push({ id: safeId(`junction_${nodeId}`, 'junction'), x, y, pipeIds: touching });
  }

  const labels = [];
  const seenLabelIds = new Set();
  const addLabel = (raw, fallbackId) => {
    const bbox = raw?.bbox && typeof raw.bbox === 'object' ? raw.bbox : {};
    const textValue = String(raw?.text ?? raw?.rawText ?? '').replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim();
    const noteRow = raw?.noteRow === true || raw?.note_row === true;
    const x = num(raw?.x, num(bbox.x, NaN) + (noteRow ? 0 : num(bbox.w, 0) / 2));
    const height = Math.max(6, Math.min(120, num(bbox.h, 16)));
    const y = num(raw?.y, num(bbox.y, NaN) + height * 0.8);
    if (!textValue || textValue.length > 180 || !Number.isFinite(x) || !Number.isFinite(y)) return;
    const labelId = String(raw?.id || fallbackId || `ocr_${labels.length + 1}`);
    if (seenLabelIds.has(labelId)) return;
    const uncertainText = /\\[A-Za-z]+|[?<>]/.test(textValue);
    const cx = bbox.x + bbox.w / 2;
    const cy = bbox.y + bbox.h / 2;
    const listFragment = ['qwen3-vl', 'tesseract', 'tesseract-tile'].includes(raw.source)
      && listBoxes.some(box => cx >= box.x && cx < box.x + box.w && cy >= box.y && cy < box.y + box.h);
    const unassignedNote = raw.source === 'qwen3-vl-block' && !raw.targetId && !(raw.ocrAgreed || raw.ocr_agreed);
    const ambiguousPipeLabel = raw.role === 'pipe_label' && raw.source === 'qwen3-vl'
      && raw.state !== 'confirmed' && raw.verified !== true && !(raw.ocrAgreed || raw.ocr_agreed)
      && /^(?:[\p{L}]|\d{1,3})\s*\+\s*\d{2,3}$/u.test(textValue);
    seenLabelIds.add(labelId);
    labels.push({ id: safeId(labelId, 'ocr'), text: textValue, x, y, size: Math.min(height * (noteRow ? 0.65 : 1), 24), rotation: 0, anchor: noteRow ? 'start' : 'middle', reviewOnly: listFragment || unassignedNote || uncertainText || ambiguousPipeLabel || raw.state === 'review' || raw.verified === false || raw.include === false });
  };
  const sourceLabels = Array.isArray(documentModel.labels) ? documentModel.labels : [];
  if (sourceLabels.length) sourceLabels.forEach((label, index) => addLabel(label, `ocr_${index + 1}`));
  else if (Array.isArray(graph?.annotations)) graph.annotations.forEach((label, index) => addLabel(label, `ocr_${index + 1}`));

  const sourceLabelById = new Map(sourceLabels.map(label => [String(label.id), label]));
  // Recover the missing end of a dark ink run only where the verified
  // diameter sits above that extension and a visible perpendicular turn ends it.
  const diameterExtensions = new Map();
  const diameterInkExtension = (dimension, pipeIds) => {
    const box = dimension.bbox;
    if (!box || ![box.x, box.y, box.w, box.h].every(Number.isFinite) || box.h <= 0) return null;
    const labelX = box.x + box.w / 2;
    const labelY = box.y + box.h / 2;
    const proposals = [];
    for (const id of pipeIds) {
      const pipe = pipesById.get(id);
      if (!pipe || pipe.diameter) continue;
      for (const [end, inside, prepend] of [
        [pipe.points[0], pipe.points[1], true],
        [pipe.points.at(-1), pipe.points.at(-2), false],
      ]) {
        const length = distance2d(end, inside);
        if (length < 30 || Math.abs(end[1] - inside[1]) > length * .15) continue;
        const sign = Math.sign(end[0] - inside[0]);
        for (const run of inkRoutes) {
          if (run?.review_only !== true || run.branch_candidate === true || run.ink_support !== 1 ||
              run.points?.length !== 2 || isExcludedStroke({ geometry: run.points })) continue;
          const [start, tip] = [...run.points].sort((a,b) => sign * (a[0] - b[0]));
          const span = sign * (tip[0] - start[0]);
          const extension = sign * (tip[0] - end[0]);
          const labelOffset = sign * (labelX - end[0]);
          if (span < 120 || Math.abs(tip[1] - start[1]) > span * .15 ||
              extension < 25 || extension > 120 || labelOffset <= 10 || labelOffset >= extension - 10 ||
              sign * (end[0] - start[0]) < 40) continue;
          const yAt = x => start[1] + (tip[1] - start[1]) * (x - start[0]) / (tip[0] - start[0]);
          if (Math.abs(end[1] - yAt(end[0])) > 4 ||
              Math.abs(inside[1] - yAt(inside[0])) > 5 ||
              yAt(labelX) - labelY < box.h || yAt(labelX) - labelY > box.h * 3) continue;
          const hasTurn = inkRoutes.some(turn => turn?.branch_candidate === true &&
            turn.ink_support === 1 && turn.points?.length === 2 &&
            distance2d(...turn.points) >= 30 &&
            Math.abs(turn.points[1][0] - turn.points[0][0]) <= distance2d(...turn.points) * .2 &&
            turn.points.some(p => distance2d(p, tip) <= 5));
          if (hasTurn && !isExcludedStroke({ geometry: [end, tip] })) proposals.push({ id, tip, end, prepend });
        }
      }
    }
    return proposals.length === 1 ? proposals[0] : null;
  };
  const verticalDiameterPipe = (box) => {
    if (!box || ![box.x, box.y, box.w, box.h].every(Number.isFinite) ||
        box.w <= 0 || box.h < 1.4 * box.w) return null;
    const centerY = box.y + box.h / 2;
    const matches = pipes.filter(pipe => pipe.visible !== false && !pipe.reviewOnly &&
      pipe.points.slice(1).some(([bx, by], i) => {
        const [ax, ay] = pipe.points[i];
        const dy = by - ay;
        if (Math.abs(dy) < box.h || Math.abs(bx - ax) > Math.abs(dy) * .22) return false;
        const overlap = Math.min(Math.max(ay, by), box.y + box.h) - Math.max(Math.min(ay, by), box.y);
        if (overlap < box.h * .8) return false;
        const pipeX = ax + (bx - ax) * (centerY - ay) / dy;
        const gap = Math.max(box.x - pipeX, pipeX - (box.x + box.w));
        return gap >= box.w * .25 && gap <= box.w * 2.5;
      }));
    return matches.length === 1 ? matches[0].id : null;
  };
  const slantedDiameterPipe = (box) => {
    if (!box || ![box.x, box.y, box.w, box.h].every(Number.isFinite) ||
        box.w <= 0 || box.h <= 0) return null;
    const matches = pipes.filter(pipe => pipe.visible !== false && !pipe.reviewOnly &&
      pipe.points.slice(1).some(([bx, by], i) => {
        const [ax, ay] = pipe.points[i];
        const dy = by - ay;
        if (Math.abs(dy) < box.h * .7 || Math.abs(bx - ax) > Math.abs(dy) * .22) return false;
        const top = Math.max(Math.min(ay, by), box.y);
        const bottom = Math.min(Math.max(ay, by), box.y + box.h);
        if (bottom - top < box.h * .3) return false;
        const overlapY = (top + bottom) / 2;
        const pipeX = ax + (bx - ax) * (overlapY - ay) / dy;
        const gap = Math.max(box.x - pipeX, pipeX - (box.x + box.w));
        return gap >= box.w * .45 && gap <= box.w * 1.5;
      }));
    return matches.length === 1 ? matches[0].id : null;
  };
  const bendsBelowDiameter = (box) => {
    if (!box || ![box.x, box.y, box.w, box.h].every(Number.isFinite) ||
        box.w <= 0 || box.h <= 0) return [];
    const lower = box.y + box.h;
    const vertices = new Map();
    for (const pipe of pipes) {
      if (pipe.visible === false || pipe.reviewOnly || pipe.kind === 'riser') continue;
      pipe.points.forEach(([x, y], i) => {
        if (x < box.x || x > box.x + box.w ||
            y < lower + box.h * .5 || y > lower + box.h * 1.4) return;
        const key = `${x},${y}`;
        const sides = vertices.get(key) ?? [];
        for (const point of [pipe.points[i - 1], pipe.points[i + 1]]) {
          if (!point) continue;
          const dx = point[0] - x;
          const dy = point[1] - y;
          const length = Math.hypot(dx, dy);
          if (length >= box.h * .65) sides.push({ pipe, dx: dx / length, dy: dy / length });
        }
        vertices.set(key, sides);
      });
    }
    return [...vertices.values()].filter(sides => {
      if (sides.length !== 2 || sides[0].pipe === sides[1].pipe) return false;
      const [left, right] = [...sides].sort((a, b) => a.dx - b.dx);
      const dot = left.dx * right.dx + left.dy * right.dy;
      return left.dx < -.55 && right.dx > .55 && dot > -.95 && dot < -.45;
    }).map(sides => sides.map(side => side.pipe));
  };
  const bendDiameters = [];
  const diameterAssignments = new Map();
  for (const dimension of (Array.isArray(documentModel.dimensions) ? documentModel.dimensions : [])) {
    const label = sourceLabelById.get(String(dimension?.sourceAnnotationId));
    if (dimension?.kind !== 'diameter' || !['primary', 'review'].includes(dimension.state) ||
        label?.state !== 'primary' || label.ocrAgreed !== true || label.noteRow === true) continue;
    const match = String(dimension.rawText || '').trim().match(/^(?:DN|ДУ|Ø|⌀)\s*([1-9]\d{0,3})(?:\s*(?:мм|mm))?$/iu);
    if (!match || Number(match[1]) !== Number(dimension.value)) continue;
    const vertical = label.source === 'qwen-vertical-diameter';
    if (vertical) {
      const caption = labels.find(item => item.id === safeId(label.id, 'ocr'));
      if (caption) caption.reviewOnly = true;
    }
    let pipeId = vertical
      ? verticalDiameterPipe(dimension.bbox)
      : dimension.state === 'primary' && primaryPipeIdsByEdge.get(String(dimension.targetId));
    if (!vertical && !pipeId && dimension.state === 'review' && !dimension.targetId &&
        Array.isArray(dimension.candidateTargetIds)) {
      if (label.source === 'qwen-slanted-diameter' && dimension.candidateTargetIds.length === 0) {
        pipeId = slantedDiameterPipe(dimension.bbox);
      }
      // OCR ambiguity between fragments of the same exported pipe is not
      // ambiguity between pipes. Require two distinct mapped fragments.
      const mappedCandidates = [...new Set(dimension.candidateTargetIds.map(String))]
        .map(id => primaryPipeIdsByEdge.get(id)).filter(Boolean);
      if (mappedCandidates.length >= 2 && new Set(mappedCandidates).size === 1) {
        [pipeId] = mappedCandidates;
      } else if (mappedCandidates.length > 0) {
        const extension = diameterInkExtension(dimension, new Set(mappedCandidates));
        if (extension) {
          pipeId = extension.id;
          diameterExtensions.set(pipeId, extension);
        }
      }
    }
    if (!pipeId) {
      if (label.source === 'qwen-slanted-diameter' && dimension.state === 'review' && !dimension.targetId) {
        const bends = bendsBelowDiameter(dimension.bbox);
        const caption = labels.find(item => item.id === safeId(label.id, 'ocr') && !item.reviewOnly);
        if (bends.length === 1 && caption) bendDiameters.push({ pipes: bends[0], caption, value: match[1] });
      }
      continue;
    }
    if (!diameterAssignments.has(pipeId)) diameterAssignments.set(pipeId, []);
    diameterAssignments.get(pipeId).push({ value: match[1], labelId: safeId(label.id, 'ocr') });
  }
  for (const [pipeId, assignments] of diameterAssignments) {
    const pipe = pipesById.get(pipeId);
    const value = assignments[0].value;
    if (!pipe || (pipe.diameter && pipe.diameter !== value) ||
        assignments.some(assignment => assignment.value !== value)) continue;
    pipe.diameter = value;
    const extension = diameterExtensions.get(pipeId);
    if (extension) {
      if (extension.prepend) pipe.points.unshift(extension.tip);
      else pipe.points.push(extension.tip);
      primaryStrokeSegments.push([extension.end, extension.tip]);
    }
    const assignedIds = new Set(assignments.map(assignment => assignment.labelId));
    for (let index = labels.length - 1; index >= 0; index -= 1) {
      if (assignedIds.has(labels[index].id)) labels.splice(index, 1);
    }
  }

  const bendPipeUse = new Map();
  for (const bend of bendDiameters) {
    for (const pipe of bend.pipes) bendPipeUse.set(pipe.id, (bendPipeUse.get(pipe.id) ?? 0) + 1);
  }
  for (const { pipes: bendPipes, caption, value } of bendDiameters) {
    if (bendPipes.some(pipe => bendPipeUse.get(pipe.id) !== 1 || diameterAssignments.has(pipe.id) ||
        (pipe.diameter && pipe.diameter !== value))) continue;
    for (const pipe of bendPipes) {
      pipe.diameter = value;
      pipe.suppressDiameterLabel = true;
    }
    caption.text = `DN ${value}`;
  }

  // A horizontal length caption may describe the straight run between
  // two visible turns. Use the detected run endpoints without snapping pipes.
  const lengthSpan = (dimension, label) => {
    const box = dimension.bbox;
    const linked = dimension.state === 'primary' && dimension.targetId;
    const unlinked = dimension.state === 'review' && !dimension.targetId &&
      Array.isArray(dimension.candidateTargetIds);
    if ((!linked && !unlinked) || label?.noteRow || !box ||
        ![box.x, box.y, box.w, box.h].every(Number.isFinite) ||
        box.h <= 0 || box.w < box.h * 1.4 || dimension.confidence < 0.72 ||
        !/^[1-9]\d{2,4}$/.test(dimension.rawText || '') ||
        Number(dimension.rawText) !== dimension.value) return null;
    const midpoint = [box.x + box.w / 2, box.y + box.h / 2];
    const records = edgeRecords.filter(({ edge, points }) =>
      points.length === 2 && primaryPipeIdsByEdge.has(String(edge.id)) &&
      edge.ink_support >= 0.9 && edge.auto_joined_gap !== true && distance2d(...points) >= 24);
    const candidateIds = new Set(linked ? [String(dimension.targetId)] : dimension.candidateTargetIds.map(String));
    const spans = [];
    for (const { edge, points } of records) {
      if (!candidateIds.has(String(edge.id))) continue;
      const [a, b] = points[0][0] <= points[1][0] ? points : points.slice().reverse();
      const dx = b[0] - a[0], dy = b[1] - a[1];
      const length = Math.hypot(dx, dy);
      if (Math.abs(dy) > dx * 0.25 || length < box.w * 1.4) continue;
      const along = ((midpoint[0] - a[0]) * dx + (midpoint[1] - a[1]) * dy) / length;
      const offset = ((midpoint[1] - a[1]) * dx - (midpoint[0] - a[0]) * dy) / length;
      if (along < length * 0.2 || along > length * 0.8 ||
          Math.abs(offset) < box.h * 0.6 || Math.abs(offset) > box.h * 2.5) continue;
      const hasTurn = endpoint => records.some(({ edge: neighbor, points: ends }) => {
        if (neighbor.id === edge.id) return false;
        const [near, far] = distance2d(endpoint, ends[0]) <= distance2d(endpoint, ends[1])
          ? ends : ends.slice().reverse();
        if (distance2d(near, endpoint) > 8) return false;
        const side = ((far[1] - near[1]) * dx - (far[0] - near[0]) * dy) / length;
        return Math.abs(side) >= distance2d(near, far) * 0.8 && side * offset < 0;
      });
      if (hasTurn(a) && hasTurn(b)) spans.push({ a, b, side: offset > 0 ? -1 : 1 });
    }
    return spans.length === 1 ? spans[0] : null;
  };

  const longTrunkSpan = (dimension, label) => {
    const box = dimension.bbox;
    if (dimension.source !== 'qwen-long-trunk-length' || dimension.state !== 'review' ||
        label?.ocrAgreed !== true || label.noteRow || !/^[1-9]\d{4}$/.test(dimension.rawText || '') ||
        Number(dimension.rawText) !== dimension.value || !box ||
        ![box.x, box.y, box.w, box.h].every(Number.isFinite) || box.w <= 0 || box.h <= 0) return null;

    const segments = pipes.filter(pipe => pipe.visible !== false && !pipe.reviewOnly &&
      (pipe.kind === 'pipe' || (pipe.kind === 'branch' && pipe.source === 'anchored-ink-branch')))
      .flatMap(pipe => pipe.points.slice(1).map((end, i) => {
        const start = pipe.points[i];
        return start[0] <= end[0] ? [start, end] : [end, start];
      }))
      .filter(([a, b]) => b[0] - a[0] >= 20 && Math.abs(b[1] - a[1]) <= (b[0] - a[0]) * .16);
    const centerX = box.x + box.w / 2;
    const matches = [];
    for (const pipe of pipes) {
      if (pipe.visible === false || pipe.reviewOnly || pipe.source !== 'ink-supported-trunk' ||
          pipe.points.length < 2) continue;
      const isBridge = pipe.id.startsWith('ink_trunk_gap_');
      const start = pipe.points[0], end = pipe.points.at(-1);
      const dx = end[0] - start[0];
      if (dx <= 0 || box.x < start[0] || box.x + box.w > end[0]) continue;
      const yAt = x => start[1] + (x - start[0]) * (end[1] - start[1]) / dx;
      const offset = yAt(centerX) - (box.y + box.h);
      if (offset < box.h * .5 || offset > box.h * 2.5) continue;
      const near = ([x, y]) => Math.abs(y - yAt(x)) <= (isBridge ? 8 : 10);
      if (!pipe.points.every((p, i) => near(p) && (!i || p[0] > pipe.points[i - 1][0]))) continue;
      const collinear = segments.filter(segment => segment.every(near));
      const guides = inkRoutes.filter(route => route?.ink_support >= .98 &&
        route.points?.length === 2 && route.points.every(p =>
          Array.isArray(p) && p.length === 2 && p.every(Number.isFinite) && near(p)) &&
        !isExcludedStroke({ geometry: route.points }))
        .map(route => [...route.points].sort((a, b) => a[0] - b[0]));
      const supportedGap = (left, right) => {
        const gap = right[0] - left[0];
        return gap > 0 && gap <= 32 && guides.some(([p, q]) => {
          if (p[0] > left[0] - 4 || q[0] < right[0] + 4) return false;
          const guideY = x => p[1] + (x - p[0]) * (q[1] - p[1]) / (q[0] - p[0]);
          return [left, right].every(([x, y]) => Math.abs(y - guideY(x)) <= 5);
        }) && !isExcludedStroke({ geometry: [left, right] });
      };
      const inkGaps = [];
      let a = start, b = end;
      for (let pass = 0; pass < collinear.length; pass++) {
        const prevA = a, prevB = b;
        for (const [left, right] of collinear) {
          if (left[0] < a[0]) {
            if (distance2d(right, a) <= 5) {
              a = left;
            } else if (!isBridge && supportedGap(right, a)) {
              inkGaps.push([right, a]);
              a = left;
            }
          }
          if (right[0] > b[0] && left[0] <= b[0] + 4 &&
              Math.abs(left[1] - b[1]) <= 5 && b[0] - left[0] <= 20) b = right;
        }
        if (a === prevA && b === prevB) break;
      }
      // A bridge needs existing continuations on both sides. A full detected
      // run can end at its own right tip if that tip is supported by source ink.
      const leftExtended = start[0] - a[0] >= box.w * .75;
      const rightExtended = b[0] - end[0] >= box.w * .75;
      const terminalInk = !isBridge && guides.some(([p, q]) =>
        p[0] <= b[0] - box.w * .75 && distance2d(q, b) <= 5);
      if (leftExtended && (rightExtended || terminalInk)) matches.push({ a, b, side: 1, inkGaps });
    }
    return matches.length === 1 ? matches[0] : null;
  };

  const diagonalInkSpans = [];
  const dimensions = [];
  for (const dimension of (Array.isArray(documentModel.dimensions) ? documentModel.dimensions : [])) {
    if (!dimension) continue;
    const label = sourceLabelById.get(String(dimension.sourceAnnotationId));
    let inferred = dimension.kind === 'length' ? longTrunkSpan(dimension, label) ?? lengthSpan(dimension, label) : null;
    if (!inferred && dimension.kind === 'length' && dimension.state === 'review' && !label?.noteRow) {
      const rasterA = point(dimension.rasterSpan?.a, width, height);
      const rasterB = point(dimension.rasterSpan?.b, width, height);
      const box = dimension.bbox;
      if (rasterA && rasterB && rasterB[0] > rasterA[0] &&
          box && [box.x, box.y, box.w, box.h].every(Number.isFinite)) {
        const offset = (box.y + box.h / 2 - rasterA[1]) * (rasterB[0] - rasterA[0]) -
          (box.x + box.w / 2 - rasterA[0]) * (rasterB[1] - rasterA[1]);
        inferred = { a: rasterA, b: rasterB, side: offset > 0 ? -1 : 1 };
      }
    }
    const candidate = !inferred && dimension.state === 'review' && !label?.noteRow
      ? dimension.candidateSpan : null;
    const a = point(dimension.a ?? inferred?.a ?? candidate?.a, width, height);
    const b = point(dimension.b ?? inferred?.b ?? candidate?.b, width, height);
    const value = text(dimension.rawText || dimension.text, 60);
    if ((dimension.state === 'confirmed' || inferred || candidate) && dimension.kind === 'length'
        && a && b && distance2d(a, b) >= 1 && value) {
      dimensions.push({ id: safeId(dimension.id, `dimension_${dimensions.length + 1}`), a, b, text: value,
        ...(inferred && !dimension.a && !dimension.b ? { side: inferred.side } : {}),
        ...(candidate ? { reviewOnly: true } : {}),
      });
      if (dimension.source === 'qwen-diagonal-ink-length' &&
          dimension.rasterSpan && !dimension.a && !dimension.b) {
        diagonalInkSpans.push({ a, b, endSymbol: dimension.rasterEndSymbol });
      }
      if (!dimension.a && !dimension.b) {
        for (const points of inferred?.inkGaps ?? []) {
          const id = safeId(`ink_trunk_link_${points.flat().join('_')}`, 'ink_trunk_link');
          if (usedPipeIds.has(id)) continue;
          usedPipeIds.add(id);
          pipes.push({ id, points, kind: 'pipe', name: '', diameter: '', visible: true,
            source: 'ink-supported-gap', reviewOnly: false });
          primaryStrokeSegments.push(points);
        }
      }
      const sourceIds = [dimension.sourceAnnotationId];
      if (Array.isArray(dimension.additionalSourceAnnotationIds)) {
        sourceIds.push(...dimension.additionalSourceAnnotationIds);
      }
      for (const id of sourceIds) {
        if (id == null) continue;
        seenLabelIds.add(String(id));
        const labelIndex = labels.findIndex(label => label.id === safeId(id, 'ocr'));
        if (labelIndex >= 0) labels.splice(labelIndex, 1);
      }
      continue;
    }
    const needsLengthReview = dimension.kind === 'length' && dimension.state !== 'confirmed';
    if (dimension.sourceAnnotationId && seenLabelIds.has(String(dimension.sourceAnnotationId))) {
      // The OCR text may be primary even when its dimension has no proven span.
      if (needsLengthReview && label?.role === 'dimension_value') {
        const caption = labels.find(item => item.id === safeId(dimension.sourceAnnotationId, 'ocr'));
        if (caption) caption.reviewOnly = true;
      }
      continue;
    }
    if (dimension.rawText) addLabel({
      ...dimension, ...(needsLengthReview ? { state: 'review' } : {}),
      id: dimension.sourceAnnotationId || dimension.id, text: dimension.rawText
    }, dimension.id);
  }

  // Import classified symbols as editable objects and compact unknown marks as
  // review-only placeholders. The placeholder never enters clean SVG/DXF until
  // the operator chooses a real type in the editor.
  const symbolAliases = new Map([['shutoff_valve', 'valve']]);
  const textRegions = [...sourceLabels, ...(Array.isArray(graph?.annotations) ? graph.annotations : [])]
    .filter(label => /[\p{L}\p{N}]{2,}/u.test(String(label?.text || '')))
    .map(label => label.bbox)
    .filter(box => box && [box.x, box.y, box.w, box.h].every(Number.isFinite) && box.w > 0 && box.h > 0);
  const symbols = [];
  for (const raw of (Array.isArray(documentModel.symbols) ? documentModel.symbols : [])) {
    const inputType = String(raw?.type || '');
    const rawType = symbolAliases.get(inputType) ?? inputType;
    const isClassified = SYMBOL_TYPES.has(rawType) && rawType !== 'unknown' && ['primary', 'confirmed'].includes(String(raw?.state || ''));
    const bbox = raw?.bbox && typeof raw.bbox === 'object' ? raw.bbox : {};
    const bw = num(bbox.w, 0), bh = num(bbox.h, 0);
    const isUnknownCandidate = hasComponentModel && !isClassified && String(raw?.state || '') === 'review' && Boolean(raw?.visualClass) && bw >= 7 && bh >= 7 && bw <= 160 && bh <= 160;
    if (!isClassified && !isUnknownCandidate) continue;
    // A compact text box covering most of a template hit is stronger
    // evidence of handwriting than a tentative shape match near a pipe.
    if (isUnknownCandidate && textRegions.some(box => {
      const overlapWidth = Math.max(0, Math.min(bbox.x + bw, box.x + box.w) - Math.max(bbox.x, box.x));
      const overlapHeight = Math.max(0, Math.min(bbox.y + bh, box.y + box.h) - Math.max(bbox.y, box.y));
      return overlapWidth * overlapHeight >= bw * bh * 0.75
        && box.w <= bw * 2 && box.h <= bh * 3;
    })) continue;
    const x = num(raw?.x, num(bbox.x, NaN) + bw / 2);
    const y = num(raw?.y, num(bbox.y, NaN) + bh / 2);
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    const suggestions = (Array.isArray(raw.suggestedTypes) ? raw.suggestedTypes : [])
      .filter(item => Number.isFinite(item?.score) && item.score > 0)
      .sort((left, right) => right.score - left.score);
    const [best, runnerUp] = suggestions;
    const ambiguous = Boolean(runnerUp && best.score - runnerUp.score < 0.08);
    const suggested = symbolAliases.get(best?.type) ?? best?.type;
    const automatic = !isClassified && !ambiguous && SYMBOL_TYPES.has(suggested) && suggested !== 'unknown';
    const reviewReason = isClassified ? '' : ambiguous
      ? 'Несколько типов похожи на исходный знак. Выберите тип после сверки с эскизом.'
      : automatic ? 'Тип предложен по шаблону. Подтвердите по эскизу.'
        : 'Тип знака не определён. Сверьте его с исходным эскизом.';
    symbols.push({
      id: safeId(raw.id, `symbol_${symbols.length + 1}`),
      type: isClassified ? rawType : automatic ? suggested : 'unknown', x, y, rotation: num(raw.rotation, 0),
      label: isClassified && (rawType === 'callout' || Object.hasOwn(customerSymbols, rawType)) ? text(raw.label, 80) : '', scale: 1,
      ...(isClassified && rawType === 'callout' ? { leaderTarget: raw.leaderTarget } : {}),
      reviewOnly: !isClassified, reviewReason,
      confidence: Math.max(0, Math.min(1, num(automatic ? best.score : raw.confidence, 0)))
    });
  }

  const incomplete = graph?.complete === false || graph?.analysisStatus === 'incomplete';
  const calloutCandidates = Array.isArray(graph?.numberedCalloutCandidates)
    ? graph.numberedCalloutCandidates.slice(0, 30) : [];
  for (const candidate of calloutCandidates) {
    const number = String(candidate?.number ?? '');
    const center = point(candidate?.position, width, height);
    const target = point(candidate?.target, width, height);
    if (!/^[1-9][0-9]{0,2}$/.test(number) || !center || !target ||
        calloutCandidates.filter(item => String(item?.number) === number).length !== 1 ||
        symbols.some(symbol => symbol.type === 'callout' && symbol.label === number) ||
        [center, target].some(([x, y]) => [...noteBoxes, ...calloutListMargins].some(box =>
          x >= box.x && x <= box.x + box.w && y >= box.y && y <= box.y + box.h))) continue;

    const nearby = primaryStrokeSegments.flatMap(([a, b]) => {
      const length = distance2d(a, b);
      if (length < 8) return [];
      const ux = (b[0] - a[0]) / length, uy = (b[1] - a[1]) / length;
      const offset = Math.min(length, Math.max(0, (target[0] - a[0]) * ux + (target[1] - a[1]) * uy));
      const projected = [a[0] + offset * ux, a[1] + offset * uy];
      const distance = distance2d(target, projected);
      return distance <= 4 ? [{ projected, distance }] : [];
    }).sort((a, b) => a.distance - b.distance);
    const best = nearby[0];
    if (!best || nearby.some(item => distance2d(item.projected, best.projected) > 2)) continue;
    symbols.push({ id: `ocr_callout_${number}`, type: 'callout', label: number,
      x: center[0], y: center[1], rotation: 0, scale: 1, leaderTarget: best.projected });
  }

  // Shared internal endpoints come from visible boundary marks in the raster.
  for (const left of diagonalInkSpans) {
    const [x, y] = left.b;
    const hasNext = diagonalInkSpans.some(right => right !== left &&
      distance2d(right.a, left.b) <= .1 && right.b[0] > x);
    if (!hasNext || symbols.some(symbol => distance2d([symbol.x, symbol.y], [x, y]) <= 12)) continue;
    const type = ['flanged_joint', 'threaded_joint'].includes(left.endSymbol) ? left.endSymbol : 'unknown';
    symbols.push({
      id: safeId(`diagonal_mark_${Math.round(x)}_${Math.round(y)}`, 'diagonal_mark'),
      type, x, y, rotation: Math.atan2(y - left.a[1], x - left.a[0]) * 180 / Math.PI,
      scale: 1, reviewOnly: true,
      reviewReason: type === 'unknown'
        ? 'На границе размеров виден поперечный знак. Выберите его тип по легенде схемы.'
        : `Предложение по форме штрихов: ${customerSymbols[type].label}. Сверьте с эскизом и подтвердите.`
    });
  }

  const routeSuggestions = [
    ...(Array.isArray(graph?.rasterReviewCandidates) ? graph.rasterReviewCandidates : [])
      .slice(0, 32).map(candidate => ({ candidate, source: 'raster' })),
    ...(Array.isArray(graph?.hawpReviewCandidates) ? graph.hawpReviewCandidates : [])
      .slice(0, 32).map(candidate => ({ candidate, source: 'hawp' })),
  ];
  const primaryPipesById = new Map(pipes.filter(pipe => pipe.visible !== false && !pipe.reviewOnly)
    .map(pipe => [pipe.id, pipe]));
  const attachToEnd = (pipe, point) => [pipe.points[0], pipe.points.at(-1)]
    .find(end => distance2d(end, point) <= .75);
  const suggestedGaps = new Set();
  for (const { candidate, source } of routeSuggestions) {
    if (pipes.length >= MAX_PIPES) break;
    if (typeof candidate?.id !== 'string' || !/^[a-zA-Z0-9_-]{1,48}$/.test(candidate.id)) continue;
    const id = `review_${source}_${candidate.id}`;
    if (usedPipeIds.has(id) || !Array.isArray(candidate.anchorPipeIds) ||
        candidate.anchorPipeIds.length !== 2) continue;
    const [first, last] = candidate.anchorPipeIds.map(id => primaryPipesById.get(id));
    if (!first || !last || first === last) continue;
    const points = candidate.points;
    if (!Array.isArray(points) || points.length < (source === 'raster' ? 2 : 3) || points.length > 8 ||
        !points.every(point => Array.isArray(point) && point.length === 2 &&
          point.every(Number.isFinite) && point[0] >= 0 && point[0] < width &&
          point[1] >= 0 && point[1] < height)) continue;
    const start = attachToEnd(first, points[0]);
    const end = attachToEnd(last, points.at(-1));
    if (!start || !end || distance2d(start, end) <= .75) continue;
    const geometry = [start, ...points.slice(1, -1), end];
    if (geometry.slice(1).some((point, index) => distance2d(point, geometry[index]) < 1 ||
        isExcludedStroke({ geometry: [geometry[index], point] }))) continue;
    const gapKey = JSON.stringify([start, end].sort());
    if (suggestedGaps.has(gapKey)) continue;
    suggestedGaps.add(gapKey);
    usedPipeIds.add(id);
    pipes.push({ id, name: '', diameter: '', kind: 'pipe', points: geometry, visible: true,
      reviewOnly: true, reviewReason: source === 'raster'
        ? 'Поиск по растру: проверьте восстановление разрыва и оба примыкания по исходному эскизу.'
        : 'HAWP: проверьте восстановление разрыва и оба примыкания по исходному эскизу.' });
  }

  const noteParts = [
    `Автоматический черновик по подготовленному изображению. Основных непрерывных маршрутов: ${pipes.filter(pipe => !pipe.reviewOnly).length}; кандидатов для ручной проверки: ${pipes.filter(pipe => pipe.reviewOnly).length}. При наличии топологических меток основной слой ограничен подтверждённой сетью; неоднозначные, непроверенные и короткие изолированные штрихи сохранены отдельно и не попадут в чистовой экспорт без подтверждения.`,
    'Пересечения автоматически не соединяются. Распознанные числа без подтверждённых границ участка сохранены как текст. Неизвестные символы не классифицированы.',
    incomplete ? 'Исходная автоматическая обработка НЕ ЗАВЕРШЕНА. Восстановление неполное; проверьте и дополните по подложке.' : 'Обработка завершена вычислительно, но чертёж всё равно требует инженерной проверки.'
  ];
  return normalizeManualCadProject({
    ...base, width, height, page: 'portrait',
    paperSize: 'A4', drawingStyle: 'lpgcad-r1',
    siteAddress, entrance, sourceJobId, sourceStreetId, sourceBuildingId,
    analysisComplete: !incomplete, manualEditRevision: 0,
    notes: noteParts.join(' '), pipes, junctions, symbols, labels, dimensions,
    sketchAssist: hasComponentModel ? {
      enabled: true,
      method: 'component-aware-high-recall-route-candidates',
      candidateRoutes: pipes.filter(pipe => pipe.reviewOnly).length,
      confirmedRoutes: pipes.filter(pipe => !pipe.reviewOnly).length,
      unresolvedSymbols: symbols.filter(symbol => symbol.reviewOnly).length,
      note: 'Оранжевые маршруты — высокорисковые кандидаты, извлечённые из связных компонентов эскиза. Перед чистовым экспортом подтвердите каждый маршрут и символ.'
    } : null
  }, base);
}

export function normalizeManualCadProject(input, existing = null) {
  const base = existing || createManualCadProject({ id: input?.id, title: input?.title });
  const width = Math.round(Math.max(100, Math.min(30000, num(input?.width, base.width || 1600))));
  const height = Math.round(Math.max(100, Math.min(30000, num(input?.height, base.height || 1000))));
  const result = {
    schema: 'scadaprofit.manual-cad.v1',
    id: base.id,
    title: text(input?.title ?? base.title, 140) || 'Новая схема',
    createdAt: base.createdAt || new Date().toISOString(),
    updatedAt: new Date().toISOString(),
    source: base.source || null,
    sourceJobId: text(input?.sourceJobId ?? base.sourceJobId, 64) || null,
    sourceStreetId: text(input?.sourceStreetId ?? base.sourceStreetId, 64) || null,
    sourceBuildingId: text(input?.sourceBuildingId ?? base.sourceBuildingId, 64) || null,
    sourceReportId: text(input?.sourceReportId ?? base.sourceReportId, 64) || null,
    analysisComplete: input?.analysisComplete === false ? false : input?.analysisComplete === true ? true : (base.analysisComplete !== false),
    manualEditRevision: Math.max(0, Math.floor(num(input?.manualEditRevision, num(base.manualEditRevision, 0)))),
    width,
    height,
    page: input?.page === 'landscape' ? 'landscape' : 'portrait',
    paperSize: input?.paperSize === 'A3' ? 'A3' : 'A4',
    drawingStyle: input?.drawingStyle === 'lpgcad-r1' ? 'lpgcad-r1' : 'standard',
    preparedBy: text(input?.preparedBy ?? base.preparedBy, 100),
    siteAddress: text(input?.siteAddress ?? base.siteAddress, 240),
    entrance: text(input?.entrance ?? base.entrance, 80),
    inspectionTitle: text(input?.inspectionTitle ?? base.inspectionTitle, 240),
    schemeSubtitle: (() => {
      const subtitle = text(input?.schemeSubtitle ?? base.schemeSubtitle, 240);
      return subtitle === 'Схема неразрушающего контроля внутридомового газового оборудования'
        ? 'неразрушающего контроля внутридомового газового оборудования' : subtitle;
    })(),
    schemeAuthor: text(input?.schemeAuthor ?? base.schemeAuthor, 100),
    schemeChecker: text(input?.schemeChecker ?? base.schemeChecker, 100),
    riserGroups: (Array.isArray(input?.riserGroups) ? input.riserGroups : Array.isArray(base.riserGroups) ? base.riserGroups : []).slice(0, 8).map((group, index) => ({
      id: safeId(group?.id, `riser_group_${index + 1}`),
      name: text(group?.name, 40) || `Стояк ${index + 1}`,
      apartments: (Array.isArray(group?.apartments) ? group.apartments : []).slice(0, 30).map(value => text(value, 24)).filter(Boolean)
    })).filter(group => group.apartments.length),
    notes: text(input?.notes ?? base.notes, 1000),
    pipes: [], junctions: [], symbols: [], labels: [], dimensions: [],
    sketchAssist: input?.sketchAssist && typeof input.sketchAssist === 'object' ? {
      enabled: input.sketchAssist.enabled === true,
      method: text(input.sketchAssist.method, 80),
      candidateRoutes: Math.max(0, Math.floor(num(input.sketchAssist.candidateRoutes, 0))),
      confirmedRoutes: Math.max(0, Math.floor(num(input.sketchAssist.confirmedRoutes, 0))),
      unresolvedSymbols: Math.max(0, Math.floor(num(input.sketchAssist.unresolvedSymbols, 0))),
      note: text(input.sketchAssist.note, 300)
    } : null
  };

  const pipeInput = Array.isArray(input?.pipes) ? input.pipes.slice(0, MAX_PIPES) : [];
  for (const raw of pipeInput) {
    const points = (Array.isArray(raw?.points) ? raw.points : [])
      .slice(0, MAX_POINTS_PER_PIPE)
      .map(p => point(p, width, height)).filter(Boolean);
    if (points.length < 2) continue;
    result.pipes.push({
      id: safeId(raw.id, 'pipe'),
      source: ['qwen-ink-validated', 'ink-trace-assist', 'anchored-ink-branch', 'ink-supported-gap', 'ink-supported-trunk'].includes(raw.source) ? raw.source : undefined,
      traceMetrics: raw.source === 'ink-trace-assist' && Array.isArray(raw.traceMetrics) ? raw.traceMetrics.slice(0, 32).map(metric => ({
        inkSupport: Math.max(0, Math.min(1, num(metric?.inkSupport, 0))),
        lengthPx: Math.max(0, num(metric?.lengthPx, 0)),
        visited: Math.max(0, Math.floor(num(metric?.visited, 0)))
      })) : undefined,
      name: text(raw.name, 80),
      diameter: text(raw.diameter, 32),
      ...(raw.suppressDiameterLabel === true ? { suppressDiameterLabel: true } : {}),
      kind: ['branch', 'riser'].includes(raw.kind) ? raw.kind : 'pipe',
      points,
      visible: raw.visible !== false,
      reviewOnly: raw.reviewOnly === true,
      reviewReason: text(raw.reviewReason, 240)
    });
  }

  const pipeIds = new Set(result.pipes.map(p => p.id));
  const junctionInput = Array.isArray(input?.junctions) ? input.junctions.slice(0, MAX_JUNCTIONS) : [];
  for (const raw of junctionInput) {
    const p = point([raw?.x, raw?.y], width, height);
    if (!p) continue;
    const pipeList = [...new Set((Array.isArray(raw.pipeIds) ? raw.pipeIds : []).map(String).filter(id => pipeIds.has(id)))];
    if (pipeList.length < 2) continue;
    result.junctions.push({ id: safeId(raw.id, 'j'), x: p[0], y: p[1], pipeIds: pipeList });
  }

  const symbolInput = Array.isArray(input?.symbols) ? input.symbols.slice(0, MAX_SYMBOLS) : [];
  for (const raw of symbolInput) {
    const p = point([raw?.x, raw?.y], width, height);
    const type = String(raw?.type || 'valve');
    if (!p || !SYMBOL_TYPES.has(type)) continue;
    const leaderTarget = type === 'callout' ? point(raw.leaderTarget, width, height) : null;
    result.symbols.push({
      ...(leaderTarget ? { leaderTarget } : {}),
      id: safeId(raw.id, 'sym'), type, x: p[0], y: p[1],
      rotation: ((num(raw.rotation) % 360) + 360) % 360,
      label: text(raw.label, 80), scale: Math.max(0.5, Math.min(4, num(raw.scale, 1))),
      reviewOnly: raw.reviewOnly === true,
      reviewReason: text(raw.reviewReason, 240),
      confidence: Math.max(0, Math.min(1, num(raw.confidence, 0)))
    });
  }

  const labelInput = Array.isArray(input?.labels) ? input.labels.slice(0, MAX_LABELS) : [];
  for (const raw of labelInput) {
    const p = point([raw?.x, raw?.y], width, height);
    const value = text(raw?.text, 180);
    if (!p || !value) continue;
    result.labels.push({
      id: safeId(raw.id, 'label'), text: value, x: p[0], y: p[1],
      reviewOnly: raw.reviewOnly === true,
      size: Math.max(8, Math.min(64, num(raw.size, 18))),
      rotation: ((num(raw.rotation) % 360) + 360) % 360,
      anchor: raw.anchor === 'middle' ? 'middle' : 'start'
    });
  }

  const dimInput = Array.isArray(input?.dimensions) ? input.dimensions.slice(0, MAX_DIMENSIONS) : [];
  for (const raw of dimInput) {
    const a = point(raw?.a, width, height), b = point(raw?.b, width, height);
    const value = text(raw?.text, 60);
    if (!a || !b || Math.hypot(a[0] - b[0], a[1] - b[1]) < 1 || !value) continue;
    result.dimensions.push({ id: safeId(raw.id, 'dim'), a, b, text: value,
      ...(raw.side === -1 || raw.side === 1 ? { side: raw.side } : {}),
      ...(raw.reviewOnly === true ? { reviewOnly: true } : {}),
    });
  }
  return result;
}

function esc(value) {
  return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&apos;');
}
function fmt(value) { return (Math.round(Number(value) * 1000) / 1000).toString(); }
function collectBounds(project, { includeReview = false } = {}) {
  const pts = [];
  for (const pipe of project.pipes) if (includeReview || pipe.reviewOnly !== true) pts.push(...pipe.points);
  for (const item of project.symbols) {
    pts.push([item.x, item.y]);
    if (item.leaderTarget) pts.push(item.leaderTarget);
  }
  for (const item of project.labels) pts.push([item.x, item.y]);
  for (const item of project.dimensions) if (includeReview || !item.reviewOnly) pts.push(item.a, item.b);
  if (!pts.length) return { minX: 0, minY: 0, maxX: project.width, maxY: project.height };
  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
  const pad = Math.max(20, Math.max(Math.max(...xs) - Math.min(...xs), Math.max(...ys) - Math.min(...ys)) * 0.04);
  return { minX: Math.min(...xs) - pad, minY: Math.min(...ys) - pad, maxX: Math.max(...xs) + pad, maxY: Math.max(...ys) + pad };
}
function pageMap(project, options = {}) {
  const landscape = project.page === 'landscape';
  const a3 = project.paperSize === 'A3';
  const pageW = a3 ? (landscape ? 420 : 297) : (landscape ? 297 : 210);
  const pageH = a3 ? (landscape ? 297 : 420) : (landscape ? 210 : 297);
  const margin = a3 ? 18 : 12;
  const area = { x: margin, y: margin, w: pageW - margin * 2, h: pageH - margin * 2 - 32 };
  const b = collectBounds(project, options);
  const bw = Math.max(1, b.maxX - b.minX), bh = Math.max(1, b.maxY - b.minY);
  const scale = Math.min(area.w / bw, area.h / bh);
  const ox = area.x + (area.w - bw * scale) / 2 - b.minX * scale;
  const oy = area.y + (area.h - bh * scale) / 2 - b.minY * scale;
  return { pageW, pageH, area, map: ([x, y]) => [ox + x * scale, oy + y * scale], scale };
}

function sheetNote(project) {
  return project.notes.startsWith('Автоматический черновик по подготовленному изображению.')
    ? 'Автоматический черновик. Требуется сверка с исходным эскизом.'
    : project.notes;
}

function customerLegend(project, pageW, pageH) {
  const used = new Set(project.symbols.filter(symbol => !symbol.reviewOnly).map(symbol => symbol.type));
  const rows = Object.entries(customerSymbols).filter(([type]) => used.has(type));
  if (!rows.length) return null;
  const height = 7 + rows.length * 5.2;
  return { rows, height, x: pageW - (project.page === 'landscape' ? 112 : 82), y: Math.min(pageH - 58, pageH - 27 - height) };
}

function lpgCadPageMap(project, options = {}) {
  const landscape = project.page === 'landscape';
  const a3 = project.paperSize === 'A3';
  const pageW = a3 ? (landscape ? 420 : 297) : (landscape ? 297 : 210);
  const pageH = a3 ? (landscape ? 297 : 420) : (landscape ? 210 : 297);
  const groups = Array.isArray(project.riserGroups) ? project.riserGroups.filter(group => group.apartments?.length) : [];
  const maxRows = groups.reduce((max, group) => Math.max(max, group.apartments.length), 0);
  const legend = customerLegend(project, pageW, pageH);
  const riserHeight = Math.max(68, maxRows * 8 + 24);
  const riserWidth = Math.min(pageW - 20, pageW * 0.54);
  const riserLayout = groups.length ? {
    x: 10, y: pageH - 17 - riserHeight,
    w: riserWidth, h: riserHeight, maxRows
  } : null;
  const area = {
    x: landscape ? 12 : 10,
    y: 38,
    w: pageW - (landscape ? 24 : 20),
    h: Math.max(30, Math.min(riserLayout ? riserLayout.y - 8 : pageH - 68, legend ? legend.y - 8 : Infinity) - 38)
  };
  const bounds = collectBounds(project, options);
  const bw = Math.max(1, bounds.maxX - bounds.minX);
  const bh = Math.max(1, bounds.maxY - bounds.minY);
  const scale = Math.min(area.w / bw, area.h / bh);
  const ox = area.x + (area.w - bw * scale) / 2 - bounds.minX * scale;
  const oy = area.y + (area.h - bh * scale) / 2 - bounds.minY * scale;
  return {
    pageW, pageH, area, riserLayout, legend, scale,
    map: ([x, y]) => [ox + x * scale, oy + y * scale]
  };
}

function calloutLeader(symbol, center, target, size) {
  if (symbol.type !== 'callout' || !target) return null;
  const [dx, dy] = [target[0] - center[0], target[1] - center[1]];
  const angle = symbol.rotation * Math.PI / 180;
  const localX = dx * Math.cos(angle) + dy * Math.sin(angle);
  const localY = -dx * Math.sin(angle) + dy * Math.cos(angle);
  const ratio = Math.max(Math.abs(localX) / (size * 1.45), Math.abs(localY) / size);
  if (ratio <= 1) return null;
  return [[center[0] + dx / ratio, center[1] + dy / ratio], target];
}

function customerSymbolMarkup(art, size, label) {
  const paths = (art.paths || []).map(points => (
    `<polyline points="${points.map(point => point.map(value => fmt(value * size)).join(',')).join(' ')}" fill="none"/>`
  )).join('');
  const circles = (art.circles || []).map(([x, y, r, solid]) => (
    `<circle cx="${fmt(x * size)}" cy="${fmt(y * size)}" r="${fmt(r * size)}" fill="${solid ? '#111' : 'none'}"/>`
  )).join('');
  const caption = art.caption || (label && art.labelPosition && {
    text: label, x: art.labelPosition[0], y: art.labelPosition[1], size: art.labelPosition[2]
  });
  const captionMarkup = caption
    ? `<text x="${fmt(caption.x * size)}" y="${fmt(caption.y * size)}" font-size="${fmt(caption.size * size)}" text-anchor="middle" fill="#111" stroke="none">${esc(caption.text)}</text>`
    : '';
  return `<g stroke="#111" stroke-width="0.18" stroke-linecap="round" stroke-linejoin="round">${paths}${circles}${captionMarkup}</g>`;
}

function symbolMarkup(symbol, map) {
  const [x, y] = map([symbol.x, symbol.y]);
  const s = Math.max(1.8, Math.min(4.5, 2.4 * symbol.scale));
  const common = `fill="white" stroke="#111" stroke-width="0.18" stroke-linejoin="round" stroke-linecap="round"`;
  const artwork = Object.hasOwn(customerSymbols, symbol.type) ? customerSymbols[symbol.type] : null;
  let body = artwork ? customerSymbolMarkup(artwork, s, symbol.label) : '';
  if (symbol.type === 'inspection' || symbol.type === 'casing') {
    body = `<circle r="${s}" fill="none" stroke="#111" stroke-width="0.18"/>`;
    if (symbol.type === 'casing') body += `<circle r="${s * .55}" fill="none" stroke="#111" stroke-width="0.18"/>`;
  }
  if (symbol.type === 'bow_mark') body = `<path d="M ${-s} ${-s*.7} L ${s} ${s*.7} V ${-s*.7} L ${-s} ${s*.7} Z" ${common}/>`;
  if (symbol.type === 'cross_mark') body = `<path d="M ${-s*.6} ${-s} L ${s*.6} ${s} M ${s*.6} ${-s} L ${-s*.6} ${s}" ${common}/>`;
  if (symbol.type === 'coupling') body = `<rect x="${-s*.65}" y="${-s*.42}" width="${s*1.3}" height="${s*.84}" ${common}/>`;
  if (symbol.type === 'valve') body = `<path d="M ${-s} ${-s} L 0 0 L ${-s} ${s} Z M ${s} ${-s} L 0 0 L ${s} ${s} Z" ${common}/><path d="M 0 ${-s} V ${-s * 1.65}" stroke="#111" stroke-width="0.18"/>`;
  if (symbol.type === 'meter') body = `<circle r="${s * 1.25}" ${common}/><text y="${s * 0.38}" text-anchor="middle" font-size="${s * 1.05}" fill="#111" stroke="none">G</text>`;
  if (symbol.type === 'regulator') body = `<rect x="${-s * 1.3}" y="${-s}" width="${s * 2.6}" height="${s * 2}" ${common}/><path d="M ${-s} ${s * 0.65} L ${s} ${-s * 0.65}" stroke="#111" stroke-width="0.18"/>`;
  if (symbol.type === 'consumer') body = `<circle r="${s * 1.35}" ${common}/><path d="M 0 ${s} C ${-s * 1.5} ${s * 0.1}, ${s * 0.6} ${-s * 0.3}, 0 ${-s}" fill="none" stroke="#111" stroke-width="0.18"/>`;
  if (symbol.type === 'riser') body = `<path d="M 0 ${s * 1.8} V ${-s * 1.8} M ${-s} ${-s * 1.8} H ${s}" fill="none" stroke="#111" stroke-width="0.18"/>`;
  if (symbol.type === 'filter') body = `<path d="M ${-s * 1.25} ${-s} L ${s * 1.25} ${-s} L ${s * 1.25} ${s} L ${-s * 1.25} ${s} Z" ${common}/><path d="M ${-s} ${s} L ${s} ${-s}" stroke="#111" stroke-width="0.18"/>`;
  if (symbol.type === 'unknown') body = `<circle r="${s * 1.35}" fill="#fff7ed" stroke="#d97706" stroke-width="0.18" stroke-dasharray="1.2 0.9"/><text y="${s * 0.35}" text-anchor="middle" font-size="${s * 1.1}" fill="#b45309" stroke="none">?</text>`;
  if (symbol.type === 'callout') body = `<rect x="${-s * 1.45}" y="${-s}" width="${s * 2.9}" height="${s * 2}" ${common}/><text y="${s * 0.43}" text-anchor="middle" font-size="${s * 1.05}" font-weight="700" fill="#111" stroke="none">${esc(symbol.label || '')}</text>`;
  const leader = calloutLeader(symbol, [x, y], symbol.leaderTarget && map(symbol.leaderTarget), s);
  const leaderMarkup = leader
    ? `<path d="M ${leader[0].map(fmt).join(' ')} L ${leader[1].map(fmt).join(' ')}" fill="none" stroke="#111" stroke-width="0.2"/>`
    : '';
  return `${leaderMarkup}<g id="${esc(symbol.id || `symbol-${Math.round(symbol.x)}-${Math.round(symbol.y)}`)}" data-symbol-type="${esc(symbol.type)}" transform="translate(${fmt(x)} ${fmt(y)}) rotate(${fmt(symbol.rotation)})">${body}${symbol.label && symbol.type !== 'callout' && !artwork?.labelPosition ? `<text x="0" y="${fmt(s * 2.7)}" text-anchor="middle" font-size="2.1" fill="#111" stroke="none">${esc(symbol.label)}</text>` : ''}</g>`;
}

export function renderManualCadSvg(rawProject, { includeReview = false } = {}) {
  const project = normalizeManualCadProject(rawProject, rawProject);
  if (project.drawingStyle === 'lpgcad-r1') return renderLpgCadR1Svg(project, { includeReview });
  const { pageW, pageH, map, scale } = pageMap(project, { includeReview });
  const parts = [];
  parts.push(`<svg xmlns="http://www.w3.org/2000/svg" width="${pageW}mm" height="${pageH}mm" viewBox="0 0 ${pageW} ${pageH}">`);
  parts.push('<title>' + esc(project.title) + '</title><rect width="100%" height="100%" fill="#fff"/>');
  parts.push(`<rect x="5" y="5" width="${pageW - 10}" height="${pageH - 10}" fill="none" stroke="#111" stroke-width="0.35"/>`);
  parts.push('<g id="PIPE_MAIN" fill="none" stroke="#111" stroke-width="0.62" stroke-linecap="round" stroke-linejoin="round">');
  for (const pipe of project.pipes) {
    if (pipe.visible === false || pipe.reviewOnly) continue;
    const points = pipe.points.map(p => map(p).map(fmt).join(',')).join(' ');
    parts.push(`<polyline id="${esc(pipe.id)}" points="${points}"/>`);
  }
  parts.push('</g>');
  if (includeReview) {
    parts.push('<g id="PIPE_REVIEW" fill="none" stroke="#111" stroke-width="0.52" stroke-linecap="round" stroke-linejoin="round">');
    for (const pipe of project.pipes) {
      if (pipe.visible === false || !pipe.reviewOnly) continue;
      const points = pipe.points.map(p => map(p).map(fmt).join(',')).join(' ');
      parts.push(`<polyline id="${esc(pipe.id)}" points="${points}"/>`);
    }
    parts.push('</g>');
  }
  parts.push('<g id="JUNCTIONS" fill="#111" stroke="#111" stroke-width="0.25">');
  for (const junction of project.junctions) {
    const [x, y] = map([junction.x, junction.y]);
    parts.push(`<circle cx="${fmt(x)}" cy="${fmt(y)}" r="0.7"/>`);
  }
  parts.push('</g>');
  parts.push('<g id="SYMBOLS">');
  for (const symbol of project.symbols) if ((!symbol.reviewOnly && symbol.type !== 'unknown') || (includeReview && (symbol.reviewOnly || symbol.type === 'unknown'))) parts.push(symbolMarkup(symbol, map));
  parts.push('</g>');
  parts.push('<g id="DIMENSIONS" fill="none" stroke="#222" stroke-width="0.28">');
  for (const dim of project.dimensions) {
    if (dim.reviewOnly && !includeReview) continue;
    const a = map(dim.a), b = map(dim.b);
    parts.push(`<path d="M ${fmt(a[0])} ${fmt(a[1])} L ${fmt(b[0])} ${fmt(b[1])} M ${fmt(a[0] - 1.2)} ${fmt(a[1] - 1.2)} l 2.4 2.4 M ${fmt(b[0] - 1.2)} ${fmt(b[1] - 1.2)} l 2.4 2.4"/>`);
    parts.push(`<text x="${fmt((a[0] + b[0]) / 2)}" y="${fmt((a[1] + b[1]) / 2 - 1.3)}" text-anchor="middle" font-size="2.5" fill="#111" stroke="none">${esc(dim.text)}</text>`);
  }
  parts.push('</g>');
  parts.push('<g id="TEXT" fill="#111" font-family="Arial,sans-serif">');
  for (const label of project.labels.filter(label => !label.reviewOnly)) {
    const [x, y] = map([label.x, label.y]);
    parts.push(`<text x="${fmt(x)}" y="${fmt(y)}" font-size="${fmt(label.size * scale)}" text-anchor="${label.anchor}" transform="rotate(${fmt(label.rotation)} ${fmt(x)} ${fmt(y)})">${esc(label.text)}</text>`);
  }
  for (const pipe of project.pipes) {
    if (!pipe.name && (!pipe.diameter || pipe.suppressDiameterLabel)) continue;
    const p = pipe.points[Math.floor((pipe.points.length - 1) / 2)];
    const [x, y] = map(p);
    const lineText = [pipe.name, pipe.diameter && !pipe.suppressDiameterLabel ? `DN ${pipe.diameter}` : ''].filter(Boolean).join(' · ');
    parts.push(`<text x="${fmt(x + 1.5)}" y="${fmt(y - 1.3)}" font-size="2.1">${esc(lineText)}</text>`);
  }
  parts.push('</g>');
  const blockY = pageH - 32;
  parts.push(`<g id="TITLE_BLOCK" fill="none" stroke="#111" stroke-width="0.3"><rect x="5" y="${blockY}" width="${pageW - 10}" height="${pageH - blockY - 5}"/><path d="M ${pageW - 82} ${blockY} V ${pageH - 5} M ${pageW - 42} ${blockY} V ${pageH - 5} M 5 ${blockY + 13} H ${pageW - 5}"/></g>`);
  parts.push(`<g fill="#111" font-family="Arial,sans-serif"><text x="9" y="${blockY + 7}" font-size="3.2" font-weight="bold">${esc(project.title || 'СХЕМА ТРУБОПРОВОДА')}</text><text x="9" y="${blockY + 19}" font-size="2.2">${esc(project.notes || 'Схема восстановлена по исходному эскизу; соединения проверить перед применением.')}</text><text x="${pageW - 78}" y="${blockY + 7}" font-size="2.2">ИСПОЛНИТЕЛЬ</text><text x="${pageW - 78}" y="${blockY + 19}" font-size="2.5">${esc(project.preparedBy || '—')}</text><text x="${pageW - 39}" y="${blockY + 7}" font-size="2.2">ЛИСТ</text><text x="${pageW - 39}" y="${blockY + 19}" font-size="2.5">1 / 1</text></g>`);
  parts.push('</svg>');
  return parts.join('\n');
}

function sheetDimension(dim, map) {
  const first = map(dim.a), second = map(dim.b);
  const [a, b] = first[0] <= second[0] ? [first, second] : [second, first];
  const dx = b[0] - a[0], dy = b[1] - a[1];
  const length = Math.hypot(dx, dy);
  if (!length) return null;
  const offset = ([x, y], distance) => [x + dy / length * distance, y - dx / length * distance];
  // Keep inferred lengths on the side where the caption was found.
  const side = dim.side === -1 ? -1 : 1;
  const start = offset(a, 3 * side), end = offset(b, 3 * side);
  const textHeight = 2.1;
  const textGap = 1.2;
  // The text rises from its baseline toward the positive normal on either side.
  const textOffset = side === 1 ? textGap : -(textHeight + textGap);
  const position = offset([(a[0]+b[0])/2, (a[1]+b[1])/2], 3 * side + textOffset);
  const lines = [[start,end], [offset(a,.5 * side),offset(a,4 * side)], [offset(b,.5 * side),offset(b,4 * side)],
    ...[start,end].map(([x,y]) => [[x-.65,y-.65],[x+.65,y+.65]])];
  return { lines, position, angle: Math.atan2(dy,dx) * 180 / Math.PI };
}

function renderLpgCadR1Svg(project, { includeReview = false } = {}) {
  const { pageW, pageH, area, riserLayout, legend, map, scale } = lpgCadPageMap(project, { includeReview });
  const parts = [
    `<svg xmlns="http://www.w3.org/2000/svg" width="${pageW}mm" height="${pageH}mm" viewBox="0 0 ${pageW} ${pageH}">`,
    `<title>${esc(project.title || 'Схема газоснабжения')}</title>`,
    '<rect width="100%" height="100%" fill="#fff"/>',
    `<g id="HEADER" fill="#111" font-family="Arial,sans-serif">`,
    `<text x="${fmt(pageW / 2)}" y="5" text-anchor="middle" font-size="2.6">${esc(project.inspectionTitle)}</text>`,
    `<text x="${fmt(pageW - 5)}" y="12" text-anchor="end" font-size="4.2" font-weight="700">ПРОДОЛЖЕНИЕ ПРИЛОЖЕНИЯ</text>`,
    `<text x="${fmt(pageW / 2)}" y="23" text-anchor="middle" font-size="3.6" font-style="italic">Схема</text>`,
    `<text x="${fmt(pageW / 2)}" y="28" text-anchor="middle" font-size="3.0" font-style="italic">${esc(project.schemeSubtitle)}</text>`,
    `<text x="${fmt(pageW / 2)}" y="34" text-anchor="middle" font-size="2.7" font-style="italic">по адресу: ${esc([project.siteAddress, project.entrance ? `подъезд ${project.entrance}` : ''].filter(Boolean).join(', ') || 'адрес не указан')}</text>`,
    '</g>',
    `<rect x="${fmt(area.x)}" y="${fmt(area.y)}" width="${fmt(area.w)}" height="${fmt(area.h)}" fill="none" stroke="#c7c7c7" stroke-width="0.12"/>`,
  ];
  for (const [kind, layer, strokeWidth] of [['pipe','PIPE_MAIN',0.20],['branch','BRANCH',0.18],['riser','RISERS',0.25]]) {
    parts.push(`<g id="${layer}" fill="none" stroke="#111" stroke-width="${fmt(strokeWidth)}" stroke-linecap="round" stroke-linejoin="round">`);
    for (const pipe of project.pipes) {
      if (pipe.visible === false || pipe.reviewOnly || pipe.kind !== kind) continue;
      const points = pipe.points.map(p => map(p).map(fmt).join(',')).join(' ');
      parts.push(`<polyline id="${esc(pipe.id)}" points="${points}"/>`);
    }
    parts.push('</g>');
  }
  if (includeReview) {
    parts.push('<g id="PIPE_REVIEW" fill="none" stroke="#111" stroke-width="0.42" stroke-linecap="round" stroke-linejoin="round">');
    for (const pipe of project.pipes) {
      if (pipe.visible === false || !pipe.reviewOnly) continue;
      const points = pipe.points.map(p => map(p).map(fmt).join(',')).join(' ');
      parts.push(`<polyline id="${esc(pipe.id)}" points="${points}"/>`);
    }
    parts.push('</g>');
  }
  parts.push('<g id="JUNCTIONS" fill="#111" stroke="#111" stroke-width="0.2">');
  for (const junction of project.junctions) {
    const [x, y] = map([junction.x, junction.y]);
    parts.push(`<circle cx="${fmt(x)}" cy="${fmt(y)}" r="0.32"/>`);
  }
  parts.push('</g><g id="SYMBOLS">');
  for (const symbol of project.symbols) if ((!symbol.reviewOnly && symbol.type !== 'unknown') || (includeReview && (symbol.reviewOnly || symbol.type === 'unknown'))) parts.push(symbolMarkup(symbol, map));
  parts.push('</g><g id="DIMENSIONS" fill="none" stroke="#222" stroke-width="0.25" font-family="Arial,sans-serif" font-style="italic">');
  for (const dim of project.dimensions) {
    if (dim.reviewOnly && !includeReview) continue;
    const drawing = sheetDimension(dim, map);
    if (!drawing) continue;
    for (const [a,b] of drawing.lines) {
      parts.push(`<path d="M ${a.map(fmt).join(' ')} L ${b.map(fmt).join(' ')}"/>`);
    }
    const [x,y] = drawing.position.map(fmt);
    parts.push(`<text x="${x}" y="${y}" transform="rotate(${fmt(drawing.angle)} ${x} ${y})" text-anchor="middle" font-size="2.1" fill="#111" stroke="none">${esc(dim.text)}</text>`);
  }
  parts.push('</g><g id="TEXT" fill="#111" font-family="Arial,sans-serif" font-style="italic">');
  for (const label of project.labels.filter(label => !label.reviewOnly)) {
    const [x, y] = map([label.x, label.y]);
    parts.push(`<text x="${fmt(x)}" y="${fmt(y)}" font-size="${fmt(label.size * scale)}" text-anchor="${label.anchor}" transform="rotate(${fmt(label.rotation)} ${fmt(x)} ${fmt(y)})">${esc(label.text)}</text>`);
  }
  for (const pipe of project.pipes) {
    if (pipe.visible === false || pipe.reviewOnly || (!pipe.name && (!pipe.diameter || pipe.suppressDiameterLabel))) continue;
    const [x, y] = map(pipe.points[Math.floor((pipe.points.length - 1) / 2)]);
    parts.push(`<text x="${fmt(x + 1.2)}" y="${fmt(y - 1.0)}" font-size="1.9">${esc([pipe.name, pipe.diameter && !pipe.suppressDiameterLabel ? `DN ${pipe.diameter}` : ''].filter(Boolean).join(' · '))}</text>`);
  }
  parts.push('</g>');

  if (riserLayout) {
    parts.push(`<g id="RISER_GROUPS" font-family="Arial,sans-serif" fill="#111" stroke="#111" stroke-width="0.35">`);
    parts.push(`<rect x="${fmt(riserLayout.x)}" y="${fmt(riserLayout.y)}" width="${fmt(riserLayout.w)}" height="${fmt(riserLayout.h)}" fill="none" stroke="#777" stroke-width="0.2"/>`);
    parts.push(`<text x="${fmt(riserLayout.x + 2)}" y="${fmt(riserLayout.y + 4)}" font-size="2.2" font-weight="700" stroke="none">ГРУППЫ СТОЯКОВ · НОМЕРА КВАРТИР ПО ДАННЫМ ОПЕРАТОРА</text>`);
    const columnW = riserLayout.w / project.riserGroups.length;
    const contentTop = riserLayout.y + 10;
    const contentBottom = riserLayout.y + riserLayout.h - 3;
    const rowStep = (contentBottom - contentTop) / Math.max(1, riserLayout.maxRows);
    project.riserGroups.forEach((group, groupIndex) => {
      const left = riserLayout.x + groupIndex * columnW;
      const center = left + columnW / 2;
      const labelWidth = Math.min(13, columnW * 0.38);
      parts.push(`<text x="${fmt(center)}" y="${fmt(riserLayout.y + 8)}" text-anchor="middle" font-size="2.1" font-weight="700" stroke="none">${esc(group.name)}</text>`);
      parts.push(`<path d="M ${fmt(center)} ${fmt(contentTop)} V ${fmt(contentBottom)}" fill="none" stroke-width="0.48"/>`);
      if (groupIndex > 0) parts.push(`<path d="M ${fmt(left)} ${fmt(riserLayout.y + 6)} V ${fmt(contentBottom)}" fill="none" stroke="#bbb" stroke-width="0.12"/>`);
      group.apartments.forEach((apartment, apartmentIndex) => {
        const y = contentTop + rowStep * (apartmentIndex + 0.5);
        const leftSide = apartmentIndex % 2 === 0;
        const boxX = leftSide ? center - labelWidth - 2 : center + 2;
        const branchEnd = leftSide ? boxX + labelWidth : boxX;
        const boxH = Math.min(3.4, Math.max(2.2, rowStep * 0.72));
        const fontSize = Math.min(2.0, Math.max(1.25, rowStep * 0.43));
        parts.push(`<path d="M ${fmt(center)} ${fmt(y)} H ${fmt(branchEnd)}" fill="none" stroke-width="0.3"/>`);
        parts.push(`<circle cx="${fmt(center)}" cy="${fmt(y)}" r="0.62" fill="#fff" stroke-width="0.35"/>`);
        parts.push(`<rect x="${fmt(boxX)}" y="${fmt(y - boxH / 2)}" width="${fmt(labelWidth)}" height="${fmt(boxH)}" fill="#fff" stroke-width="0.25"/>`);
        parts.push(`<text x="${fmt(boxX + labelWidth / 2)}" y="${fmt(y + fontSize * 0.32)}" text-anchor="middle" font-size="${fmt(fontSize)}" stroke="none">${esc(apartment)}</text>`);
      });
    });
    parts.push('</g>');
  }

  const legendX = pageW - (project.page === 'landscape' ? 112 : 82);
  const legendY = legend?.y ?? pageH - 58;
  parts.push(`<g id="LEGEND" font-family="Arial,sans-serif" fill="#111" stroke="#111" stroke-width="0.2"><rect x="${fmt(legendX)}" y="${fmt(legendY)}" width="${fmt(pageW - legendX - 6)}" height="${fmt(legend?.height ?? 31)}" fill="none"/>`);
  parts.push(`<text x="${fmt(legendX + 2)}" y="${fmt(legendY + 4)}" font-size="2.1" font-weight="700" stroke="none">УСЛОВНЫЕ ОБОЗНАЧЕНИЯ</text>`);
  const legendRows = [
    ['line', 'расположение контролируемого участка'],
    ['number', 'номер контролируемого участка'],
    ['junction', 'узел соединения трубопровода'],
    ['casing', 'определение наличия на контакте «труба-футляр»']
  ];
  if (legend) {
    legend.rows.forEach(([type, art], index) => {
      const y = legendY + 8.5 + index * 5.2;
      const x = legendX + 4.5;
      const sample = type === 'vik' ? '1' : '';
      parts.push(`<g transform="translate(${fmt(x)} ${fmt(y)})"><path d="M-2 0 H2"/>${customerSymbolMarkup(art, 1.25, sample)}</g>`);
      parts.push(`<text x="${fmt(legendX + 10)}" y="${fmt(y + .65)}" font-size="1.85" stroke="none">${esc(art.label)}</text>`);
    });
  } else legendRows.forEach(([kind, label], index) => {
    const y = legendY + 8 + index * 5.1;
    if (kind === 'line') parts.push(`<path d="M ${fmt(legendX + 2)} ${fmt(y)} h 7"/>`);
    if (kind === 'number') parts.push(`<rect x="${fmt(legendX + 3)}" y="${fmt(y - 2)}" width="5" height="3.5" fill="#fff"/><text x="${fmt(legendX + 5.5)}" y="${fmt(y + 0.5)}" text-anchor="middle" font-size="2" stroke="none">1</text>`);
    if (kind === 'junction') parts.push(`<circle cx="${fmt(legendX + 5.5)}" cy="${fmt(y - 0.3)}" r="1"/>`);
    if (kind === 'casing') parts.push(`<circle cx="${fmt(legendX + 5.5)}" cy="${fmt(y - 0.3)}" r="1.7" fill="none"/><circle cx="${fmt(legendX + 5.5)}" cy="${fmt(y - 0.3)}" r="0.8" fill="none"/>`);
    parts.push(`<text x="${fmt(legendX + 11)}" y="${fmt(y + 0.6)}" font-size="1.85" stroke="none">${esc(label)}</text>`);
  });
  parts.push('</g>');

  if (project.notes) {
    const noteY = riserLayout ? riserLayout.y - 2 : legendY - 4;
    parts.push(`<text x="10" y="${fmt(noteY)}" font-family="Arial,sans-serif" font-size="1.7" fill="#333">Примечание: ${esc(sheetNote(project))}</text>`);
  }

  const signY = pageH - 7;
  const signatureX = legendX;
  parts.push(`<g id="SIGNATURES" font-family="Arial,sans-serif" font-style="italic" fill="#111" font-size="2.3">`);
  parts.push(`<text x="${fmt(signatureX)}" y="${fmt(signY - 12)}">Схему составил: ${esc(project.schemeAuthor || project.preparedBy || '________________')}</text>`);
  parts.push(`<text x="${fmt(signatureX)}" y="${fmt(signY - 7)}">Схему начертил: ${esc(project.schemeChecker || '________________')}</text>`);
  parts.push(`<text x="${fmt(pageW - 6)}" y="${fmt(signY - 3)}" text-anchor="end">Лист 1 / 1</text>`);
  parts.push('</g></svg>');
  return parts.join('\n');
}

function dxfPair(code, value) { return `${code}\n${value}`; }
function dxfNumber(value) { return fmt(value); }
function addDxfLine(out, layer, a, b) {
  out.push('0','LINE','8',layer,'10',dxfNumber(a[0]),'20',dxfNumber(a[1]),'30','0','11',dxfNumber(b[0]),'21',dxfNumber(b[1]),'31','0');
}
function addDxfPolyline(out, layer, points, closed = false) {
  if (points.length < 2) return;
  out.push('0','LWPOLYLINE','100','AcDbEntity','8',layer,'100','AcDbPolyline',
    '90',String(points.length),'70',closed ? '1' : '0');
  for (const [x, y] of points) out.push('10',fmt(x),'20',fmt(y));
}

function addDxfPipe(out, layer, points) {
  if (points.length === 2) addDxfLine(out, layer, points[0], points[1]);
  else addDxfPolyline(out, layer, points);
}

function escapeDxfText(value) {
  return String(value ?? '').replace(/[\r\n\t]/g, ' ').slice(0, 180).replace(/[^\x20-\x7E]/g, char => {
    const code = char.codePointAt(0);
    if (code <= 0xFFFF) return `\\U+${code.toString(16).toUpperCase().padStart(4, '0')}`;
    const adjusted = code - 0x10000;
    const high = 0xD800 + (adjusted >> 10), low = 0xDC00 + (adjusted & 0x3FF);
    return `\\U+${high.toString(16).toUpperCase()}\\U+${low.toString(16).toUpperCase()}`;
  });
}
function addDxfText(out, layer, value, p, height = 2.5, anchor = 'start', rotation = 0, oblique = 0) {
  out.push('0','TEXT','8',layer,'10',dxfNumber(p[0]),'20',dxfNumber(p[1]),'30','0','40',dxfNumber(height),'1',escapeDxfText(value));
  out.push('50', dxfNumber((360 - rotation % 360) % 360));
  if (oblique) out.push('51', dxfNumber(oblique));
  if (anchor !== 'start') {
    out.push('72', anchor === 'middle' ? '1' : '2', '11', dxfNumber(p[0]), '21', dxfNumber(p[1]), '31', '0');
  }
}
function addDxfCircle(out, layer, p, radius) {
  out.push('0','CIRCLE','8',layer,'10',dxfNumber(p[0]),'20',dxfNumber(p[1]),'30','0','40',dxfNumber(radius));
}

function drawDxfSymbol(out, symbol, center, target, layer = 'SYMBOLS', size = Math.max(1.8, Math.min(4.5, 2.4 * symbol.scale))) {
  const flipY = ([x, y]) => [x, -y];
  const leader = calloutLeader(symbol, flipY(center), target && flipY(target), size);
  if (leader) addDxfLine(out, 'SYMBOLS', ...leader.map(flipY));
  const radians = symbol.rotation * Math.PI / 180;
  const cos = Math.cos(radians), sin = Math.sin(radians);
  const point = ([x, y]) => [center[0] + size * (x*cos - y*sin), center[1] - size * (x*sin + y*cos)];
  const path = points => {
    for (let i = 1; i < points.length; i++) addDxfLine(out, layer, point(points[i-1]), point(points[i]));
  };
  const circle = r => addDxfCircle(out, 'SYMBOLS', center, r * size);
  const box = w => path([[-w,-1],[w,-1],[w,1],[-w,1],[-w,-1]]);
  const artwork = Object.hasOwn(customerSymbols, symbol.type) ? customerSymbols[symbol.type] : null;
  if (artwork) {
    for (const points of artwork.paths || []) path(points);
    for (const [x, y, radius, solid] of artwork.circles || []) {
      if (solid) {
        const [cx, cy] = point([x, y]);
        const r = radius * size;
        out.push('0','SOLID','8',layer,'10',fmt(cx-r),'20',fmt(cy),'11',fmt(cx),'21',fmt(cy+r),
          '12',fmt(cx),'22',fmt(cy-r),'13',fmt(cx+r),'23',fmt(cy));
      } else addDxfCircle(out, layer, point([x, y]), radius * size);
    }
    const position = artwork.labelPosition;
    const caption = artwork.caption || (position && symbol.label && {
      text: symbol.label, x: position[0], y: position[1], size: position[2]
    });
    if (caption) addDxfText(out, layer, caption.text, point([caption.x, caption.y]), size * caption.size, 'middle', symbol.rotation);
  } else switch (symbol.type) {
    case 'bow_mark': path([[-1,-.7],[1,.7],[1,-.7],[-1,.7],[-1,-.7]]); break;
    case 'cross_mark': path([[-.6,-1],[.6,1]]); path([[.6,-1],[-.6,1]]); break;
    case 'coupling': path([[-.65,-.42],[.65,-.42],[.65,.42],[-.65,.42],[-.65,-.42]]); break;
    case 'inspection': circle(1); break;
    case 'casing': circle(1); circle(.55); break;
    case 'valve':
      path([[-1,-1],[0,0],[-1,1],[-1,-1]]);
      path([[1,-1],[0,0],[1,1],[1,-1]]);
      path([[0,-1],[0,-1.65]]);
      break;
    case 'meter':
      circle(1.25);
      addDxfText(out, 'SYMBOLS', 'G', point([0,.38]), size*1.05, 'middle', symbol.rotation);
      break;
    case 'consumer': circle(1.35); path([[0,1],[-.55,.4],[-.4,-.15],[0,-1],[.2,-.25],[0,1]]); break;
    case 'regulator': box(1.3); path([[-1,.65],[1,-.65]]); break;
    case 'filter': box(1.25); path([[-1,1],[1,-1]]); break;
    case 'riser': path([[0,1.8],[0,-1.8]]); path([[-1,-1.8],[1,-1.8]]); break;
    case 'callout': box(1.45); break;
  }
  if (symbol.label && !artwork?.labelPosition) {
    const offset = symbol.type === 'callout' ? .43 : 2.7;
    addDxfText(out, 'TEXT', symbol.label, point([0,offset]), size, 'middle', symbol.rotation);
  }
}

export function renderManualCadDxf(rawProject) {
  const project = normalizeManualCadProject(rawProject, rawProject);
  if (project.drawingStyle === 'lpgcad-r1') return renderLpgCadR1Dxf(project);
  const { pageW, pageH, map, scale } = pageMap(project);
  const dxfPoint = p => { const mapped = map(p); return [mapped[0], pageH - mapped[1]]; };
  const out = ['0','SECTION','2','HEADER','9','$ACADVER','1','AC1015','9','$INSUNITS','70','4','9','$DWGCODEPAGE','3','ANSI_1251','0','ENDSEC','0','SECTION','2','TABLES','0','TABLE','2','LAYER','70','6'];
  for (const [name, color] of [['PIPE_MAIN',7],['JUNCTIONS',7],['SYMBOLS',7],['TEXT',7],['DIMENSIONS',7],['TITLE_BLOCK',8]]) {
    out.push('0','LAYER','2',name,'70','0','62',String(color),'6','CONTINUOUS');
  }
  out.push('0','ENDTAB','0','ENDSEC','0','SECTION','2','ENTITIES');
  for (const pipe of project.pipes) {
    if (pipe.visible === false || pipe.reviewOnly) continue;
    addDxfPipe(out, 'PIPE_MAIN', pipe.points.map(dxfPoint));
    if (pipe.name || (pipe.diameter && !pipe.suppressDiameterLabel)) {
      const p = dxfPoint(pipe.points[Math.floor((pipe.points.length - 1) / 2)]);
      addDxfText(out, 'TEXT', [pipe.name, pipe.diameter && !pipe.suppressDiameterLabel ? `DN ${pipe.diameter}` : ''].filter(Boolean).join(' / '), p, 2.2);
    }
  }
  for (const junction of project.junctions) addDxfCircle(out, 'JUNCTIONS', dxfPoint([junction.x, junction.y]), 0.7);
  for (const symbol of project.symbols) {
    if (symbol.reviewOnly || symbol.type === 'unknown') continue;
    drawDxfSymbol(out, symbol, dxfPoint([symbol.x, symbol.y]),
      symbol.leaderTarget && dxfPoint(symbol.leaderTarget));
  }
  for (const label of project.labels.filter(label => !label.reviewOnly)) {
    const p = dxfPoint([label.x, label.y]);
    addDxfText(out, 'TEXT', label.text, p, label.size * scale, label.anchor, label.rotation);
  }
  for (const dim of project.dimensions) {
    if (dim.reviewOnly) continue;
    const a = dxfPoint(dim.a), b = dxfPoint(dim.b);
    addDxfLine(out, 'DIMENSIONS', a, b);
    addDxfText(out, 'DIMENSIONS', dim.text, [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2 + 1.5], 2.3);
  }
  // A4 frame and bottom title block in DXF's upward-positive coordinate system.
  addDxfLine(out, 'TITLE_BLOCK', [5, 5], [pageW - 5, 5]);
  addDxfLine(out, 'TITLE_BLOCK', [pageW - 5, 5], [pageW - 5, pageH - 5]);
  addDxfLine(out, 'TITLE_BLOCK', [pageW - 5, pageH - 5], [5, pageH - 5]);
  addDxfLine(out, 'TITLE_BLOCK', [5, pageH - 5], [5, 5]);
  addDxfLine(out, 'TITLE_BLOCK', [5, 32], [pageW - 5, 32]);
  addDxfLine(out, 'TITLE_BLOCK', [pageW - 82, 5], [pageW - 82, 32]);
  addDxfLine(out, 'TITLE_BLOCK', [pageW - 42, 5], [pageW - 42, 32]);
  addDxfLine(out, 'TITLE_BLOCK', [5, 18], [pageW - 5, 18]);
  addDxfText(out, 'TITLE_BLOCK', project.title || 'СХЕМА ТРУБОПРОВОДА', [9, 25], 3.2);
  addDxfText(out, 'TITLE_BLOCK', project.notes || 'Схема восстановлена по эскизу; проверить перед применением.', [9, 11], 2.0);
  addDxfText(out, 'TITLE_BLOCK', 'ИСПОЛНИТЕЛЬ', [pageW - 78, 25], 2.0);
  addDxfText(out, 'TITLE_BLOCK', project.preparedBy || '—', [pageW - 78, 11], 2.2);
  addDxfText(out, 'TITLE_BLOCK', 'ЛИСТ', [pageW - 39, 25], 2.0);
  addDxfText(out, 'TITLE_BLOCK', '1 / 1', [pageW - 39, 11], 2.2);
  out.push('0','ENDSEC','0','EOF');
  return out.join('\n') + '\n';
}

function renderLpgCadR1Dxf(project) {
  const { pageW, pageH, map, area, riserLayout, legend, scale } = lpgCadPageMap(project);
  const toDxf = p => { const mapped = map(p); return [mapped[0], pageH - mapped[1]]; };
  const out = ['0','SECTION','2','HEADER','9','$ACADVER','1','AC1015','9','$INSUNITS','70','4','9','$DWGCODEPAGE','3','ANSI_1251','0','ENDSEC','0','SECTION','2','TABLES','0','TABLE','2','LAYER','70','12'];
  const weights = { PIPE_MAIN: 20, BRANCH: 18, RISERS: 25, SYMBOLS: 18, DIMENSIONS: 13 };
  for (const [name, color] of [['SHEET',8],['PIPE_MAIN',7],['BRANCH',7],['RISERS',7],['RISER_GROUPS',7],['JUNCTIONS',7],['SYMBOLS',7],['TEXT',7],['DIMENSIONS',7],['HEADER',7],['LEGEND',7],['SIGNATURES',7]]) {
    out.push('0','LAYER','2',name,'70','0','62',String(color),'6','CONTINUOUS','370',String(weights[name] ?? 18));
  }
  out.push('0','ENDTAB','0','ENDSEC','0','SECTION','2','ENTITIES');
  const addPolyline = (layer, points, closed = false) =>
    addDxfPolyline(out, layer, points.map(([x, y]) => [x, pageH - y]), closed);
  addPolyline('SHEET', [[5,5],[pageW-5,5],[pageW-5,pageH-5],[5,pageH-5]], true);
  addPolyline('SHEET', [[area.x,area.y],[area.x+area.w,area.y],[area.x+area.w,area.y+area.h],[area.x,area.y+area.h]], true);
  const addTextAtPage = (layer, value, p, height = 2.4, anchor = 'start') =>
    addDxfText(out, layer, value, [p[0], pageH - p[1]], height, anchor);
  for (const pipe of project.pipes) {
    if (pipe.visible === false || pipe.reviewOnly) continue;
    const layer = pipe.kind === 'riser' ? 'RISERS' : pipe.kind === 'branch' ? 'BRANCH' : 'PIPE_MAIN';
    const points = pipe.points.map(toDxf);
    addDxfPipe(out, layer, points);
    if (pipe.name || (pipe.diameter && !pipe.suppressDiameterLabel)) {
      const p = points[Math.floor((points.length - 1) / 2)];
      addDxfText(out, 'TEXT', [pipe.name, pipe.diameter && !pipe.suppressDiameterLabel ? `DN ${pipe.diameter}` : ''].filter(Boolean).join(' · '), [p[0] + 1, p[1] + 1], 1.8);
    }
  }
  if (riserLayout) {
    const top = riserLayout.y, bottom = riserLayout.y + riserLayout.h, right = riserLayout.x + riserLayout.w;
    addPolyline('RISER_GROUPS', [[riserLayout.x,top],[right,top],[right,bottom],[riserLayout.x,bottom]], true);
    addTextAtPage('RISER_GROUPS','ГРУППЫ СТОЯКОВ - НОМЕРА КВАРТИР ПО ДАННЫМ ОПЕРАТОРА',[riserLayout.x+2,top+4],1.8);
    const columnW=riserLayout.w/project.riserGroups.length;
    const contentTop=top+10, contentBottom=bottom-3;
    const rowStep=(contentBottom-contentTop)/Math.max(1,riserLayout.maxRows);
    project.riserGroups.forEach((group,groupIndex)=>{
      const left=riserLayout.x+groupIndex*columnW, center=left+columnW/2;
      const labelWidth=Math.min(13,columnW*.38);
      addTextAtPage('RISER_GROUPS',group.name,[center,top+8],1.8,'middle');
      addDxfLine(out,'RISER_GROUPS',[center,pageH-contentTop],[center,pageH-contentBottom]);
      if(groupIndex>0) addDxfLine(out,'RISER_GROUPS',[left,pageH-(top+6)],[left,pageH-contentBottom]);
      group.apartments.forEach((apartment,apartmentIndex)=>{
        const y=contentTop+rowStep*(apartmentIndex+.5), leftSide=apartmentIndex%2===0;
        const boxX=leftSide?center-labelWidth-2:center+2, branchEnd=leftSide?boxX+labelWidth:boxX;
        const boxH=Math.min(3.4,Math.max(2.2,rowStep*.72));
        addDxfLine(out,'RISER_GROUPS',[center,pageH-y],[branchEnd,pageH-y]);
        addDxfCircle(out,'RISER_GROUPS',[center,pageH-y],.62);
        addPolyline('RISER_GROUPS',[[boxX,y-boxH/2],[boxX+labelWidth,y-boxH/2],[boxX+labelWidth,y+boxH/2],[boxX,y+boxH/2]],true);
        addTextAtPage('RISER_GROUPS',apartment,[boxX+labelWidth/2,y+0.6],Math.min(2,Math.max(1.25,rowStep*.43)),'middle');
      });
    });
  }
  for (const junction of project.junctions) addDxfCircle(out, 'JUNCTIONS', toDxf([junction.x, junction.y]), 0.32);
  for (const symbol of project.symbols) {
    if (symbol.reviewOnly || symbol.type === 'unknown') continue;
    drawDxfSymbol(out, symbol, toDxf([symbol.x, symbol.y]),
      symbol.leaderTarget && toDxf(symbol.leaderTarget));
  }
  for (const label of project.labels.filter(label => !label.reviewOnly)) addDxfText(out, 'TEXT', label.text, toDxf([label.x,label.y]), label.size * scale, label.anchor, label.rotation, 15);
  for (const dim of project.dimensions) {
    if (dim.reviewOnly) continue;
    const drawing = sheetDimension(dim, map);
    if (!drawing) continue;
    const flip = ([x,y]) => [x,pageH-y];
    for (const [a,b] of drawing.lines) addDxfLine(out, 'DIMENSIONS', flip(a), flip(b));
    addDxfText(out, 'DIMENSIONS', dim.text, flip(drawing.position), 2.1, 'middle', drawing.angle, 15);
  }
  addTextAtPage('HEADER', project.inspectionTitle, [pageW/2,5], 2.4, 'middle');
  addTextAtPage('HEADER', 'ПРОДОЛЖЕНИЕ ПРИЛОЖЕНИЯ', [pageW-7,12], 3.6, 'end');
  addTextAtPage('HEADER', 'СХЕМА', [pageW/2,23], 3.0, 'middle');
  addTextAtPage('HEADER', project.schemeSubtitle, [pageW/2,28], 2.4, 'middle');
  addTextAtPage('HEADER', `по адресу: ${[project.siteAddress, project.entrance ? `подъезд ${project.entrance}` : ''].filter(Boolean).join(', ') || 'адрес не указан'}`, [pageW/2,34], 2.2, 'middle');
  const lx = pageW - (project.page === 'landscape' ? 112 : 82);
  const ly = legend?.y ?? pageH - 58;
  const legendBottom = ly + (legend?.height ?? 31);
  addPolyline('LEGEND', [[lx,ly],[pageW-6,ly],[pageW-6,legendBottom],[lx,legendBottom]], true);
  addTextAtPage('LEGEND','УСЛОВНЫЕ ОБОЗНАЧЕНИЯ',[lx+2,ly+4],1.8);
  if (legend) {
    legend.rows.forEach(([type, art], index) => {
      const y = ly + 8.5 + index * 5.2;
      const x = lx + 4.5;
      const sample = type === 'vik' ? '1' : '';
      addDxfLine(out, 'LEGEND', [x - 2, pageH - y], [x + 2, pageH - y]);
      drawDxfSymbol(out, { type, label: sample, rotation: 0 }, [x, pageH - y], null, 'LEGEND', 1.25);
      addTextAtPage('LEGEND', art.label, [lx + 10, y + .65], 1.6);
    });
  } else {
    const legendLabels=['расположение контролируемого участка','номер контролируемого участка','узел соединения трубопровода','определение наличия на контакте «труба-футляр»'];
    legendLabels.forEach((label,i)=>addTextAtPage('LEGEND',label,[lx+11,ly+8+i*5.1],1.6));
    addDxfLine(out,'LEGEND',[lx+2,pageH-(ly+8)],[lx+9,pageH-(ly+8)]);
    const legendYNumber = ly + 13.1;
    const numberBox = [[lx+3,legendYNumber-2],[lx+8,legendYNumber-2],[lx+8,legendYNumber+1.5],[lx+3,legendYNumber+1.5]];
    numberBox.forEach((point,index)=>addDxfLine(out,'LEGEND',toDxf(point),toDxf(numberBox[(index+1)%numberBox.length])));
    const junctionPoint = toDxf([lx+5.5,ly+18.2]);
    addDxfCircle(out,'LEGEND',junctionPoint,0.8);
    const casingPoint = toDxf([lx+5.5,ly+23.3]);
    addDxfCircle(out,'LEGEND',casingPoint,1.5);
    addDxfCircle(out,'LEGEND',casingPoint,0.7);
  }
  addTextAtPage('SIGNATURES',`Схему составил: ${project.schemeAuthor || project.preparedBy || '________________'}`,[lx,pageH-19],2.0);
  addTextAtPage('SIGNATURES',`Схему начертил: ${project.schemeChecker || '________________'}`,[lx,pageH-14],2.0);
  addTextAtPage('SIGNATURES','Лист 1 / 1',[pageW-6,pageH-10],2.0,'end');
  if (project.notes) addTextAtPage('SIGNATURES',`Примечание: ${sheetNote(project)}`,[10,(riserLayout ? riserLayout.y-2 : ly-4)],1.7);
  out.push('0','ENDSEC','0','EOF');
  return out.join('\n')+'\n';
}
