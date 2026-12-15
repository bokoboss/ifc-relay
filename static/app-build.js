// IFC Relay UI - Build: live progress, results and downloads, Vissim release choice, restoring state on start.
// Classic script loaded after app.js (shared globals; order set in index.html).

// ---------------------------------------------------------------------------
// Live build progress: the build request blocks until Vissim has saved the
// file, so the panel polls /api/build/progress while it runs.
// ---------------------------------------------------------------------------
const jobPanel = (() => {
  const panel = document.getElementById('jobPanel');
  const stagesEl = document.getElementById('jobStages');
  let timer = null;
  const clock = sec => `${Math.floor(sec / 60)}:${String(Math.floor(sec % 60)).padStart(2, '0')}`;

  function render(p) {
    const stages = p.stages || [];
    if (stagesEl.childElementCount !== stages.length) {
      stagesEl.innerHTML = '';
      for (const [, label] of stages) {
        const li = document.createElement('li');
        li.textContent = label;
        stagesEl.appendChild(li);
      }
    }
    const idx = p.stage_index ?? 0;
    [...stagesEl.children].forEach((li, i) => {
      li.className = i < idx || p.result === 'success' ? 'done' : i === idx ? (p.result === 'failed' ? 'failed' : 'current') : '';
    });
    document.getElementById('jobElapsed').textContent = clock(p.elapsed_sec || 0);
    const counted = p.total ? ` ${p.done}/${p.total}` : '';
    const stageFrac = p.total ? Math.min(p.done / p.total, 1) : 0.5;
    const pct = p.result === 'success' ? 100 : Math.round(((idx + stageFrac) / Math.max(stages.length, 1)) * 100);
    document.getElementById('jobBar').style.width = `${pct}%`;
    const label = stages[idx]?.[1] || '';
    document.getElementById('jobDetail').textContent = p.result === 'failed'
      ? 'สร้างไฟล์ไม่สำเร็จ · ดูรายละเอียดในแถบสถานะด้านบน'
      : p.result === 'success'
        ? `เสร็จแล้ว · ใช้เวลา ${clock(p.elapsed_sec || 0)}`
        : `${label}${counted}${p.prog_id ? ` · ${p.prog_id}` : ''}${p.fallback ? ' · เปลี่ยนไปใช้ Vissim รุ่นถัดไป' : ''}`;
    document.getElementById('jobTitle').textContent = p.result === 'success' ? 'สร้างไฟล์ Viswalk แล้ว'
      : p.result === 'failed' ? 'สร้างไฟล์ไม่สำเร็จ' : 'กำลังสร้างไฟล์ Viswalk';
    panel.dataset.state = p.result || 'running';
  }

  async function poll() {
    try { render(await api('/api/build/progress')); } catch { /* keep the last view */ }
  }

  return {
    start() {
      panel.classList.remove('hidden');
      panel.dataset.state = 'running';
      render({ stages: [], stage_index: 0, elapsed_sec: 0 });
      clearInterval(timer);
      poll();
      timer = setInterval(poll, 700);
    },
    async stop() {
      clearInterval(timer);
      await poll();
      setTimeout(() => panel.classList.add('hidden'), panel.dataset.state === 'success' ? 4000 : 8000);
    },
  };
})();

