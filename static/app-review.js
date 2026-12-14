// IFC Relay UI - Review queue: the before-build list, locating each item, the build confirmation.
// Classic script loaded after app.js (shared globals; order set in index.html).

// ---------------------------------------------------------------------------
// Review queue (UX-03): every check item opens to the objects or places it is
// about, and "ดูตำแหน่ง" takes the viewer there. Items without a location say so.
// ---------------------------------------------------------------------------
const GUID_RX = /^[0-9A-Za-z_$]{22}$/;
const ZONE_RX = /^L(-?\d+)@(-?[\d.]+),(-?[\d.]+)~([\d.]+)$/;
const END_TH = { start: 'ปลายล่าง', end: 'ปลายบน', bottom: 'ปลายล่าง', top: 'ปลายบน' };
const ITEMS_SHOWN = 60;
let activeEngineeringIssue = null;
function editForIssue(issue) {
  return lastEdits.find(edit => edit.issue_id === issue.id || (edit.issue_id === issue.legacy_id
    && edit.target_fingerprint === issue.target_fingerprint));
}

const ENDPOINT_REASON_TH = {
  height_mismatch: 'ระดับผิวไม่ตรงกับปลายบันได',
  approach_obstructed: 'มีสิ่งกีดขวางทางเข้าถึง',
  insufficient_selected_surface_contact: 'แนวสัมผัสผิวเดินไม่เพียงพอ',
  ambiguous_source_or_surface: 'ระบุชิ้นต้นทางหรือผิวเดินได้มากกว่าหนึ่ง',
  unverified_source_or_level: 'ยืนยันชิ้นต้นทางหรือระดับไม่ได้',
  incompatible_flight_levels: 'ระดับปลายทั้งสองขัดกับแนวลาดของบันได',
  no_clear_receiving_approach: 'ยืนยันทางเข้าถึงผิวเดินไม่ได้',
};

function renderEngineeringInspector() {
  const panel = document.getElementById('engineeringIssueInspector');
  const issue = activeEngineeringIssue;
  panel.classList.toggle('hidden', !issue);
  panel.replaceChildren();
  if (!issue) return;
  if (['corridor_set', 'barrier_projection_clip', 'railing_review'].includes(issue.kind)) {
    renderGeometryInspector(panel, issue);
    return;
  }
  const title = document.createElement('strong');
  const endpoint = issue.kind === 'stair_endpoint';
  title.textContent = endpoint ? END_TH[issue.end] : 'พื้นที่เดินที่ไปไม่ถึง';
  const details = document.createElement('p');
  const edit = editForIssue(issue);
  if (endpoint) {
    const flights = currentSemantic?.vertical_connections || [];
    const flight = flights.find(record => record.ifc_global_id === issue.guid);
    const support = flight?.endpoint_support?.[issue.end];
    const effective = support?.status === 'engineering_bound' ? support.surface_z : issue.effective_z;
    const offset = flight?.[`${issue.end}_z_offset`] ?? issue.offset;
    details.textContent = `ต้นทาง ${issue.source_z.toFixed(3)} ม. · ระดับใช้งาน ${effective.toFixed(3)} ม. · Offset ${offset.toFixed(3)} ม.`;
    const reason = document.createElement('p');
    reason.textContent = ENDPOINT_REASON_TH[issue.reason] || issue.reason;
    panel.append(title, details, reason);
  } else {
    details.textContent = `${levelNameOf(issue.level_key)} · ${issue.area_m2} ตร.ม.`;
    panel.append(title, details);
  }
  const sources = document.createElement('small');
  sources.textContent = endpoint ? issue.guid : (issue.target.source_global_ids || []).join(', ');
  if (sources.textContent) panel.append(sources);
  if (edit) {
    const applied = document.createElement('p');
    const status = edit.review?.state || 'pending';
    applied.textContent = `วิศวกร · ${EDIT_REVIEW_TH[status] || status} · ${engineeringIssueStatus(edit)}`;
    panel.append(applied);
  }
  if (endpoint) renderEndpointChoices(panel, issue, edit);
}

const RAIL_CLASS_TH = {
  physical_walking_band: 'ราวกีดขวางทางเดินจริง',
  exported_projection_only: 'ทับกันเฉพาะส่วนฉายส่งออก',
  possible_numerical_grid_contact: 'อาจสัมผัสจากการปัดพิกัด',
  no_positive_area_overlap: 'ไม่พบพื้นที่ทับกัน',
};

