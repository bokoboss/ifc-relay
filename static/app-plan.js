// IFC Relay UI - 2D plan: tools, drawing with preview/confirm, undo/redo, the plan-edit list.
// Classic script loaded after app.js (shared globals; order set in index.html).

// ---- 2D plan ------------------------------------------------------------------
let planTool = 'select';

function planLevels() {
  return (currentSemantic?.levels || []).filter(l => (currentSemantic.areas || []).some(a => Number(a.level_key) === Number(l.key)));
}

document.getElementById('planModeBtn').addEventListener('click', () => {
  restoreSemanticPreview();
  const v = viewer();
  const levels = planLevels();
  if (!currentSemantic || !levels.length || !v) {
    setMessage('เปิดแปลน 2D ได้หลังกด "เตรียมโมเดลคนเดิน"');
    return;
  }
  const select = document.getElementById('planLevelSelect');
  const keep = select.value;
  select.innerHTML = '';
  for (const level of levels) {
    const option = document.createElement('option');
    option.value = String(level.key);
    option.textContent = `${level.name} (${Number(level.z).toFixed(2)} ม.)`;
    select.appendChild(option);
  }
  if (keep && levels.some(l => String(l.key) === keep)) select.value = keep;
  if (v.enterPlan(Number(select.value))) {
    v.setPlanShape(planShapeKind);
    setPlanToolAndHint(planTool, { cancelPending: false });
    setViewerBadge('plan');
    setActiveModeButton('planModeBtn');
    setMessage('แปลน 2D: เลื่อน/ซูมด้วยเมาส์ · เลือกเครื่องมือด้านขวาบน · การแก้ไขมีผลเมื่อกด "เตรียมโมเดลคนเดิน" อีกครั้ง');
  }
});

document.getElementById('planLevelSelect').addEventListener('change', event => {
  if (pendingShape) hideConfirm();
  issueAreaDraft = null;
  planDraftVertices = 0;
  viewer()?.setPlanLevel(Number(event.target.value));
  refreshPlanHint();
});

const PLAN_HINTS = {
  select: 'เลือก: คลิกวัตถุเพื่อดูรายละเอียด · ลากพื้นที่ว่างเพื่อเลื่อนแปลน',
  vertex: 'แก้จุด/ปรับ Rectangle ของ Manual Edit',
  measure: 'คลิกจุดเริ่มต้น แล้วคลิกจุดปลายเพื่อวัดระยะ',
  walkable: 'พื้นที่เดิน', obstacle: 'สิ่งกีดขวาง',
  passage: 'ช่องเปิดในผนัง', exit: 'ทางออก/จุดเริ่มเดิน',
};
let planShapeKind = 'rect';
let planDraftVertices = 0;
let vertexHint = '';

function vertexHelp(edit, index = null) {
  if (!edit) return 'คลิก Manual Edit เพื่อเลือก · ลากพื้นที่ว่างเพื่อเลื่อนแปลน';
  const selected = index == null ? 'คลิกจุดสีน้ำเงินเพื่อเลือก/ลาก' : `จุดที่ ${index + 1} เลือกอยู่`;
  if ((edit.shape_type || 'polygon') === 'rectangle')
    return `${selected}เพื่อปรับขนาด Rectangle โดยยึดมุมตรงข้าม · หากต้องการเพิ่มมุม ให้แปลงเป็น Polygon ในรายการแก้ไข`;
  return `${selected} · Alt+คลิกบนขอบเพื่อเพิ่มจุด · Delete/Backspace ลบจุด (เหลืออย่างน้อย 3)`;
}

function planHintText(extra = '') {
  if (planTool === 'vertex') return `${PLAN_HINTS.vertex}: ${vertexHint || vertexHelp(null)}`;
  if (planTool === 'select' || planTool === 'measure') return PLAN_HINTS[planTool];
  const label = PLAN_HINTS[planTool] || planTool;
  const guidance = planShapeKind === 'poly'
    ? (planDraftVertices >= 3
      ? 'คลิกจุดแรก หรือ Enter/ดับเบิลคลิกเพื่อปิดรูป · Esc ยกเลิก'
      : `คลิกมุมรูปหลายเหลี่ยมทีละจุด (${planDraftVertices}/3 ขั้นต่ำ) · Enter เมื่อครบ 3 มุม · Esc ยกเลิก`)
    : (`คลิกมุมแรกและมุมตรงข้าม (2 คลิก) · Enter ใช้ขนาดที่ระบุ · Esc ยกเลิก`);
  return `${label}: ${guidance}${extra ? ' · ' + extra : ''}`;
}
function refreshPlanHint(extra = '') {
  document.getElementById('planHint').textContent = planHintText(extra);
}
function setPlanToolAndHint(next, { cancelPending = true } = {}) {
  if (cancelPending && pendingShape) {
    hideConfirm();
    setMessage('ยกเลิกรูปทรงที่รอยืนยันก่อนเปลี่ยนเครื่องมือ');
  }
  planTool = next || 'select';
  if (issueAreaDraft && planTool !== issueAreaDraft.tool) issueAreaDraft = null;
  planDraftVertices = 0;
  document.querySelectorAll('.plan-tool[data-tool]').forEach(b =>
    b.classList.toggle('active', b.dataset.tool === planTool));
  viewer()?.setPlanTool(planTool);
  if (planTool === 'vertex') {
    const state = viewer()?.vertexEditingState?.();
    vertexHint = vertexHelp(lastEdits.find(e => e.uid === state?.uid) || null);
  } else vertexHint = '';
  refreshPlanHint();
}
document.querySelectorAll('.plan-tool[data-tool]').forEach(button => {
  button.addEventListener('click', () => setPlanToolAndHint(button.dataset.tool));
});

window.addEventListener('plan-measure', event => {
  const { distance, final } = event.detail || {};
  document.getElementById('planHint').textContent = `ระยะ ${Number(distance).toFixed(2)} ม.${final ? '' : ' …'}`;
  if (final) setMessage(`วัดระยะบนแปลน: ${Number(distance).toFixed(3)} ม.`);
});