buildViswalkBtn.addEventListener('click', async () => {
  if (buildBusy || validationBusy || buildViswalkBtn.disabled || document.getElementById('buildConfirm').open) return;
  buildBusy = true;
  buildViswalkBtn.disabled = true;
  buildViswalkBtn.setAttribute('aria-busy', 'true');
  validateBtn.disabled = true;
  let started = false;
  try {
    const gate = await refreshGate({ keepOnTransientError: true });
    if (downloadSemanticTopBtn.disabled || !gateAllowsBuild(gate)) {
      dock.select('checks');
      setMessage('ยังสร้างไฟล์ไม่ได้ · เตรียมโมเดลคนเดินและตรวจ Geometry ให้ตรงกับการเลือกล่าสุด');
      return;
    }
    const checks = gate.items.filter(i => i.policy === 'check');
    if (checks.length) {
      // A modal blocks clicks itself; keep the controls visually and immediately ready on Cancel.
      buildViswalkBtn.disabled = false;
      buildViswalkBtn.removeAttribute('aria-busy');
      validateBtn.disabled = false;
      if (!(await confirmBuild(checks))) {
        dock.select('checks');
        return;
      }
      buildViswalkBtn.disabled = true;
      buildViswalkBtn.setAttribute('aria-busy', 'true');
      validateBtn.disabled = true;
    }
    started = true;
    clearDiagnostics();
    setBuildOutputReady(false);
    document.getElementById('buildSection').classList.remove('hidden');
    document.getElementById('buildStatus').textContent = 'กำลังสร้าง...';
    document.getElementById('buildDuration').textContent = '—';
    setMessage('กำลังสร้างไฟล์ Viswalk · Vissim อาจเปิดขึ้นชั่วครู่ แล้วโปรแกรมจะบันทึกและปิดให้เอง');
    jobPanel.start();
    const result = await api('/api/build-vissim', { method: 'POST' });
    renderBuildResult(result);
    dock.select('build');
    setMessage(`สร้างไฟล์ Viswalk สำเร็จ: ${result.result?.output_filename || 'ไฟล์ .inpx'} · เปิดตรวจผลใน Vissim ก่อนใช้งาน`);
  } catch (error) {
    if (started) {
      document.getElementById('buildStatus').textContent = 'ไม่สำเร็จ';
      setMessage(`สร้างไฟล์ Viswalk ไม่สำเร็จ: ${error.message}`);
    } else {
      dock.select('checks');
      setMessage(`ตรวจความพร้อมก่อนสร้างไฟล์ไม่สำเร็จ: ${error.message} · ลองอีกครั้ง`);
    }
  } finally {
    if (started) jobPanel.stop();
    buildViswalkBtn.removeAttribute('aria-busy');
    buildBusy = false;
    const semanticReady = !downloadSemanticTopBtn.disabled;
    validateBtn.disabled = !semanticReady;
    buildViswalkBtn.disabled = !semanticReady || !gateAllowsBuild(currentGate);
  }
});

downloadInpxTopBtn.addEventListener('click', () => startDownload('/api/build/latest/download'));
downloadInpxBtn.addEventListener('click', () => startDownload('/api/build/latest/download'));
downloadBuildReportBtn.addEventListener('click', () => startDownload('/api/build/latest/report'));
downloadValidationBtn.addEventListener('click', () => startDownload('/api/build/latest/validation'));
downloadBuildLogBtn.addEventListener('click', () => startDownload('/api/build/latest/log'));
document.getElementById('downloadManifestBtn').addEventListener('click', () => startDownload('manifest'));
document.getElementById('downloadChecklistBtn').addEventListener('click', () => startDownload('checklist'));
openBuildFolderBtn.addEventListener('click', async () => {
  openBuildFolderBtn.disabled = true;
  try {
    const result = await api('/api/build/latest/open-folder', { method: 'POST' });
    setMessage(`เปิดโฟลเดอร์ผลลัพธ์แล้ว: ${result.folder}`);
  } catch (error) {
    setMessage(`เปิดโฟลเดอร์ผลลัพธ์ไม่สำเร็จ: ${error.message}`);
  } finally {
    openBuildFolderBtn.disabled = false;
  }
});

// Which installed Vissim builds the file (engine menu). "อัตโนมัติ" = newest,
// falling back to the next release if that one will not start.
function vissimQualificationText(reference) {
  if (reference?.draft_export === 'qualified') {
    return `A6: ${reference.release} ${reference.service_pack} ส่งออกได้ ${reference.draft_models} โมเดล เริ่มจำลองได้ ${reference.initialized_models} โมเดล คนเดินถึงปลายทาง ${reference.ambulatory_routes} เส้นทางในสำเนาทดสอบ (ไม่ทราบ SP ที่ติดตั้ง)`;
  }
  if (reference?.com_startup === 'failed') {
    return `A6: ${reference.release} ${reference.service_pack} เปิด COM ไม่สำเร็จ (ไม่ทราบ SP ที่ติดตั้ง)`;
  }
  return 'ยังไม่มีผลทดสอบ A6 สำหรับรุ่นที่เลือก';
}