function focusGeometryIssue(issue, intervals = issue.effective_intervals_m) {
  const outlines = issue.kind === 'corridor_set' ? intervals.map(([lo, hi]) => {
    const point = (x, y) => issue.origin.map((v, axis) => v + x*issue.run[axis] + y*issue.cross[axis]);
    return [[point(0, lo), point(0, hi), point(issue.length_m, hi), point(issue.length_m, lo)], 'clear'];
  }) : [...issue.protected_outlines.map(polygon => [polygon, 'protected']),
    ...issue.excess_outlines.map(polygon => [polygon, 'excess'])];
  focusIdentity({ kind: 'zone', level: issue.level_key, x: issue.point[0], y: issue.point[1], radius: 1.5, outlines });
}

function geometryButton(text, action) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'gate-locate';
  button.textContent = text;
  button.addEventListener('click', action);
  return button;
}

function renderGeometryInspector(panel, issue) {
  const title = document.createElement('strong');
  title.textContent = EDIT_KIND_TH[issue.kind] || RAIL_CLASS_TH[issue.overlap_class] || 'ตรวจราว';
  const source = document.createElement('p');
  source.textContent = issue.guid;
  panel.append(title, source);
  if (issue.kind === 'railing_review') {
    const evidence = document.createElement('p');
    evidence.textContent = `พื้นที่ราวจริง ${(issue.source_overlap_m2 ?? 0).toFixed(3)} ตร.ม. · ส่วนฉาย ${(issue.export_overlap_m2 ?? 0).toFixed(3)} ตร.ม.`;
    panel.append(evidence, geometryButton('ดูราวต้นทางใน 3D', () => focusIdentity({ kind: 'source', guid: issue.guid })));
    const candidates = currentGate?.items.flatMap(item => item.targets || [])
      .filter(target => target.kind === 'barrier_projection_clip' && target.guid === issue.guid) || [];
    for (const clip of candidates) {
      panel.append(geometryButton(`ดูส่วนฉาย · ${levelNameOf(clip.level_key)}`, () => inspectEngineeringIssue(clip)));
    }
    return;
  }
  const saved = editForIssue(issue);
  const detail = document.createElement('p');
  detail.textContent = issue.kind === 'corridor_set'
    ? (issue.clear_intervals_m.length ? `ช่วงที่ตรวจแล้ว ${issue.clear_intervals_m.map(([a,b]) => `${a.toFixed(3)}–${b.toFixed(3)}`).join(' · ')} ม.`
      : 'ยังไม่มีช่วงที่ผ่านการตรวจปลายทั้งสองและสิ่งกีดขวาง')
    : `ส่วนฉายที่ตัดได้ ${issue.excess_area_m2.toFixed(3)} ตร.ม. · ราวต้นทางสีแดง`;
  panel.append(detail);
  if (issue.kind === 'corridor_set') {
    const automatic = document.createElement('p');
    automatic.textContent = `ช่วงอัตโนมัติ ${issue.automatic_intervals_m.map(([a,b]) => `${a.toFixed(3)}–${b.toFixed(3)}`).join(' · ')} ม.`;
    panel.append(automatic);
    if (issue.measured_widths_m?.length) {
      const widths = document.createElement('p');
      widths.textContent = `ความกว้างรูปทรง ${issue.measured_widths_m.map(width => width.toFixed(3)).join(' · ')} ม. · ต้องตรวจความจุแยกต่างหาก`;
      panel.append(widths);
    }
    if (issue.physical_sources?.length) {
      const blockers = document.createElement('p');
      blockers.textContent = `สิ่งกีดขวางจริง ${issue.physical_sources.map(source => source.source_id || source.kind).join(' · ')}`;
      panel.append(blockers);
    }
  }
  if (saved) {
    const result = document.createElement('p');
    result.textContent = `${EDIT_REVIEW_TH[saved.review.state] || saved.review.state} · ${engineeringIssueStatus(saved)}`;
    panel.append(result);
    return;
  }
  if (issue.kind === 'barrier_projection_clip') {
    const draw = geometryButton('วาดหน้ากากส่วนฉาย', () => {
      if (!currentGate) return;
      focusGeometryIssue(issue);
      startIssueAreaEdit(issue, currentGate);
    });
    draw.id = 'barrierDrawMaskBtn';
    draw.disabled = !currentGate || !issue.editable;
    panel.append(draw);
    return;
  }
  const label = document.createElement('label');
  label.textContent = 'ช่วงจากขอบล่างซ้ายของบันได (ม.) · เริ่ม,สิ้นสุด ต่อหนึ่งบรรทัด';
  const field = document.createElement('textarea');
  field.id = 'corridorIntervals';
  field.rows = 3;
  field.value = issue.effective_intervals_m.map(interval => interval.join(',')).join('\n');
  label.append(field);
  const error = document.createElement('p');
  error.setAttribute('role', 'alert');
  const preview = geometryButton('ดูตัวอย่างช่วงเดิน', () => {
    const intervals = field.value.trim().split(/\n+/).map(line => line.split(',').map(value => value.trim()));
    if (!intervals.every(row => row.length === 2 && row.every(v => v && Number.isFinite(Number(v))))) {
      error.textContent = 'ระบุจุดเริ่มและสิ้นสุดเป็นตัวเลข คั่นด้วยจุลภาค';
      return;
    }
    const proposed = intervals.map(row => row.map(Number));
    if (proposed.some(([lo, hi], i) => hi <= lo || (i && lo - proposed[i - 1][1] <= .2)
        || !issue.clear_intervals_m.some(([a, b]) => a <= lo && hi <= b))) {
      error.textContent = 'ช่วงต้องอยู่ในแนวที่ตรวจแล้ว เรียงลำดับและเว้นระยะมากกว่า 0.20 ม.';
      return;
    }
    error.textContent = '';
    if (currentGate) showCorridorConfirm(issue, proposed, currentGate);
  });
  field.addEventListener('input', () => { if (pendingShape?.intervals_m) hideConfirm(); });
  preview.id = 'corridorPreviewBtn';
  preview.disabled = field.disabled = !issue.editable || !currentGate;
  panel.append(label, error, preview);
}