const EDIT_KIND_TH = { walkable: 'พื้นที่เดินเพิ่ม', obstacle: 'สิ่งกีดขวางเพิ่ม', passage: 'ทางผ่าน',
  exit: 'ทางออก', endpoint_bind: 'จุดเชื่อมปลายบันได', corridor_set: 'ช่วงเดินบนบันได',
  barrier_projection_clip: 'ตัดส่วนฉายราว' };
// F-19: what the last pedestrian-model run did with each edit
const EDIT_REVIEW_TH = {
  applied: 'ใช้แล้ว',
  rebound: 'ย้ายระดับ',
  no_effect: 'ไม่มีผล',
  skipped: 'ใช้ไม่ได้',
  pending: 'รอเตรียมใหม่',
  stale: 'หลักฐานเปลี่ยน',
  conflict: 'รายการขัดกัน',
};

// ---- drawing on the plan: preview -> confirm -> save, with undo/redo ----------
let pendingShape = null;
let issueAreaDraft = null;
const editHistory = { undo: [], redo: [] };

function startIssueAreaEdit(issue, gate) {
  const tool = issue.kind === 'barrier_projection_clip' ? 'obstacle' : 'walkable';
  setPlanToolAndHint(tool);
  issueAreaDraft = { issue, tool, generation: gate.generation, source: gate.source_sha256 };
  refreshPlanHint(tool === 'obstacle' ? 'วาดหน้ากากในพื้นที่ส่วนฉายสีส้ม'
    : 'วาดให้ทับพื้นที่ที่ต้องเชื่อม จากนั้นระบุหลักฐาน');
}

function updateUndoButtons() {
  document.getElementById('planUndoBtn').disabled = !editHistory.undo.length;
  document.getElementById('planRedoBtn').disabled = !editHistory.redo.length;
  saveHistory();
}

function resetPlanEditHistory() {
  editHistory.undo = [];
  editHistory.redo = [];
  issueAreaDraft = null;
  hideConfirm();
  updateUndoButtons();
}

// Undo/redo survive a reload (per browser). Edits live on the server, so the
// saved history is replayed against the current edit list first; if it no
// longer fits (project reset, edits changed in another tab) it is dropped.
function historyKey() {
  return projectId === 'default' ? 'ifcrelay.editHistory' : 'ifcrelay.editHistory.' + projectId;
}
const HISTORY_MAX = 50;

function saveHistory() {
  try {
    localStorage.setItem(historyKey(), JSON.stringify({
      undo: editHistory.undo.slice(-HISTORY_MAX), redo: editHistory.redo.slice(-HISTORY_MAX),
    }));
  } catch { /* storage blocked: history stays in memory */ }
}

function editShape(edit) {
  if (edit.kind === 'endpoint_bind') return { receiving_surface_id: edit.payload.receiving_surface_id };
  if (edit.kind === 'corridor_set') return { intervals_m: edit.payload.intervals_m };
  return {
    polygon: (edit.polygon || []).map(point => [...point]),
    shape_type: edit.shape_type || 'polygon',
  };
}

function sameEditShape(a, b) {
  return JSON.stringify(editShape(a)) === JSON.stringify(editShape(b));
}

function historyFits(saved, edits) {
  // Replay each history stack in reverse to verify both presence and geometry.
  // Missing, reused or externally modified records invalidate old local history.
  const valid = step => step && ['add', 'delete', 'update'].includes(step.type)
    && step.edit?.uid && (step.type !== 'update' || (step.before?.polygon && step.after?.polygon));
  const steps = [...saved.undo, ...saved.redo];
  if (!steps.every(valid)) return false;

  const liveByUid = new Map(edits.map(edit => [edit.uid, edit]));
  const liveById = new Map(edits.map(edit => [String(edit.id), edit]));
  for (const step of steps) {
    const historical = step.edit;
    const live = liveByUid.get(historical.uid);
    if (live) {
      // remapEdit synchronizes all active step pointers on every PATCH and
      // recreated UID. A different revision/shape now means another tab wrote
      // to the server: old Undo/Redo must be discarded on reload.
      if (String(live.id) !== String(historical.id)
          || Number(live.revision ?? 1) !== Number(historical.revision ?? 1)
          || live.current_source_sha256 !== historical.current_source_sha256
          || !sameEditShape(live, historical)) return false;
    } else if (liveById.has(String(historical.id))) {
      // Absent deleted UID + reused E1 ID must not resurrect stale history.
      return false;
    }
  }
  const simulate = (stack, undo) => {
    const present = new Map(edits.map(edit => [edit.uid, edit]));
    for (const step of [...stack].reverse()) {
      const id = step.edit.uid;
      const current = present.get(id);
      if (step.type === 'add') {
        if (undo ? !current : !!current) return false;
        if (undo) present.delete(id); else present.set(id, step.edit);
      } else if (step.type === 'delete') {
        if (undo ? !!current : !current) return false;
        if (undo) present.set(id, step.edit); else present.delete(id);
      } else {
        if (!current || !sameEditShape(current, undo ? step.after : step.before)) return false;
        present.set(id, { ...current, ...editShape(undo ? step.before : step.after) });
      }
    }
    return true;
  };
  return simulate(saved.undo, true) && simulate(saved.redo, false);
}

let historyRestored = false;
function restoreHistory(edits) {
  if (historyRestored) return;
  historyRestored = true;
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(historyKey()) || 'null'); } catch { saved = null; }
  const ok = saved && Array.isArray(saved.undo) && Array.isArray(saved.redo) && historyFits(saved, edits);
  editHistory.undo = ok ? saved.undo : [];
  editHistory.redo = ok ? saved.redo : [];
  updateUndoButtons();
}

// A recreated edit gets a new ID/UID and a geometry update gets a new revision.
// Keep every history reference in sync without rewriting each step's before/after
// polygon snapshots, which are necessary to replay older updates correctly.
function remapEdit(oldEdit, newEdit) {
  for (const step of [...editHistory.undo, ...editHistory.redo]) {
    if (step.edit?.uid === oldEdit.uid) step.edit = newEdit;
  }
}

let editTransactionBusy = false;