async function renderVissimChoice() {
  const row = document.getElementById('vissimChoiceRow');
  const select = document.getElementById('vissimChoice');
  let info;
  try { info = await api('/api/vissim'); } catch (error) {
    if (desktopMode) throw error;
    return;
  }
  const releases = info.registered || [];
  row.classList.toggle('hidden', !releases.length);
  if (!releases.length) return;
  select.innerHTML = '';
  const auto = new Option(`อัตโนมัติ (รุ่นใหม่สุด: ${releases[0]})`, '');
  select.appendChild(auto);
  for (const r of releases) {
    select.appendChild(new Option(`Vissim ${r}`, String(r)));
  }
  select.value = info.choice ? String(info.choice) : '';
  select.disabled = !!info.fixed_by_environment;
  select.title = [info.fixed_by_environment ? 'กำหนดด้วย VBB_VISSIM_PROGID ตอนเปิดแอป' : '',
    vissimQualificationText(info.vissim_reference_qualification)].filter(Boolean).join(' · ');
}

document.getElementById('vissimChoice').addEventListener('change', async event => {
  const value = event.target.value;
  try {
    const info = await api('/api/vissim', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ release: value ? Number(value) : null }),
    });
    await renderVissimChoice();
    setMessage(value ? `เลือก Vissim ${value} · ${vissimQualificationText(info.vissim_reference_qualification)}` : 'เลือก Vissim รุ่นใหม่สุดที่ติดตั้ง (ถ้าเปิดไม่ได้จะลองรุ่นถัดไป)');
  } catch (error) {
    setMessage(`เปลี่ยนรุ่น Vissim ไม่สำเร็จ: ${error.message}`);
    renderVissimChoice();
  }
});