function renderEndpointChoices(panel, issue, edit) {
  const source = document.createElement('button');
  source.type = 'button';
  source.className = 'gate-locate';
  source.textContent = 'ดูบันไดต้นทางใน 3D';
  source.addEventListener('click', () => {
    if (viewer()?.showSource(issue.guid, false)) {
      setViewerBadge('source');
      setActiveModeButton('sourceModeBtn');
    } else setMessage('ยังไม่ได้โหลดบันไดต้นทางใน 3D');
  });
  panel.append(source);
  if (edit) {
    const surface = issue.surfaces.find(item => item.id === edit.receiving_surface_id);
    if (surface) {
      const applied = document.createElement('p');
      applied.textContent = `${levelNameOf(surface.level_key)} · ผิวเดิน ${surface.surface_z.toFixed(3)} ม. · แนวสัมผัส ${surface.contact_m.toFixed(3)} ม.`;
      panel.append(applied);
    }
    return;
  }
  const label = document.createElement('label');
  label.textContent = 'ผิวเดินรับปลายบันได';
  const select = document.createElement('select');
  select.id = 'endpointReceivingSurface';
  select.append(new Option('เลือกผิวเดิน', ''));
  for (const surface of issue.surfaces) {
    const name = surface.dependency ? 'พื้นที่เดินที่วิศวกรยืนยัน' : surface.source_global_id;
    select.append(new Option(`${levelNameOf(surface.level_key)} · ${surface.surface_z.toFixed(3)} ม. · ${name}`, surface.id));
  }
  label.append(select);
  const evidence = document.createElement('p');
  evidence.id = 'endpointSurfaceEvidence';
  evidence.setAttribute('aria-live', 'polite');
  const preview = document.createElement('button');
  preview.type = 'button';
  preview.id = 'endpointPreviewBtn';
  preview.className = 'gate-locate';
  preview.textContent = 'ดูตัวอย่างจุดเชื่อม';
  preview.disabled = true;
  select.disabled = !issue.surfaces.length;
  const chosen = () => issue.surfaces.find(surface => surface.id === select.value);
  select.addEventListener('change', () => {
    const surface = chosen();
    if (pendingShape?.endpointSurface) hideConfirm();
    preview.disabled = !surface?.editable || !currentGate;
    evidence.textContent = surface
      ? `แนวสัมผัส ${surface.contact_m.toFixed(3)} ม. · Offset ที่เสนอ ${surface.offset.toFixed(3)} ม.` +
        (surface.reason ? ` · ${ENDPOINT_REASON_TH[surface.reason] || surface.reason}` : '')
      : '';
  });
  preview.addEventListener('click', () => {
    const surface = chosen();
    if (surface?.editable && currentGate) showEndpointConfirm(issue, surface, currentGate);
  });
  panel.append(label, evidence, preview);
}