function editFailureMessage(error, action) {
  const status = Number(error?.status || 0);
  if (status === 409) {
    if (error.detail?.code) return `${action}ไม่สำเร็จ: ${error.message} (409)`;
    return `${action}ไม่สำเร็จ: ข้อมูลถูกแก้ไขจากที่อื่นหรือ UID/Revision เปลี่ยน · โหลดรายการใหม่ก่อนแก้ไข (409)`;
  }
  if (status === 404) return `${action}ไม่สำเร็จ: ไม่พบรายการแก้ไขแล้ว (404)`;
  if (status === 400 || status === 422) return `${action}ไม่สำเร็จ: รูปทรงหรือข้อมูลไม่ถูกต้อง · ${error.message} (${status})`;
  return `${action}ไม่สำเร็จ: ${error.message}`;
}

function segmentHitsPolygon(a, b, poly) {
  const inside = (pt) => {
    let c = false;
    for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
      const [xi, yi] = poly[i], [xj, yj] = poly[j];
      if ((yi > pt[1]) !== (yj > pt[1]) && pt[0] < ((xj - xi) * (pt[1] - yi)) / (yj - yi) + xi) c = !c;
    }
    return c;
  };
  if (inside(a) || inside(b)) return true;
  const cross = (p, q, r) => (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0]);
  for (let i = 0; i < poly.length; i += 1) {
    const c = poly[i], d = poly[(i + 1) % poly.length];
    if (cross(a, b, c) * cross(a, b, d) < 0 && cross(c, d, a) * cross(c, d, b) < 0) return true;
  }
  return false;
}

function shapeArea(poly) {
  let s = 0;
  for (let i = 0; i < poly.length; i += 1) {
    const [x1, y1] = poly[i], [x2, y2] = poly[(i + 1) % poly.length];
    s += x1 * y2 - x2 * y1;
  }
  return Math.abs(s) / 2;
}

function previewSummary(shape) {
  const area = shapeArea(shape.polygon);
  const label = EDIT_KIND_TH[shape.tool] || shape.tool;
  if (shape.tool === 'passage') {
    const walls = (currentSemantic?.walls || []).filter(w => Number(w.level_key) === Number(shape.level_key)
      && segmentHitsPolygon(w.start, w.end, shape.polygon)).length;
    const polys = (currentSemantic?.obstacles || []).filter(o => Number(o.level_key) === Number(shape.level_key)
      && o.type === 'IfcWall' && o.polygon && o.polygon.some((p, i, arr) => segmentHitsPolygon(p, arr[(i + 1) % arr.length], shape.polygon))).length;
    const n = walls + polys;
    return `${label} ${area.toFixed(2)} ตร.ม. · ตัดผนัง ${n} ชิ้น` + (n ? '' : ' (ไม่โดนผนังเลย)');
  }
  if (shape.tool === 'exit') {
    const floors = (currentSemantic?.areas || []).filter(a => Number(a.level_key) === Number(shape.level_key)
      && a.polygon && a.polygon.some((p, i, arr) => segmentHitsPolygon(p, arr[(i + 1) % arr.length], shape.polygon)
        || segmentHitsPolygon(shape.polygon[0], shape.polygon[0], a.polygon))).length;
    return `${label} ${area.toFixed(2)} ตร.ม. · ` + (floors ? 'ทับพื้นที่เดิน · ไม่เปลี่ยนรูปทรงโมเดล' : 'ไม่ทับพื้นที่เดินเลย');
  }
  return `${label} ${shape.polygon.length} มุม · ${area.toFixed(2)} ตร.ม.`;
}