async function restoreState() {
  try {
    const [health, state] = await Promise.all([
      api('/api/health'),
      api('/api/project'),
    ]);
    renderInactiveEditNotice(state);

    document.getElementById('healthText').textContent = health.ifcopenshell
      ? `Python ${health.python} · IfcOpenShell ${health.ifcopenshell} · Three ${health.three_vendor_ready ? 'ready' : 'missing'} · Build ${health.vissim_engine_found && health.base_network_found && health.build_adapter_found ? 'ready' : 'missing'}`
      : `Python ${health.python} · IfcOpenShell missing`;
    document.getElementById('versionText').textContent = health.app_version
      ? `แอป v${health.app_version} · Semantic schema ${health.semantic_schema_version} · ${health.engine_contract} · ` +
        (health.vissim_prog_id
          ? `Vissim ที่เลือก: ${health.vissim_prog_id} · ${vissimQualificationText(health.vissim_reference_qualification)}`
          : 'ไม่พบ Vissim ในเครื่อง (ยังตรวจและเตรียมโมเดลได้)')
      : '';
    if (health.app_version) document.getElementById('appVersionText').textContent = `v${health.app_version}`;
    const vissim = renderVissimChoice();
    if (desktopMode) await vissim;
    if (health.credit) document.getElementById('creditText').textContent = health.credit;

    if (!health.three_vendor_ready) {
      setMessage('ไม่พบไฟล์ Three.js · รัน install.bat ก่อนใช้งานมุมมอง 3D');
    }

    if (state.recovery_error) {
      setMessage(state.recovery_error);
      return;
    }
    selectionState = state.selection || { mode: 'auto', overrides: {} };

    if (state.upload) {
      analyzeBtn.disabled = false;
      document.getElementById('fileMeta').textContent =
        `${state.upload.original_name} · ${formatBytes(state.upload.size_bytes)} · นำเข้าแล้ว`;
    }

    if (state.analysis?.kind === 'ifc') {
      currentAudit = state.analysis;
      renderAudit(currentAudit);
      document.getElementById('stepAnalyze').classList.add('done');
    }

    if (desktopMode) {
      renderWorkflowState(state);
      if (health.three_vendor_ready) {
        setMessage(currentAudit
          ? 'พร้อมโหลดโมเดล 3D · เลือกรูปแบบการโหลดก่อนเปิดโมเดล'
          : 'พร้อมทำงาน · เลือกไฟล์ BIM เพื่อเริ่มต้น');
        await waitForViewer();
        document.getElementById('viewerStatus').textContent = 'WebGL พร้อม · ยังไม่ได้โหลดข้อมูลเรขาคณิต 3D';
      }
    }
    if (desktopMode && currentAudit) refreshStairOverview();

    if (state.geometry?.status === 'loaded') {
      generateSemanticBtn.disabled = false;
    }

    if (state.semantic?.status === 'ready') {
      try {
        currentSemantic = await api('/api/ifc/semantic?draft=1');
        renderSemanticSummary(currentSemantic);
        await refreshEdits();
        setExportReady(!state.semantic.stale);
        if (!state.semantic.stale) document.getElementById('stepSemantic').classList.add('done');
      } catch (error) {
        setMessage(`โหลดโมเดลคนเดินเดิมไม่สำเร็จ: ${error.message}`);
      }
    }


    // Reopen the 3D workspace the way it was left: source model, then the
    // pedestrian-model preview if a current (non-stale) one exists.
    if (!desktopMode && currentAudit && health.three_vendor_ready && state.geometry?.status === 'loaded') {
      const loaded = await runLoad3d();
      if (loaded && currentSemantic && state.semantic?.status === 'ready' && !state.semantic.stale) {
        try {
          const v = await waitForViewer();
          if (typeof v.loadSemantic === 'function' && Number(v.loadSemantic(currentSemantic) || 0) > 0) {
            v.setMode('simulation');
            setViewerBadge('simulation');
            setActiveModeButton('simulationModeBtn');
          }
        } catch (error) {
          // The preview is a convenience on reload; the model itself is restored.
        }
      }
      if (loaded) setMessage('เปิดโครงการเดิมแล้ว · โหลดโมเดล 3D กลับมาตามสถานะล่าสุด');
    }

    if (state.build?.validation) {
      renderValidation(state.build.validation);
    }
    if (state.semantic?.status === 'ready' && !state.semantic.stale) await refreshGate();
    if (state.build?.status === 'success' && state.build?.result) {
      renderBuildResult({ result: state.build.result, validation: state.build.validation });
    }
    await refreshDiagnostics();
    if (desktopMode && state.build?.status === 'failed') {
      document.getElementById('buildSection').classList.remove('hidden');
      document.getElementById('buildStatus').textContent = 'ไม่สำเร็จ';
      setMessage(state.build.message || 'การสร้างไฟล์ครั้งล่าสุดไม่สำเร็จ · ตรวจ Geometry แล้วลองใหม่');
    }
  } catch (error) {
    setMessage(`ตรวจความพร้อมตอนเริ่มโปรแกรมไม่สำเร็จ: ${error.message}`);
  } finally {
    if (desktopMode) desktopFilePicker.disabled = false;
  }
}

if (desktopMode) {
  fileInput.closest('.file-picker').classList.add('hidden');
  desktopFilePicker.classList.remove('hidden');
  document.getElementById('downloadManifestBtn').classList.remove('hidden');
  document.getElementById('downloadChecklistBtn').classList.remove('hidden');
  for (const link of document.querySelectorAll('a[href^="/api/"]')) {
    link.addEventListener('click', event => {
      event.preventDefault();
      startDownload(link.getAttribute('href'));
    });
  }
  setExportReady(false);
  setMessage('กำลังอ่านสถานะโครงการ...');
}
restoreState();