function inspectEngineeringIssue(issue) {
  activeEngineeringIssue = issue;
  document.getElementById('emptyInspector').classList.add('hidden');
  document.getElementById('inspectorContent').classList.add('hidden');
  document.getElementById('selectedName').textContent = issue.kind === 'stair_endpoint' ? 'ตรวจปลายบันได' : 'ตรวจพื้นที่เดิน';
  document.getElementById('explorerSection').classList.remove('inspector-dismissed');
  renderEngineeringInspector();
  if (['corridor_set', 'barrier_projection_clip'].includes(issue.kind)) {
    focusGeometryIssue(issue);
    return;
  }
  if (issue.kind === 'railing_review') return;
  const visibleLevels = new Set(planLevels().map(level => Number(level.key)));
  const level = issue.kind === 'stair_endpoint' && !visibleLevels.has(issue.level_key)
    ? issue.surfaces.find(surface => visibleLevels.has(surface.level_key))?.level_key ?? issue.level_key
    : issue.level_key;
  focusIdentity({ kind: 'zone', level, x: issue.point[0], y: issue.point[1], edge: issue.edge,
    radius: issue.kind === 'stair_endpoint' ? 1.3 : Math.min(10, Math.max(2, Math.sqrt(issue.area_m2))) });
}

function clearEngineeringInspector() {
  activeEngineeringIssue = null;
  renderEngineeringInspector();
}

function engineeringIssueStatus(edit) {
  return { resolved: edit.kind === 'barrier_projection_clip' ? 'แก้ส่วนฉายแล้ว' : 'เชื่อมต่อแล้ว', open: 'ปัญหายังเปิดอยู่',
    unverified: 'ยังไม่ยืนยันการเชื่อมต่อ' }[edit.review?.issue_state || 'unverified'];
}
const ENGINE_ISSUE_TH = {
  obstacle_outside_walkable: 'สิ่งกีดขวางอยู่นอกพื้นที่เดิน',
  obstacle_overlap: 'สิ่งกีดขวางซ้อนกัน',
  level_without_walkable_area: 'ระดับที่ไม่มีพื้นที่เดิน',
  vertical_connection_not_on_start_area: 'ปลายล่างบันได/ทางลาดไม่แตะพื้นที่เดิน',
  vertical_connection_not_on_end_area: 'ปลายบนบันได/ทางลาดไม่แตะพื้นที่เดิน',
};

function levelNameOf(key) {
  return (currentSemantic?.levels || []).find(l => Number(l.key) === Number(key))?.name || `ระดับ ${key}`;
}

function describeIdentity(id) {
  const zone = String(id).match(ZONE_RX);
  if (zone) {
    const [, level, x, y, area] = zone;
    return { kind: 'zone', level: Number(level), x: Number(x), y: Number(y),
      radius: Math.min(Math.max(Math.sqrt(Number(area) / Math.PI), 1), 10),
      label: `${levelNameOf(level)} · ${Number(area).toFixed(1)} ตร.ม. ที่ (${Number(x).toFixed(1)}, ${Number(y).toFixed(1)})` };
  }
  if (/^E\d+$/.test(id)) {
    const edit = lastEdits.find(e => e.id === id);
    if (!edit) return { kind: 'none', label: `${id} (ลบไปแล้ว)` };
    if (edit.kind === 'endpoint_bind') return { kind: 'source', guid: edit.target.flight_global_id,
      label: `${id} · ${END_TH[edit.target.end]}` };
    const xs = edit.polygon.map(p => p[0]), ys = edit.polygon.map(p => p[1]);
    return { kind: 'zone', level: Number(edit.level_key),
      x: (Math.min(...xs) + Math.max(...xs)) / 2, y: (Math.min(...ys) + Math.max(...ys)) / 2,
      radius: Math.max(Math.max(...xs) - Math.min(...xs), Math.max(...ys) - Math.min(...ys), 1) / 2 + 0.5,
      label: `${id} · ${EDIT_KIND_TH[edit.kind] || edit.kind} · ${levelNameOf(edit.level_key)}` };
  }
  const [head, rest] = String(id).split(/[:@]/);
  if (GUID_RX.test(head)) {
    const suffix = rest ? (END_TH[rest] || (rest.startsWith('L') ? levelNameOf(rest.slice(1)) : rest)) : '';
    return { kind: 'source', guid: head, label: head + (suffix ? ` · ${suffix}` : '') };
  }
  return { kind: 'none', label: String(id) };
}

