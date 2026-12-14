// Build feedback shared by the Web UI and the Desktop bridge.
const diagnosticsRoute = '/api/build/diagnostics';
const diagnosticsPanel = document.getElementById('viswalkDiagnostics');
const diagnosticFiles = document.getElementById('diagnosticFiles');
const diagnosticPick = document.getElementById('diagnosticPick');
const diagnosticStatus = document.getElementById('diagnosticStatus');
const diagnosticReport = document.getElementById('diagnosticReport');
let diagnosticsView = null;
let diagnosticsKey = '';
let diagnosticsRequest = 0;
let diagnosticBusy = false;
let diagnosticPickerState = null;
let diagnosticFocus = null;

function clearDiagnosticFocus() {
  if (diagnosticFocus?.issue && diagnosticFocus.issue === activeEngineeringIssue?.id) {
    clearEngineeringInspector();
    viewer()?.clearFocus();
    document.getElementById('emptyInspector').classList.remove('hidden');
  }
  if (diagnosticFocus?.guid === document.getElementById('selectedGuid').textContent &&
      !document.getElementById('inspectorContent').classList.contains('hidden')) {
    viewer()?.selectByGuid(null);
    document.getElementById('inspectorContent').classList.add('hidden');
    document.getElementById('emptyInspector').classList.remove('hidden');
  }
  diagnosticFocus = null;
}

function clearDiagnostics() {
  diagnosticsRequest++;
  clearDiagnosticFocus();
  diagnosticsView = null;
  diagnosticsKey = '';
  diagnosticReport.replaceChildren();
  diagnosticsPanel.classList.add('hidden');
}

function matchingDiagnosticIssue(guid, end) {
  if (!guid || !end || !currentGate || currentGate.generation !== diagnosticsView?.generation) return null;
  const matches = currentGate.items.flatMap(item => item.targets || []).filter(issue =>
    issue.kind === 'stair_endpoint' && issue.guid === guid && issue.end === end);
  return matches.length === 1 ? matches[0] : null;
}

function diagnosticActions(row, guid, end, token) {
  if (!guid) return;
  row.append(geometryButton('ดูต้นทางใน 3D', async () => {
    const current = await refreshDiagnostics();
    if (current?.import_token === token && focusIdentity({ kind: 'source', guid })) {
      diagnosticFocus = { guid };
    }
  }));
  if (matchingDiagnosticIssue(guid, end)) {
    row.append(geometryButton('ตรวจใน Workbench (2D)', async () => {
      const current = await refreshDiagnostics();
      if (current?.import_token !== token) return;
      await refreshGate();
      const issue = matchingDiagnosticIssue(guid, end);
      if (!issue || diagnosticsView?.import_token !== token) return;
      dock.setOpen(false);
      inspectEngineeringIssue(issue);
      diagnosticFocus = { issue: issue.id };
    }));
  }
}

function diagnosticList(title, rows, renderRow) {
  const group = document.createElement('details');
  group.className = 'issue-group';
  const summary = document.createElement('summary');
  summary.textContent = `${title} · ${rows.length}`;
  const list = document.createElement('ul');
  list.className = 'gate-items';
  let offset = 0;
  const more = geometryButton('แสดงเพิ่ม', () => {
    for (const row of rows.slice(offset, offset + 50)) list.append(renderRow(row));
    offset += 50;
    more.hidden = offset >= rows.length;
  });
  group.append(summary, list, more);
  group.addEventListener('toggle', () => more.click(), { once: true });
  return group;
}