async function saveEdit(shape, { record = true } = {}) {
  let body = { kind: shape.tool, level_key: shape.level_key, polygon: shape.polygon,
    ...(shape.shape_type ? { shape_type: shape.shape_type } : {}) };
  if (shape.restoreEngineering) {
    const previous = shape.restoreEngineering;
    if (!shape.historyStep.restoreRequest) {
      const gate = await api('/api/gate');
      if (gate.source_sha256 !== previous.current_source_sha256)
        throw new Error('ไฟล์ IFC เปลี่ยนแล้ว · เปิดรายการตรวจใหม่');
      const issue = gate.items.flatMap(item => item.targets || [])
        .find(target => target.id === previous.issue_id || (target.legacy_id === previous.issue_id
          && target.target_fingerprint === previous.target_fingerprint));
      const surface = issue?.surfaces?.find(item => item.id === previous.payload.receiving_surface_id);
      const binding = previous.kind === 'endpoint_bind' ? surface : issue;
      if (!binding?.editable || binding.target_fingerprint !== previous.target_fingerprint)
        throw new Error('หลักฐานของรายการตรวจเปลี่ยนแล้ว · เปิดรายการตรวจใหม่');
      const { actor, rationale, evidence_refs } = previous.confirmation;
      shape.historyStep.restoreRequest = issueRequest({ ...shape, endpointSurface: surface },
        { issue, generation: gate.generation, source: gate.source_sha256 }, { actor, rationale, evidence_refs });
    }
    body = shape.historyStep.restoreRequest;
  } else if (shape.engineeringRequest) {
    body = shape.engineeringRequest;
  }
  const result = await api('/api/edits', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  renderEdits(result.edits);
  if (!result.idempotent_replay || result.edit.review?.state === 'pending') {
    markSemanticStale();
    scheduleAutoPrepare({ force: !!body.schema_version });
  }
  if (record && !editHistory.undo.some(step => step.edit.uid === result.edit.uid)) {
    editHistory.undo.push({ type: 'add', edit: result.edit });
    editHistory.redo = [];
  }
  updateUndoButtons();
  return result.edit;
}

async function removeEdit(edit, { record = true } = {}) {
  if (!edit.uid) throw new Error('รายการนี้ไม่มี UID · โหลดข้อมูลล่าสุดก่อนลบ');
  const params = new URLSearchParams({
    expected_uid: edit.uid,
    expected_revision: String(edit.revision ?? 1),
  });
  if (edit.schema_version) params.set('expected_source_sha256', edit.current_source_sha256);
  for (const uid of confirmDependentEdits(edit)) params.append('expected_dependents', uid);
  let result;
  try {
    result = await api(`/api/edits/${encodeURIComponent(edit.id)}?${params}`, { method: 'DELETE' });
  } catch (error) {
    if (error.detail?.code === 'dependencies') await refreshEdits();
    throw error;
  }
  renderEdits(result.edits);
  markSemanticStale();
  scheduleAutoPrepare({ force: !!edit.schema_version });
  if (record) {
    editHistory.undo.push({ type: 'delete', edit });
    editHistory.redo = [];
  }
  updateUndoButtons();
}

const asShape = (edit, historyStep) => ({
  tool: edit.kind, level_key: edit.level_key,
  polygon: edit.polygon, shape_type: edit.shape_type || 'polygon',
  intervals_m: edit.payload?.intervals_m,
  ...(edit.schema_version ? { restoreEngineering: edit, historyStep } : {}),
});

function issueRequest(shape, draft, confirmation, requestId = crypto.randomUUID()) {
  const surface = shape.endpointSurface;
  const kind = surface ? 'endpoint_bind' : draft.issue.kind === 'isolated_zone' ? 'walkable' : draft.issue.kind;
  const payload = kind === 'endpoint_bind' ? { receiving_surface_id: surface.id }
    : kind === 'corridor_set' ? { intervals_m: shape.intervals_m }
      : { polygon: shape.polygon, shape_type: shape.shape_type };
  return { schema_version: 1, kind, request_id: requestId,
    issue_id: draft.issue.id, target_fingerprint: (surface || draft.issue).target_fingerprint,
    expected_generation: draft.generation, expected_source_sha256: draft.source, payload, confirmation };
}

function confirmDependentEdits(edit) {
  const current = lastEdits.find(item => item.uid === edit.uid) || edit;
  const dependents = current.dependent_edit_uids || [];
  if (dependents.length) {
    const names = dependents.map(uid => lastEdits.find(item => item.uid === uid)?.id || uid);
    if (!window.confirm(`การเปลี่ยนรายการนี้อาจทำให้รายการแก้ไขที่พึ่งพาอยู่ ${names.join(', ')} ต้องตรวจใหม่ · ดำเนินการต่อหรือไม่?`))
      throw new Error('ยกเลิกการเปลี่ยนรายการแก้ไข');
  }
  return dependents;
}

// Public internal helper for future B3/B4/B5 plan manipulation: one PATCH per
// committed geometry operation, exactly one undo transaction on real changes.
// Does NOT modify IFC / generated geometry and does not select/pick objects.
async function updateEditGeometry(edit, polygon, {
  shapeType = null, restoreRectangle = false, record = true,
} = {}) {
  if (!edit?.uid) throw new Error('รายการนี้ไม่มี UID · โหลดข้อมูลล่าสุดก่อนแก้ไข');
  const previousType = edit.shape_type || 'polygon';
  if (shapeType != null) {
    const forward = previousType === 'rectangle' && shapeType === 'polygon';
    const reverse = previousType === 'polygon' && shapeType === 'rectangle' && restoreRectangle;
    if (!forward && !reverse)
      throw new Error('เปลี่ยนชนิดรูปทรงได้เฉพาะการแปลง Rectangle → Polygon หรือ Undo กลับเป็น Rectangle');
  } else if (restoreRectangle) {
    throw new Error('การคืน Rectangle ต้องระบุ shapeType');
  }
  const body = {
    expected_uid: edit.uid,
    expected_revision: edit.revision ?? 1,
    polygon,
    ...(shapeType != null ? { shape_type: shapeType } : {}),
    ...(restoreRectangle ? { restore_rectangle: true } : {}),
  };
  if (edit.schema_version) {
    const gate = await api('/api/gate');
    if (gate.source_sha256 !== edit.current_source_sha256)
      throw new Error('ไฟล์ IFC เปลี่ยนแล้ว · เปิดรายการตรวจใหม่');
    if (record && !window.confirm('ยืนยันใช้เหตุผลและหลักฐานเดิมกับรูปทรงที่แก้ไขหรือไม่?'))
      return edit;
    const { actor, rationale, evidence_refs } = edit.confirmation;
    body.engineering_context = {
      expected_generation: gate.generation, expected_source_sha256: gate.source_sha256,
      target_fingerprint: edit.target_fingerprint, confirmation: { actor, rationale, evidence_refs },
    };
    if (!sameEditShape(edit, { ...edit, polygon, shape_type: shapeType || previousType }))
      body.expected_dependents = confirmDependentEdits(edit);
  }
  const result = await api(`/api/edits/${encodeURIComponent(edit.id)}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const changed = !sameEditShape(edit, result.edit);
  remapEdit(edit, result.edit);
  renderEdits(result.edits);
  if (changed) {
    markSemanticStale();
    scheduleAutoPrepare({ force: !!edit.schema_version });
    if (record) {
      editHistory.undo.push({
        type: 'update', edit: result.edit,
        before: editShape(edit), after: editShape(result.edit),
      });
      editHistory.redo = [];
    }
  }
  updateUndoButtons();
  return result.edit;
}

// B3 receives only a completed manual drag. Preview lives entirely in app3d;
// each successful release produces one optimistic PATCH and one B2 history step.
window.addEventListener('manual-edit-move', async event => {
  const { edit, polygon, operation = 'translate' } = event.detail || {};
  const action = operation === 'translate' ? 'ย้ายรูปทรง'
    : operation === 'resize-rectangle' ? 'ปรับขนาด Rectangle' : 'แก้จุดยอด';
  if (!edit?.uid || !Array.isArray(polygon) || editTransactionBusy) {
    viewer()?.completeManualMove();
    return;
  }
  const active = lastEdits.find(record => record.uid === edit.uid);
  if (!active || active.revision !== edit.revision
      || active.id !== edit.id || active.level_key !== edit.level_key) {
    viewer()?.completeManualMove();
    setMessage('ย้ายไม่สำเร็จ: รายการที่เลือกเปลี่ยนไปแล้ว · โหลดรายการล่าสุด');
    return;
  }
  editTransactionBusy = true;
  try {
    const result = await updateEditGeometry(edit, polygon);
    selectedManualEditUid = result.uid;
    window.dispatchEvent(new CustomEvent('manual-edit-selected', {
      detail: { edit: result, origin: 'manual', level_key: result.level_key },
    }));
    setMessage(`${action} ${result.id} แล้ว · Undo/Redo ได้ · ต้องเตรียมโมเดลคนเดินอีกครั้ง`);
  } catch (error) {
    setMessage(editFailureMessage(error, action));
    // External writers can change the edit while dragging. Revert the
    // optimistic preview, reload authoritative data and discard stale history.
    if (!edit.schema_version && [404, 409].includes(Number(error?.status))) {
      editHistory.undo = [];
      editHistory.redo = [];
      updateUndoButtons();
    }
    await refreshEdits();
  } finally {
    editTransactionBusy = false;
    viewer()?.completeManualMove();
    updateUndoButtons();
  }
});

async function undoEdit() {
  if (editTransactionBusy) return;
  const step = editHistory.undo.pop();
  if (!step) return;
  editTransactionBusy = true;
  try {
    if (step.type === 'add') {
      await removeEdit(step.edit, { record: false });
      editHistory.redo.push(step);
    } else if (step.type === 'delete') {
      const again = await saveEdit(asShape(step.edit, step), { record: false });
      remapEdit(step.edit, again);
      editHistory.redo.push({ type: 'delete', edit: again });
    } else if (step.type === 'update') {
      const again = await updateEditGeometry(step.edit, step.before.polygon, {
        shapeType: step.before.shape_type !== (step.edit.shape_type || 'polygon')
          ? step.before.shape_type : null,
        restoreRectangle: step.before.shape_type === 'rectangle'
          && step.after.shape_type === 'polygon', record: false,
      });
      editHistory.redo.push({ ...step, edit: again });
    } else {
      throw new Error('ไม่รู้จักชนิดขั้นตอน Undo');
    }
    setMessage('ย้อนการแก้ไขแล้ว · กด "เตรียมโมเดลคนเดิน" อีกครั้งเพื่อใช้ผล');
  } catch (error) {
    if (error.detail?.code === 'stale') delete step.restoreRequest;
    editHistory.undo.push(step); // Failed transactions never consume history.
    setMessage(editFailureMessage(error, 'ย้อนการแก้ไข'));
  } finally {
    editTransactionBusy = false;
    updateUndoButtons();
  }
}

async function redoEdit() {
  if (editTransactionBusy) return;
  const step = editHistory.redo.pop();
  if (!step) return;
  editTransactionBusy = true;
  try {
    if (step.type === 'add') {
      const again = await saveEdit(asShape(step.edit, step), { record: false });
      remapEdit(step.edit, again);
      editHistory.undo.push({ type: 'add', edit: again });
    } else if (step.type === 'delete') {
      await removeEdit(step.edit, { record: false });
      editHistory.undo.push({ type: 'delete', edit: step.edit });
    } else if (step.type === 'update') {
      const again = await updateEditGeometry(step.edit, step.after.polygon, {
        shapeType: step.after.shape_type !== (step.edit.shape_type || 'polygon')
          ? step.after.shape_type : null,
        record: false,
      });
      editHistory.undo.push({ ...step, edit: again });
    } else {
      throw new Error('ไม่รู้จักชนิดขั้นตอน Redo');
    }
    setMessage('ทำซ้ำแล้ว · กด "เตรียมโมเดลคนเดิน" อีกครั้งเพื่อใช้ผล');
  } catch (error) {
    if (error.detail?.code === 'stale') delete step.restoreRequest;
    editHistory.redo.push(step);
    setMessage(editFailureMessage(error, 'ทำซ้ำ'));
  } finally {
    editTransactionBusy = false;
    updateUndoButtons();
  }
}

function showConfirm(shape) {
  pendingShape = { ...shape,
    shape_type: shape.shape_type || (planShapeKind === 'poly' ? 'polygon' : 'rectangle') };
  if (shape.tool === issueAreaDraft?.tool && issueAreaDraft.issue.level_key === Number(shape.level_key)) {
    pendingShape.issueDraft = issueAreaDraft;
    pendingShape.requestId = crypto.randomUUID();
  }
  planDraftVertices = 0;
  renderPlanConfirm(previewSummary(pendingShape));
}

function showEndpointConfirm(issue, surface, gate) {
  setPlanToolAndHint('select');
  focusIdentity({ kind: 'zone', level: surface.level_key, x: issue.point[0], y: issue.point[1],
    radius: 1.3, edge: issue.edge, outline: surface.outline, approach: surface.approach_outline });
  pendingShape = { tool: 'endpoint_bind', endpointSurface: surface, requestId: crypto.randomUUID(),
    issueDraft: { issue, generation: gate.generation, source: gate.source_sha256 } };
  renderPlanConfirm(`${END_TH[issue.end]} → ${levelNameOf(surface.level_key)} · ${surface.effective_z.toFixed(3)} ม.`);
}

function showCorridorConfirm(issue, intervals, gate) {
  setPlanToolAndHint('select');
  focusGeometryIssue(issue, intervals);
  pendingShape = { tool: 'corridor_set', intervals_m: intervals, requestId: crypto.randomUUID(),
    issueDraft: { issue, generation: gate.generation, source: gate.source_sha256 } };
  renderPlanConfirm(`ช่วงเดิน ${intervals.map(([lo, hi]) => `${lo}–${hi}`).join(' · ')} ม.`);
}

function renderPlanConfirm(summary) {
  document.getElementById('planConfirmText').textContent = summary;
  document.getElementById('engineeringConfirmation').classList.toggle('hidden', !pendingShape.issueDraft);
  document.getElementById('planConfirm').classList.toggle('engineering', !!pendingShape.issueDraft);
  document.getElementById('engineeringError').textContent = '';
  delete document.getElementById('engineeringError').dataset.state;
  document.getElementById('planConfirm').classList.remove('hidden');
}

function hideConfirm() {
  if (pendingShape?.endpointSurface || pendingShape?.intervals_m) viewer()?.clearFocus();
  pendingShape = null;
  document.getElementById('planConfirm').classList.add('hidden');
}

window.addEventListener('plan-shape', event => showConfirm(event.detail || {}));

document.getElementById('planConfirmBtn').addEventListener('click', async () => {
  if (!pendingShape || editTransactionBusy) return;
  const shape = pendingShape;
  const errorText = document.getElementById('engineeringError');
  const button = document.getElementById('planConfirmBtn');
  if (shape.issueDraft) {
    const fields = ['engineeringActor', 'engineeringRationale', 'engineeringEvidence']
      .map(id => document.getElementById(id));
    const empty = fields.find(field => !field.value.trim());
    if (empty) {
      errorText.textContent = 'ระบุผู้ยืนยัน เหตุผล และหลักฐานอ้างอิง';
      empty.focus();
      return;
    }
    const [actor, rationale, evidence] = fields.map(field => field.value.trim());
    shape.engineeringRequest = issueRequest(shape, shape.issueDraft,
      { actor, rationale, evidence_refs: [evidence] }, shape.requestId);
  } else {
    hideConfirm();
    refreshPlanHint();
  }
  editTransactionBusy = true;
  button.disabled = true;
  try {
    const edit = await saveEdit(shape);
    hideConfirm();
    issueAreaDraft = null;
    document.getElementById('engineeringRationale').value = '';
    document.getElementById('engineeringEvidence').value = '';
    refreshPlanHint();
    setMessage(`บันทึก${EDIT_KIND_TH[shape.tool] || 'การแก้ไข'} ${edit.id} แล้ว · กด "เตรียมโมเดลคนเดิน" อีกครั้งเพื่อใช้ผล`);
  } catch (error) {
    const message = editFailureMessage(error, 'บันทึกการแก้ไข');
    if (shape.issueDraft) {
      errorText.textContent = message;
      const code = error.detail?.code;
      errorText.dataset.state = code || (error.status === 409 ? 'stale' : 'invalid');
    }
    setMessage(message);
  } finally {
    editTransactionBusy = false;
    button.disabled = false;
    updateUndoButtons();
  }
});
document.getElementById('planCancelBtn').addEventListener('click', () => {
  hideConfirm();
  issueAreaDraft = null;
  planDraftVertices = 0;
  refreshPlanHint();
});
document.getElementById('planUndoBtn').addEventListener('click', undoEdit);
document.getElementById('planRedoBtn').addEventListener('click', redoEdit);

document.querySelectorAll('.plan-shape').forEach(button => {
  button.addEventListener('click', () => {
    if (pendingShape) {
      hideConfirm();
      setMessage('ยกเลิกรูปทรงที่รอยืนยันก่อนเปลี่ยนชนิดรูปทรง');
    }
    planShapeKind = button.dataset.shape;
    planDraftVertices = 0;
    document.querySelectorAll('.plan-shape').forEach(b =>
      b.classList.toggle('active', b === button));
    viewer()?.setPlanShape(planShapeKind);
    refreshPlanHint();
  });
});

window.addEventListener('plan-draft', event => {
  const d = event.detail || {};
  const parts = [];
  if (d.shape === 'rect' && d.width != null) parts.push(`${d.width.toFixed(2)} × ${d.depth.toFixed(2)} ม.`);
  else if (d.segment != null) parts.push(`ด้านนี้ ${d.segment.toFixed(2)} ม.`);
  if (d.area != null) parts.push(`${d.area.toFixed(2)} ตร.ม.`);
  if (d.snap) parts.push({ vertex: 'จับมุม', edge: 'จับขอบ', ortho: 'แนวตั้ง/นอน' }[d.snap]);
  planDraftVertices = d.vertices || 0;
  refreshPlanHint(parts.join(' · '));
});

function planSizeFromInput() {
  const m = (document.getElementById('planSizeInput').value || '').trim().match(/^([\d.]+)\s*[x×*,]\s*([\d.]+)$/i);
  return m ? [Number(m[1]), Number(m[2])] : null;
}

document.getElementById('planSizeInput').addEventListener('keydown', event => {
  if (event.key !== 'Enter') return;
  const size = planSizeFromInput();
  if (!size) {
    setMessage('พิมพ์ขนาดเป็น กว้างxยาว เช่น 1.2x2');
  } else if (!viewer()?.planRectBySize(size[0], size[1])) {
    setMessage('คลิกมุมแรกบนแปลนก่อน (รูปสี่เหลี่ยม) แล้วพิมพ์ขนาด');
  }
  event.preventDefault();
});

window.addEventListener('keydown', event => {
  const v = viewer();
  if (!v?.isPlan?.()) return;
  if (event.target instanceof HTMLInputElement || event.target instanceof HTMLSelectElement) return;
  const key = event.key.toLowerCase();
  if ((event.ctrlKey || event.metaKey) && key === 'z') { event.preventDefault(); event.shiftKey ? redoEdit() : undoEdit(); return; }
  if ((event.ctrlKey || event.metaKey) && key === 'y') { event.preventDefault(); redoEdit(); return; }
  if (planTool === 'vertex' && ['Delete', 'Backspace'].includes(event.key)) {
    event.preventDefault();
    const result = v.removeSelectedVertex?.();
    if (result && !result.ok) setMessage(result.reason);
    return;
  }
  if (event.key === 'Escape') {
    event.preventDefault();
    v.planCancel();
    hideConfirm();
    setPlanToolAndHint('select', { cancelPending: false });
    setMessage('ยกเลิกการวาดแล้ว · กลับสู่เครื่องมือเลือก');
  }
  else if (event.key === 'Backspace') { event.preventDefault(); v.planUndoVertex(); }
  else if (event.key === 'Enter') {
    if (pendingShape) document.getElementById('planConfirmBtn').click();
    else v.planFinish();
  }
});

let lastEdits = [];
let selectedManualEditUid = null;

function focusManualEditFromList(edit) {
  if (!edit?.uid || !currentSemantic) return;
  if (edit.schema_version && edit.kind !== 'walkable') {
    const type = { endpoint_bind: 'endpoint', corridor_set: 'corridor', barrier_projection_clip: 'barrier' }[edit.kind];
    const issues = currentSemantic.ifc_semantic?.[`engineering_${type}_issues`] || [];
    const issue = issues.find(target => target.id === edit.issue_id);
    if (issue) inspectEngineeringIssue(issue);
    else focusIdentity({ kind: 'source', guid: edit.target.flight_global_id || edit.target.barrier_global_id });
    return;
  }
  const levels = planLevels();
  if (!levels.some(l => Number(l.key) === Number(edit.level_key))) {
    setMessage('ระดับนี้ยังไม่มีพื้นที่เดินจาก IFC · ต้องกำหนดชั้นที่แก้ไขได้ก่อน');
    return;
  }
  if (!viewer()?.isPlan()) document.getElementById('planModeBtn').click();
  const levelSelect = document.getElementById('planLevelSelect');
  if (String(levelSelect.value) !== String(edit.level_key)) {
    levelSelect.value = String(edit.level_key);
    levelSelect.dispatchEvent(new Event('change'));
  }
  setPlanToolAndHint('select');
  // setPlanLevel schedules a fit: queue focus after the view transition.
  requestAnimationFrame(() => requestAnimationFrame(() =>
    viewer()?.selectManualEdit(edit.uid, true)));
}
window.addEventListener('manual-edit-selected', event => {
  const edit = event.detail?.edit;
  if (!edit?.uid) return;
  selectedManualEditUid = edit.uid;
  document.querySelectorAll('#editsList .edit-row').forEach(row =>
    row.classList.toggle('selected', row.dataset.uid === edit.uid));
  if (planTool === 'vertex') {
    const state = viewer()?.vertexEditingState?.();
    vertexHint = vertexHelp(edit, state?.selectedVertexIndex);
    refreshPlanHint();
  }
});
window.addEventListener('plan-vertex-selection', event => {
  if (planTool !== 'vertex') return;
  const edit = event.detail?.edit;
  vertexHint = vertexHelp(edit, event.detail?.index);
  refreshPlanHint();
});
function renderEdits(edits) {
  const list = Array.isArray(edits) ? edits : [];
  lastEdits = list;
  viewer()?.setManualEdits(list.filter(edit => edit.polygon && (!edit.schema_version
    || (edit.kind === 'walkable' && edit.level_key != null && !['stale', 'conflict'].includes(edit.review?.state)))));
  renderEngineeringInspector();
  const section = document.getElementById('editsSection');
  const root = document.getElementById('editsList');
  if (!section || !root) return;
  section.classList.toggle('hidden', !list.length);
  root.innerHTML = '';
  const levelName = key => (currentSemantic?.levels || []).find(l => Number(l.key) === Number(key))?.name || `ระดับ ${key}`;
  for (const edit of list) {
    const row = document.createElement('div');
    row.className = 'edit-row';
    const review = edit.review || { state: 'pending', detail: '' };
    row.dataset.review = review.state;
    row.dataset.uid = edit.uid || '';
    if (edit.schema_version) {
      row.dataset.issueId = edit.issue_id;
      row.dataset.issueState = review.issue_state;
    }
    row.tabIndex = 0;
    row.setAttribute('role', 'button');
    row.setAttribute('aria-label', `เลือกและดูตำแหน่ง ${edit.id}`);
    row.classList.toggle('selected', edit.uid === selectedManualEditUid);
    row.addEventListener('click', event => {
      if (event.target.closest('button')) return;
      focusManualEditFromList(edit);
    });
    row.addEventListener('keydown', event => {
      if (event.target !== row || !['Enter', ' '].includes(event.key)) return;
      event.preventDefault();
      focusManualEditFromList(edit);
    });
    const shownLevel = review.state === 'rebound' && review.level_key != null
      ? `${levelName(edit.level_key)} → ${levelName(review.level_key)}` : levelName(edit.level_key);
    const size = edit.polygon ? shapeBoundsLabel(edit.polygon)
      : edit.kind === 'corridor_set' ? `${edit.payload.intervals_m.length} ช่วง` : END_TH[edit.target.end];
    row.innerHTML = `<span class="edit-kind">${escapeHtml(edit.id)} · ${escapeHtml(EDIT_KIND_TH[edit.kind] || edit.kind)}</span>` +
      `<span>${escapeHtml(shownLevel)} · ${escapeHtml(size)}</span>` +
      `<span class="edit-review edit-review-${escapeHtml(review.state)}" title="${escapeHtml(review.detail || '')}">` +
      `${escapeHtml(EDIT_REVIEW_TH[review.state] || review.state)}</span>`;
    if (edit.schema_version) {
      const provenance = document.createElement('span');
      provenance.className = 'edit-review-detail';
      provenance.textContent = `วิศวกร ${edit.confirmation.actor} · ${engineeringIssueStatus(edit)} · ${edit.confirmation.rationale}`;
      provenance.title = edit.confirmation.evidence_refs.join(', ');
      row.appendChild(provenance);
    }
    const del = document.createElement('button');
    del.type = 'button';
    del.textContent = 'ลบ';
    del.addEventListener('click', async () => {
      if (editTransactionBusy) return;
      editTransactionBusy = true;
      del.disabled = true;
      try {
        await removeEdit(edit);
        setMessage(`ลบ ${edit.id} แล้ว · กด "เตรียมโมเดลคนเดิน" อีกครั้งเพื่อใช้ผล (ย้อนได้)`);
      } catch (error) {
        setMessage(editFailureMessage(error, 'ลบ'));
      } finally {
        editTransactionBusy = false;
        del.disabled = false;
      }
    });
    row.appendChild(del);
    if ((edit.shape_type || 'polygon') === 'rectangle' && edit.kind !== 'barrier_projection_clip') {
      row.classList.add('has-convert');
      // B5 conversion is a deliberate two-click action, not a side-effect of
      // selecting or resizing a rectangle. No IFC data or UID is recreated.
      const convert = document.createElement('button');
      convert.type = 'button';
      convert.className = 'edit-convert-btn';
      convert.textContent = 'แปลง Polygon';
      convert.title = 'แปลง Rectangle เป็น Polygon เพื่อแก้มุมอิสระ · Undo คืน Rectangle ได้';
      row.insertBefore(convert, del);
      convert.addEventListener('click', () => {
        if (editTransactionBusy || row.querySelector('.edit-convert-confirm')) return;
        const actions = document.createElement('span');
        actions.className = 'edit-convert-confirm';
        actions.textContent = 'ยืนยันแปลง?';
        const yes = document.createElement('button');
        yes.type = 'button';
        yes.className = 'edit-confirm-convert';
        yes.textContent = 'ยืนยัน';
        const no = document.createElement('button');
        no.type = 'button';
        no.className = 'edit-cancel-convert';
        no.textContent = 'ยกเลิก';
        actions.append(yes, no);
        row.insertBefore(actions, del);
        convert.disabled = true;
        no.addEventListener('click', () => {
          actions.remove();
          convert.disabled = false;
        });
        yes.addEventListener('click', async () => {
          if (editTransactionBusy) return;
          const live = lastEdits.find(e => e.uid === edit.uid);
          if (!live || live.id !== edit.id || live.revision !== edit.revision
              || (live.shape_type || 'polygon') !== 'rectangle') {
            actions.remove();
            convert.disabled = false;
            setMessage('แปลงรูปทรงไม่ได้: ข้อมูลเปลี่ยนไปแล้ว · โหลดรายการล่าสุด');
            return;
          }
          editTransactionBusy = true;
          yes.disabled = true;
          no.disabled = true;
          try {
            const result = await updateEditGeometry(edit, edit.polygon, { shapeType: 'polygon' });
            selectedManualEditUid = result.uid;
            viewer()?.selectManualEdit(result.uid);
            setMessage(`แปลง ${result.id} เป็น Polygon แล้ว · Undo คืนเป็น Rectangle ได้ · ต้องเตรียมโมเดลคนเดินอีกครั้ง`);
            if (planTool === 'vertex') {
              vertexHint = vertexHelp(result);
              refreshPlanHint();
            }
          } catch (error) {
            setMessage(editFailureMessage(error, 'แปลงรูปทรง'));
            if (!edit.schema_version && [404, 409].includes(Number(error?.status))) {
              editHistory.undo = [];
              editHistory.redo = [];
              updateUndoButtons();
              await refreshEdits();
            }
            actions.remove();
            convert.disabled = false;
          } finally {
            editTransactionBusy = false;
            updateUndoButtons();
          }
        });
      });
    }
    if (review.detail && review.state !== 'applied') {
      const why = document.createElement('div');
      why.className = 'edit-review-detail';
      why.textContent = review.detail;
      row.appendChild(why);
    }
    root.appendChild(row);
  }
  const counts = {};
  for (const edit of list) counts[edit.review?.state || 'pending'] = (counts[edit.review?.state || 'pending'] || 0) + 1;
  const summary = document.getElementById('editsReview');
  if (summary) {
    const reviewStates = ['skipped', 'no_effect', 'rebound', 'pending', 'stale', 'conflict'];
    const needs = reviewStates.some(state => counts[state]);
    summary.textContent = needs
      ? 'ต้องตรวจ: ' + reviewStates
        .filter(k => counts[k]).map(k => `${EDIT_REVIEW_TH[k]} ${counts[k]}`).join(' · ')
      : `ใช้ครบทั้ง ${list.length} รายการ`;
    summary.classList.toggle('needs-review', needs);
  }
}

function shapeBoundsLabel(polygon) {
  const xs = polygon.map(point => point[0]);
  const ys = polygon.map(point => point[1]);
  return `${(Math.max(...xs)-Math.min(...xs)).toFixed(2)} × ${(Math.max(...ys)-Math.min(...ys)).toFixed(2)} ม.`;
}

async function refreshEdits() {
  try {
    const { edits } = await api('/api/edits');
    renderEdits(edits);
    restoreHistory(edits || []);
  } catch (error) {
    // optional panel
  }
}

document.getElementById('sourceModeBtn').addEventListener('click', () => {
  leavePlanIfActive();
  viewer()?.setMode('source');
  setViewerBadge('source');
  setActiveModeButton('sourceModeBtn');
  document.getElementById('stepPreview').classList.remove('done');
});

document.getElementById('simulationModeBtn').addEventListener('click', () => {
  restoreSemanticPreview();
  leavePlanIfActive();
  viewer()?.setMode('simulation');
  setViewerBadge('simulation');
  setActiveModeButton('simulationModeBtn');
  document.getElementById('stepPreview').classList.add('done');
  setMessage('โมเดลคนเดิน: แสดงพื้นที่เดิน สิ่งกีดขวาง และบันไดที่จะส่งเข้า Viswalk · ประตูเป็นช่องเปิด หน้าต่างไม่ใช่ทางเดิน');
});

document.getElementById('fitModelBtn').addEventListener('click', () => viewer()?.fitModel());
document.getElementById('fitSelectionBtn').addEventListener('click', () => viewer()?.fitSelection());
document.getElementById('isolateBtn').addEventListener('click', () => {
  if (!viewer()?.isolateSelected()) setMessage('เลือกวัตถุใน 3D ก่อนใช้ "แยกแสดง"');
});
document.getElementById('showAllBtn').addEventListener('click', () => viewer()?.showAll());
document.getElementById('wireframeBtn').addEventListener('click', event => {
  const enabled = viewer()?.toggleWireframe();
  event.currentTarget.textContent = enabled ? 'ผิวทึบ' : 'โครงลวด';
});

window.addEventListener('ifc-element-selected', event => {
  selectedElement = event.detail;
  document.getElementById('semanticSourceBox')?.classList.add('hidden');
  renderInspector(selectedElement);
});

const SEMANTIC_KIND_TH = {
  area: 'พื้นที่เดิน (Area)',
  wall: 'ผนัง (Obstacle)',
  column: 'เสา (Obstacle)',
  obstacle: 'สิ่งกีดขวาง (Obstacle)',
  vertical_connection: 'บันได / ทางลาด (Ramp)',
  stair_direction: 'บันได / ทางลาด (Ramp)',
  isolated_zone: 'พื้นที่ที่เดินไปไม่ถึง (ตรวจการเชื่อมต่อ)',
};