function focusIdentity(target) {
  const v = viewer();
  if (!v) return;
  if (target.kind === 'source') {
    if (!v.hasSource(target.guid)) {
      setMessage(`ยังไม่ได้โหลด ${target.guid} ใน 3D · เปิดชั้นหรือประเภทขององค์ประกอบนี้ในแผงซ้ายแล้วลองอีกครั้ง หรือค้นด้วย GlobalId ใน Viswalk`);
      return false;
    }
    document.getElementById('sourceModeBtn').click();
    v.showSource(target.guid);
    setMessage(`แสดง ${target.guid} ในโมเดลต้นฉบับ`);
    return true;
  }
  if (target.kind === 'zone') {
    if (!v.isPlan()) document.getElementById('planModeBtn').click();
    const select = document.getElementById('planLevelSelect');
    if (![...select.options].some(o => Number(o.value) === target.level)) {
      setMessage(`${levelNameOf(target.level)} ไม่มีพื้นที่เดินให้แสดงในแปลน`);
      return;
    }
    if (Number(select.value) !== target.level) {
      select.value = String(target.level);
      select.dispatchEvent(new Event('change'));
    }
    requestAnimationFrame(() => requestAnimationFrame(() => v.focusPlanPoint(
      target.x, target.y, target.radius, 9, {
        edge: target.edge, surfaceOutline: target.outline, approachOutline: target.approach, outlines: target.outlines,
      })));
    setMessage(`แปลน ${levelNameOf(target.level)}: วงสีส้มคือตำแหน่งที่ต้องตรวจ`);
  }
}

function showStairReview() {
  dock.select('checks');
  const row = document.querySelector('#gateList [data-item="stair_review_pending"]');
  if (!row) return;
  row.open = true;
  row.scrollIntoView({ block: 'nearest' });
  row.querySelector('summary').focus();
}