function renderDiagnostics(view) {
  const oldToken = diagnosticsView?.import_token;
  diagnosticsView = view;
  const { qualification: q, report, report_state: state, import_token: token } = view;
  const key = JSON.stringify([view.generation, token, state, view.unavailable_reason, q, currentGate?.generation]);
  if (key === diagnosticsKey) return;
  diagnosticsKey = key;
  if (token !== oldToken || state !== 'current') clearDiagnosticFocus();
  diagnosticsPanel.classList.toggle('hidden', !token && !view.unavailable_reason && state === 'none' && q.q1 === 'unassessed');
  document.getElementById('diagnosticImport').classList.toggle('hidden', !token);
  document.getElementById('diagnosticNetwork').textContent = view.network || '';
  diagnosticPick.disabled = diagnosticBusy || !token;
  const stage = value => ({ passed: 'ผ่าน', failed: 'ไม่ผ่าน', unassessed: 'ยังไม่ได้ประเมิน' })[value];
  document.getElementById('diagnosticQualification').textContent =
    `Q1 ตรวจ Geometry · ${stage(q.q1)} | Q2 เปิดไฟล์ร่าง · ${stage(q.q2)} | ` +
    `Q3 เริ่มจำลอง · ${stage(q.q3)} | Q4 การเดินถึงเป้าหมาย · ${stage(q.q4)}`;
  const evidence = q.q2_evidence;
  const check = value => stage(value === true ? 'passed' : value === false ? 'failed' : 'unassessed');
  document.getElementById('diagnosticBuildEvidence').textContent = evidence.draft_saved
    ? `บันทึกไฟล์ร่างแล้ว · โครงสร้างไฟล์ ${check(evidence.saved_topology)} · อ่านกลับ ${check(evidence.adapter_readback)} · ยังไม่มีหลักฐานการเปิดหน้าต่าง Viswalk`
    : (view.unavailable_reason || '');
  if (!diagnosticBusy) diagnosticStatus.textContent = state === 'historical'
    ? 'รายงานก่อนหน้าเป็นประวัติของไฟล์ร่างเดิม' : '';
  diagnosticReport.replaceChildren();
  if (!report) return;

  const observation = { unknown: 'ไม่ทราบ', not_run: 'ยังไม่ได้รัน', failed: 'ไม่สำเร็จ', passed: 'สำเร็จ' };
  const note = document.createElement('p');
  note.textContent = `ผู้ปฏิบัติงานรายงานการเริ่มจำลอง · ${observation[view.operator_observation]} (ข้อมูลจากผู้ปฏิบัติงาน)`;
  const totals = document.createElement('p');
  totals.textContent = report.findings.length
    ? Object.entries(report.finding_counts).map(([severity, count]) => `${severity} ${count}`).join(' · ')
    : 'ไม่พบรายการในไฟล์ที่เลือก · ยังไม่ได้ประเมินผลการเริ่มจำลอง';
  diagnosticReport.append(note, totals);

  const endpoints = report.missing_ground.source_endpoints;
  const unmapped = report.missing_ground.unmapped_finding_indices.length;
  if (unmapped) {
    const detail = document.createElement('p');
    detail.textContent = `ปลายบันไดที่ระบุต้นทางไม่ได้ · ${unmapped} รายการ`;
    diagnosticReport.append(detail);
  }
  if (endpoints.length) diagnosticReport.append(diagnosticList('กลุ่มปลายบันไดที่ไม่มีพื้นที่รองรับ', endpoints, endpoint => {
    const row = document.createElement('li');
    row.textContent = `${endpoint.source_global_id} · ${END_TH[endpoint.end]} · ` +
      `Vissim ${endpoint.stair_keys.join(', ')} · ${endpoint.finding_indices.length} รายการ`;
    diagnosticActions(row, endpoint.source_global_id, endpoint.end, token);
    return row;
  }));
  if (report.findings.length) diagnosticReport.append(diagnosticList('รายการจาก Viswalk', report.findings, finding => {
    const row = document.createElement('li');
    const message = document.createElement('div');
    message.textContent = `${finding.severity} · ${finding.file}:${finding.line} · ${finding.message}`;
    row.append(message);
    for (const [role, object] of Object.entries(finding.objects || {})) {
      const mapping = document.createElement('div');
      const ref = object.source_global_id || object.manual_edit_id || 'ไม่พบต้นทาง';
      mapping.textContent = `${role} ${object.key} · ${ref}`;
      row.append(mapping);
      diagnosticActions(mapping, object.source_global_id, role === 'stair' ? finding.end || finding.pair?.end : null, token);
    }
    return row;
  }));
}

async function refreshDiagnostics() {
  const request = ++diagnosticsRequest;
  try {
    const view = await api(diagnosticsRoute, { cache: 'no-store' });
    if (request === diagnosticsRequest) {
      renderDiagnostics(view);
      return view;
    }
  } catch {
    if (request === diagnosticsRequest) clearDiagnostics();
  }
}

async function submitDiagnosticLogs(selection, files) {
  diagnosticBusy = diagnosticPick.disabled = true;
  diagnosticStatus.textContent = 'กำลังตรวจไฟล์ .err…';
  let message = '';
  try {
    const [token, encoding, observation] = selection;
    const body = new FormData();
    body.set('token', token);
    body.set('encoding', encoding);
    body.set('observed_initialization', observation);
    for (const file of files) body.append('logs', file);
    const options = { method: 'POST', body, viswalkSelection: selection };
    const result = await api(diagnosticsRoute, options);
    if (result) message = 'บันทึกรายงาน Viswalk แล้ว';
  } catch (error) {
    message = error.message;
  } finally {
    await refreshDiagnostics();
    diagnosticBusy = false;
    diagnosticPick.disabled = !diagnosticsView?.import_token;
    diagnosticStatus.textContent = message || (diagnosticsView?.report_state === 'historical'
      ? 'รายงานก่อนหน้าเป็นประวัติของไฟล์ร่างเดิม' : '');
  }
}

diagnosticPick.addEventListener('click', () => {
  if (diagnosticBusy || !diagnosticsView?.import_token) return;
  diagnosticPickerState = [diagnosticsView.import_token, document.getElementById('diagnosticEncoding').value,
    document.getElementById('diagnosticObservation').value];
  if (desktopMode) submitDiagnosticLogs(diagnosticPickerState, []);
  else diagnosticFiles.click();
});
diagnosticFiles.addEventListener('change', () => {
  const files = [...diagnosticFiles.files];
  diagnosticFiles.value = '';
  if (files.length && diagnosticPickerState) submitDiagnosticLogs(diagnosticPickerState, files);
});
document.querySelector('.dock-tab[data-tab="build"]').addEventListener('click', refreshDiagnostics);
window.addEventListener('focus', refreshDiagnostics);