function renderGate(gate) {
  const section = document.getElementById('gateSection');
  const root = document.getElementById('gateList');
  if (!section || !root) return;
  section.classList.toggle('hidden', !gate);
  const open = new Set([...root.querySelectorAll('details[open]')].map(d => d.dataset.item));
  root.innerHTML = '';
  renderCorrectionImpact(gate?.correction_impact);
  if (!gate) return;
  if (activeEngineeringIssue?.kind === 'stair_endpoint') {
    const endpoints = currentSemantic?.ifc_semantic?.engineering_endpoint_issues || [];
    const fresh = endpoints.filter(issue => issue.id === activeEngineeringIssue.id);
    if (pendingShape?.endpointSurface && pendingShape.issueDraft.generation !== gate.generation) hideConfirm();
    if (fresh.length === 1) {
      const finding = gate.items.flatMap(item => item.targets || []).find(issue => issue.id === fresh[0].id);
      activeEngineeringIssue = finding || fresh[0];
    } else {
      clearEngineeringInspector();
      document.getElementById('emptyInspector').classList.remove('hidden');
    }
  } else {
    const currentIssue = activeEngineeringIssue && gate.items.flatMap(item => item.targets || [])
      .find(issue => issue.id === activeEngineeringIssue?.id
        || (issue.legacy_id === activeEngineeringIssue?.id && issue.target_fingerprint === activeEngineeringIssue.target_fingerprint));
    if (currentIssue) activeEngineeringIssue = currentIssue;
    else if (['corridor_set', 'barrier_projection_clip', 'railing_review'].includes(activeEngineeringIssue?.kind)) {
      clearEngineeringInspector();
      document.getElementById('emptyInspector').classList.remove('hidden');
    }
  }
  if (pendingShape?.issueDraft && pendingShape.issueDraft.generation !== gate.generation) hideConfirm();
  renderEngineeringInspector();
  const order = { block: 0, check: 1, info: 2 };
  for (const item of [...gate.items].sort((a, b) => order[a.policy] - order[b.policy])) {
    const row = document.createElement('details');
    row.className = `gate-row ${item.policy}`;
    row.dataset.item = item.id;
    row.open = open.has(item.id);
    const head = document.createElement('summary');
    head.className = 'gate-head';
    const chip = document.createElement('span');
    chip.className = `gate-chip ${item.policy}`;
    chip.textContent = { block: 'ต้องแก้', check: 'ตรวจใน Viswalk', info: 'ข้อมูล' }[item.policy];
    const title = document.createElement('strong');
    title.textContent = item.title;
    const count = document.createElement('span');
    count.className = 'gate-count';
    count.textContent = item.id === 'stair_review_pending' ? `${item.count} ชุด` : item.count;
    head.append(chip, title, count);
    const detail = document.createElement('small');
    detail.className = 'gate-detail';
    detail.textContent = item.detail;
    row.append(head, detail);
    if (item.id === 'stair_review_pending') {
      const go = document.createElement('button');
      go.type = 'button';
      go.className = 'gate-locate';
      go.textContent = 'ดูรายการบันได/ทางลาดที่รอตรวจ';
      go.addEventListener('click', showStairReview);
      row.appendChild(go);
    }
    // The object list is built on first open: big models have thousands.
    row.addEventListener('toggle', () => {
      if (!row.open || row.querySelector('.gate-items')) return;
      const list = document.createElement('ul');
      list.className = 'gate-items';
      const targets = item.targets || (item.identities || []).map(describeIdentity);
      for (const target of targets.slice(0, ITEMS_SHOWN)) {
        const li = document.createElement('li');
        const issue = ['isolated_zone', 'stair_endpoint', 'corridor_set', 'barrier_projection_clip', 'railing_review']
          .includes(target.kind) ? target : null;
        if (issue) {
          li.dataset.issueId = issue.id;
          li.classList.toggle('current', activeEngineeringIssue?.id === issue.id);
        }
        const label = document.createElement('span');
        label.className = target.kind === 'source' ? 'gate-item-label mono' : 'gate-item-label';
        label.textContent = issue?.kind === 'isolated_zone' ? `${levelNameOf(issue.level_key)} · ${issue.area_m2} ตร.ม.`
          : issue?.kind === 'stair_endpoint' ? `${END_TH[issue.end]} · ${issue.guid}`
          : [RAIL_CLASS_TH[target.overlap_class], target.label || target.guid].filter(Boolean).join(' · ');
        li.appendChild(label);
        if (target.kind !== 'none') {
          const go = document.createElement('button');
          go.type = 'button';
          go.className = 'gate-locate';
          go.textContent = target.kind === 'source' ? 'ดูในโมเดล' : 'ดูตำแหน่ง';
          go.addEventListener('click', () => {
            root.querySelectorAll('.gate-items li.current').forEach(n => n.classList.remove('current'));
            li.classList.add('current');
            if (issue) {
              if (issue.kind !== 'isolated_zone') dock.setOpen(false);
              inspectEngineeringIssue(issue);
            }
            else focusIdentity(target);
          });
          li.appendChild(go);
        }
        if (issue?.kind === 'isolated_zone' && issue.editable) {
          const correct = document.createElement('button');
          correct.type = 'button';
          correct.className = 'gate-locate engineering-correct';
          correct.textContent = 'เพิ่มพื้นที่เดิน';
          correct.disabled = !!editForIssue(issue);
          correct.addEventListener('click', () => {
            root.querySelectorAll('.gate-items li.current').forEach(el => el.classList.remove('current'));
            li.classList.add('current');
            dock.setOpen(false);
            inspectEngineeringIssue(issue);
            startIssueAreaEdit(issue, gate);
          });
          li.appendChild(correct);
        }
        list.appendChild(li);
      }
      const more = item.count - Math.min(targets.length, ITEMS_SHOWN);
      if (more > 0) {
        const li = document.createElement('li');
        li.className = 'gate-items-more';
        li.textContent = `และอีก ${more} รายการ · ครบทุกรายการใน checklist ที่ได้ตอนสร้างไฟล์`;
        list.appendChild(li);
      }
      if (!targets.length) {
        const li = document.createElement('li');
        li.className = 'gate-items-more';
        li.textContent = 'รายการนี้ไม่มีตำแหน่งในโมเดลให้ชี้';
        list.appendChild(li);
      }
      row.appendChild(list);
    });
    root.appendChild(row);
  }
  const summary = document.getElementById('gateSummary');
  summary.className = `gate-summary ${gate.passed ? 'ok' : 'warn'}`;
  summary.textContent = !gate.passed
    ? `สร้างไฟล์ไม่ได้ · Geometry Engine สร้างไฟล์จากโมเดลนี้ไม่ได้ (${gate.blocked.length} รายการ)`
    : !gateAllowsBuild(gate)
      ? 'ตรวจ Geometry เพื่อยืนยันความพร้อมสร้างไฟล์'
      : gate.to_check.length
      ? `สร้างไฟล์ได้ · มี ${gate.to_check.length} เรื่องที่ต้องตรวจ/แก้ใน Viswalk (บันทึกเป็น checklist ข้างไฟล์ .inpx)`
      : 'สร้างไฟล์ได้ · ยังต้องตรวจผลใน Viswalk ก่อนใช้งาน';
  buildViswalkBtn.disabled = !gateAllowsBuild(gate) || downloadSemanticTopBtn.disabled || validationBusy || buildBusy;
}

function renderCorrectionImpact(impact) {
  const panel = document.getElementById('correctionImpact');
  const content = document.getElementById('correctionImpactRows');
  panel.classList.toggle('hidden', !impact);
  content.replaceChildren();
  if (!impact) return;
  const scope = document.createElement('p');
  scope.textContent = impact.basis === 'engineering_edits_only' ? 'เทียบกับโมเดลคนเดินก่อนแก้ไข'
    : 'เทียบผลจากหลายการเปลี่ยนแปลงในรอบเดียวกัน';
  content.append(scope);
  const buckets = [
    ['รายการที่ตั้งใจแก้', impact.intended, row => `${row.id} · ${{
      resolved: 'แก้แล้ว', open: 'ยังเปิดอยู่', removed: 'ลบรายการแก้ไข', unverified: 'ยังยืนยันไม่ได้',
    }[row.issue_state]}${row.resolved_findings?.length
      ? ' · ' + row.resolved_findings.map(describeImpactFinding).join(' / ') : ''}`],
    ['ปัญหาอื่นที่หายไป', impact.additional_resolved, describeImpactFinding],
    ['ปัญหาใหม่', impact.introduced, describeImpactFinding],
    ['รายการแก้ไขที่ต้องตรวจซ้ำ', impact.invalidated_edits, row => `${row.id} · ${row.detail || row.state}`],
  ];
  for (const [label, rows, describe] of buckets) {
    if (!rows.length) continue;
    const heading = document.createElement('strong');
    heading.textContent = `${label} (${rows.length})`;
    const list = document.createElement('ul');
    for (const row of rows) {
      const item = document.createElement('li');
      item.textContent = describe(row);
      list.append(item);
    }
    content.append(heading, list);
  }
}

function describeImpactFinding(row) {
  return [RAIL_CLASS_TH[row.kind] || EDIT_KIND_TH[row.kind] || ENGINE_ISSUE_TH[row.kind] || row.kind,
    ...row.source_ids].filter(Boolean).join(' · ');
}

function renderValidation(result) {
  currentValidation = result;
  document.getElementById('buildSection').classList.remove('hidden');
  const counts = result.severity_counts || {};
  document.getElementById('buildErrors').textContent = counts.error ?? 0;
  document.getElementById('buildWarnings').textContent = counts.warning ?? 0;
  document.getElementById('buildInfo').textContent = counts.info ?? 0;
  document.getElementById('buildStatus').textContent = result.build_allowed ? 'ตรวจแล้ว · สร้างได้' : 'สร้างไม่ได้';

  const root = document.getElementById('buildIssueList');
  root.innerHTML = '';
  if (!(result.issues || []).length) {
    const item = document.createElement('div');
    item.className = 'build-issue info';
    item.textContent = 'ตรวจสอบผ่าน ไม่พบปัญหา';
    root.appendChild(item);
    return;
  }

  // Grouped by what the Engine found (UX-02): one row per kind with a count,
  // opening to the objects; raw technical text stays in each object line.
  const groups = new Map();
  for (const issue of result.issues || []) {
    const key = `${issue.severity || 'warning'}|${issue.type || 'issue'}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(issue);
  }
  const sevOrder = { error: 0, warning: 1, info: 2 };
  const ordered = [...groups.entries()].sort(([a, x], [b, y]) =>
    (sevOrder[a.split('|')[0]] ?? 3) - (sevOrder[b.split('|')[0]] ?? 3) || y.length - x.length);
  for (const [key, issues] of ordered) {
    const [severity, type] = key.split('|');
    const row = document.createElement('details');
    row.className = `issue-group ${severity}`;
    const head = document.createElement('summary');
    const sev = document.createElement('span');
    sev.className = `issue-sev ${severity}`;
    sev.textContent = { error: 'ข้อผิดพลาด', warning: 'คำเตือน', info: 'ข้อมูล' }[severity] || severity;
    const title = document.createElement('strong');
    title.textContent = ENGINE_ISSUE_TH[type] || type;
    const count = document.createElement('span');
    count.className = 'gate-count';
    count.textContent = issues.length;
    head.append(sev, title, count);
    row.appendChild(head);
    if (issues[0].rationale) {
      const why = document.createElement('small');
      why.className = 'gate-detail';
      why.textContent = issues[0].rationale;
      row.appendChild(why);
    }
    row.addEventListener('toggle', () => {
      if (!row.open || row.querySelector('.gate-items')) return;
      const list = document.createElement('ul');
      list.className = 'gate-items';
      for (const issue of issues.slice(0, ITEMS_SHOWN)) {
        const li = document.createElement('li');
        const label = document.createElement('span');
        label.className = 'gate-item-label';
        const names = issue.names ? issue.names.join(' ↔ ') : (issue.name || '');
        const where = issue.level_key != null ? levelNameOf(issue.level_key) : '';
        const extra = issue.overlap_area_m2 != null ? `ซ้อน ${issue.overlap_area_m2} ตร.ม.`
          : issue.outside_area_m2 != null ? `นอกพื้นที่เดิน ${issue.outside_area_m2} ตร.ม.` : '';
        label.textContent = [names, where, extra].filter(Boolean).join(' · ') || JSON.stringify(issue);
        li.appendChild(label);
        list.appendChild(li);
      }
      if (issues.length > ITEMS_SHOWN) {
        const li = document.createElement('li');
        li.className = 'gate-items-more';
        li.textContent = `และอีก ${issues.length - ITEMS_SHOWN} รายการ · ครบใน "รายงานการตรวจ"`;
        list.appendChild(li);
      }
      row.appendChild(list);
    });
    root.appendChild(row);
  }
}


function renderBuildResult(payload) {
  const result = payload.result || payload;
  currentBuild = result;
  document.getElementById('buildSection').classList.remove('hidden');
  if (payload.validation) renderValidation(payload.validation);
  document.getElementById('buildStatus').textContent = 'สำเร็จ';
  document.getElementById('buildDuration').textContent = result.duration_sec != null ? `${result.duration_sec}s` : '—';
  const path = document.getElementById('buildOutputPath');
  path.classList.remove('hidden');
  path.textContent = `ไฟล์ผลลัพธ์: ${result.output_path || result.output_filename || 'สร้างโมเดล Viswalk แล้ว'}`;
  setBuildOutputReady(true);
  document.getElementById('stepBuild').classList.add('done');
}

validateBtn.addEventListener('click', async () => {
  validateBtn.disabled = true;
  validateBtn.setAttribute('aria-busy', 'true');
  validationBusy = true;
  setMessage('กำลังตรวจโมเดลคนเดินด้วย Geometry Engine v0.3...');
  try {
    const result = await api('/api/validate', { method: 'POST' });
    renderValidation(result);
    refreshDiagnostics();
    const gate = await refreshGate();
    dock.select((result.severity_counts?.error || 0) ? 'build' : 'checks');
    const c = result.severity_counts || {};
    // "Engine passed" is not "model verified" (UX-01): say which one this is.
    setMessage((c.error || 0)
      ? `ตรวจ Geometry: Engine สร้างไฟล์จากโมเดลนี้ไม่ได้ (${c.error} ข้อผิดพลาด) · ดูแท็บผล Engine`
      : `ตรวจ Geometry: Engine สร้างไฟล์ได้` +
        (gate && gate.to_check?.length ? ` · ยังมี ${gate.to_check.length} เรื่องต้องตรวจใน Viswalk` : '') +
        ' · ยังไม่ใช่การรับรองโมเดล');
  } catch (error) {
    setMessage(`ตรวจ Geometry ไม่สำเร็จ: ${error.message}`);
  } finally {
    validationBusy = false;
    const semanticReady = !downloadSemanticTopBtn.disabled;
    validateBtn.disabled = !semanticReady;
    validateBtn.removeAttribute('aria-busy');
    buildViswalkBtn.disabled = !semanticReady || !gateAllowsBuild(currentGate) || buildBusy;
  }
});

function confirmBuild(checks) {
  // Resolves true to build, false to go back to the list. Native <dialog>:
  // focus is trapped while open and Esc closes it.
  const dialog = document.getElementById('buildConfirm');
  document.getElementById('buildConfirmLead').textContent =
    `Geometry Engine สร้างไฟล์ได้ · มี ${checks.length} เรื่องที่ต้องตรวจหรือแก้ใน Viswalk หลังสร้างไฟล์`;
  const list = document.getElementById('buildConfirmList');
  list.innerHTML = '';
  // Keep unresolved unit decisions visible even when other checks fill the dialog.
  const stairChecks = new Set(['stair_review_pending', 'missing_vertical_connection']);
  const shown = [...checks.filter(i => stairChecks.has(i.id)),
    ...checks.filter(i => !stairChecks.has(i.id))].slice(0, 6);
  for (const item of shown) {
    const li = document.createElement('li');
    const pending = item.id === 'stair_review_pending';
    const title = document.createElement(pending ? 'button' : 'span');
    title.textContent = item.title;
    if (pending) {
      title.type = 'button';
      title.className = 'gate-locate';
      title.textContent += ' · ดูรายการ';
      title.addEventListener('click', () => dialog.close('stairs'));
    }
    const count = document.createElement('strong');
    count.textContent = pending ? `${item.count} ชุด` : item.count;
    li.append(title, count);
    list.appendChild(li);
  }
  if (checks.length > shown.length) {
    const li = document.createElement('li');
    li.textContent = `และอีก ${checks.length - shown.length} เรื่อง (ดูในแท็บ "รายการตรวจ")`;
    list.appendChild(li);
  }
  return new Promise(resolve => {
    dialog.addEventListener('close', () => {
      resolve(dialog.returnValue === 'build');
      if (dialog.returnValue === 'stairs') requestAnimationFrame(showStairReview);
    }, { once: true });
    dialog.returnValue = '';
    dialog.showModal();
    document.getElementById('buildConfirmGo').focus();
  });
}
