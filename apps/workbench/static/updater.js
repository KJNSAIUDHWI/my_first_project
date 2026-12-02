'use strict';
/* ==================== 一键获取更新弹窗与工作台热重启 ==================== */
let LAST_UPDATE_CHECK = null;

function setUpdateDialogBusy(busy, msg = '') {
  if ($('btnRecheckUpdate')) $('btnRecheckUpdate').disabled = busy;
  if ($('btnApplyUpdate')) $('btnApplyUpdate').disabled = busy || !LAST_UPDATE_CHECK?.has_update;
  if ($('btnRestartWorkbench')) $('btnRestartWorkbench').disabled = busy;
  if (msg && $('updateStatusText')) $('updateStatusText').textContent = msg;
}

function renderUpdateCheck(data) {
  LAST_UPDATE_CHECK = data || null;
  const modeBadge = $('updateModeBadge');
  const statusEl = $('updateStatusText');
  const verGrid = $('updateVersionGrid');
  const commitWrap = $('updateCommitsWrap');
  const commitList = $('updateCommitsList');
  const dirtyWrap = $('updateDirtyWrap');
  const dirtyList = $('updateDirtyList');
  const flagsWrap = $('updateFlagsWrap');
  const applyBtn = $('btnApplyUpdate');
  const restartBtn = $('btnRestartWorkbench');
  const pipBtn = $('btnUpdateInstallPip');
  const errEl = $('updateErrText');

  if (errEl) {
    errEl.textContent = '';
    errEl.classList.add('hidden');
  }
  if (restartBtn) restartBtn.classList.add('hidden');
  if (pipBtn) pipBtn.classList.add('hidden');

  if (!data || !data.ok) {
    if (modeBadge) {
      modeBadge.className = 'badge warn';
      modeBadge.textContent = data?.mode === 'zip' ? '绿色安装版' : 'Git 同步版';
    }
    if (statusEl) statusEl.textContent = '未能连接远端获取更新状态';
    if (errEl) {
      errEl.textContent = data?.error || '检查更新失败，请检查网络后重试';
      errEl.classList.remove('hidden');
    }
    if (commitWrap) commitWrap.classList.add('hidden');
    if (dirtyWrap) dirtyWrap.classList.add('hidden');
    if (flagsWrap) flagsWrap.classList.add('hidden');
    if (applyBtn) {
      applyBtn.disabled = true;
      applyBtn.textContent = '一键更新';
    }
    return;
  }

  const isGit = data.mode === 'git';
  if (modeBadge) {
    modeBadge.className = 'badge ' + (isGit ? 'ok' : 'warn');
    modeBadge.textContent = isGit ? 'Git 快进通道' : '压缩包增量通道';
  }
  if (statusEl) statusEl.textContent = data.message || '';

  if (verGrid) {
    verGrid.innerHTML = `
      <div class="upd-ver-card">
        <div class="upd-ver-label">当前本地版本</div>
        <div class="upd-ver-sha"><code>${esc(data.local_short || '未知')}</code></div>
        <div class="upd-ver-sub">${esc(data.local_subject || data.local_date || (data.local_code_sha256 ? '首次启动已自动记录本地指纹' : '首次记录版本'))}</div>
      </div>
      <div class="upd-ver-card ${data.has_update ? 'is-new' : ''}">
        <div class="upd-ver-label">GitHub 最新 (${esc(data.branch || 'main')})</div>
        <div class="upd-ver-sha"><code>${esc(data.remote_short || '-')}</code></div>
        <div class="upd-ver-sub">${esc(data.remote_subject || data.remote_date || (data.has_update ? '点击下方一键增量更新' : ''))}</div>
      </div>
    `;
  }

  // 变更提示标签
  const flags = [];
  const cs = data.changes_summary || {};
  if (cs.exe_changed) flags.push('包含新版「自动改卷工作台.exe」（自动安全替换）');
  if (cs.requirements_changed) flags.push('包含 Python 依赖变更（requirements.txt）');
  if (cs.weights_changed) flags.push('包含模型权重清单更新');
  if (Array.isArray(data.protected_paths) && data.protected_paths.length) {
    flags.push(`受保护不覆盖：${data.protected_paths.join(' ')}`);
  }
  if (flagsWrap) {
    flagsWrap.classList.toggle('hidden', !flags.length);
    flagsWrap.innerHTML = flags.map(t => `<span class="upd-flag-chip">${esc(t)}</span>`).join('');
  }

  // 待更新提交日志
  const commits = Array.isArray(data.commits) ? data.commits : [];
  if (commitWrap && commitList) {
    commitWrap.classList.toggle('hidden', !commits.length);
    commitList.innerHTML = commits.map(c => `
      <div class="upd-commit-row">
        <code class="upd-commit-sha">${esc(c.short || '')}</code>
        <span class="upd-commit-msg">${esc(c.subject || '')}</span>
        <span class="upd-commit-date">${esc((c.date || '').slice(0, 10))}</span>
      </div>
    `).join('');
  }

  // 本地未提交改动提醒
  const dirtyFiles = Array.isArray(data.dirty_files) ? data.dirty_files : [];
  if (dirtyWrap && dirtyList) {
    dirtyWrap.classList.toggle('hidden', !dirtyFiles.length);
    dirtyList.textContent = dirtyFiles.slice(0, 8).join('、') + (dirtyFiles.length > 8 ? ` 等共 ${dirtyFiles.length} 项` : '');
  }
  if ($('chkAllowDirtyStash') && !dirtyFiles.length) {
    $('chkAllowDirtyStash').checked = false;
  }

  if (applyBtn) {
    const blockedByAhead = isGit && Number(data.ahead_count || 0) > 0;
    applyBtn.disabled = !data.has_update || blockedByAhead;
    if (!data.has_update) {
      applyBtn.textContent = '已是最新';
    } else if (blockedByAhead) {
      applyBtn.textContent = '需手动合并';
    } else {
      applyBtn.textContent = isGit
        ? `一键更新 (${data.behind_count || 1} 个提交)`
        : '一键增量更新';
    }
  }
}

async function checkForWorkbenchUpdates(fetchRemote = true) {
  setUpdateDialogBusy(true, fetchRemote ? '正在比对 GitHub 最新版本哈希...' : '正在读取本地版本状态...');
  if ($('updateErrText')) $('updateErrText').classList.add('hidden');
  try {
    const res = await fetch(`/api/update/check?fetch=${fetchRemote ? '1' : '0'}`, { cache: 'no-store' });
    const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
    renderUpdateCheck(data);
  } catch (err) {
    renderUpdateCheck({ ok: false, error: err.message || '网络请求异常' });
  } finally {
    if ($('btnRecheckUpdate')) $('btnRecheckUpdate').disabled = false;
  }
}

async function openUpdateDialog() {
  const dlg = $('updateDialog');
  if (!dlg) return;
  if (!dlg.open) dlg.showModal();
  await checkForWorkbenchUpdates(true);
}

async function doApplyUpdate() {
  const allowStash = Boolean($('chkAllowDirtyStash')?.checked);
  if (LAST_UPDATE_CHECK?.dirty && !allowStash) {
    if ($('updateErrText')) {
      $('updateErrText').textContent = '检测到本地有未提交修改：请先勾选上方「自动暂存本地改动（git stash）后更新」，或手动提交后再更新。';
      $('updateErrText').classList.remove('hidden');
    }
    return;
  }
  setUpdateDialogBusy(true, '正在下载并应用最新版本，请稍候...');
  if ($('updateErrText')) $('updateErrText').classList.add('hidden');
  try {
    const resp = await fetch('/api/update/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ allow_dirty_stash: allowStash, source: 'gui' }),
    });
    const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
    if (!resp.ok || !data.ok) {
      if ($('updateErrText')) {
        $('updateErrText').textContent = data.error || '更新失败';
        $('updateErrText').classList.remove('hidden');
      }
      if ($('updateStatusText')) $('updateStatusText').textContent = '更新未完成';
      return;
    }

    if ($('updateStatusText')) $('updateStatusText').textContent = data.message || '更新完成！';
    showBanner('gui', data.message || '工作台已更新到最新版本', 6000);
    if (data.updated) {
      LAST_UPDATE_CHECK = { ...data, has_update: false, local_short: data.new_short || data.remote_short };
      if ($('btnApplyUpdate')) {
        $('btnApplyUpdate').disabled = true;
        $('btnApplyUpdate').textContent = '更新已完成';
      }
      if ($('btnRestartWorkbench')) $('btnRestartWorkbench').classList.remove('hidden');
      if (data.requirements_changed && $('btnUpdateInstallPip')) {
        $('btnUpdateInstallPip').classList.remove('hidden');
      }
    } else {
      renderUpdateCheck(data);
    }
  } catch (err) {
    if ($('updateErrText')) {
      $('updateErrText').textContent = '更新失败：' + (err.message || err);
      $('updateErrText').classList.remove('hidden');
    }
  } finally {
    if ($('btnRecheckUpdate')) $('btnRecheckUpdate').disabled = false;
    if ($('btnRestartWorkbench')) $('btnRestartWorkbench').disabled = false;
  }
}

async function doRestartWorkbench() {
  setUpdateDialogBusy(true, '正在重启工作台，几秒后自动重新连接...');
  try {
    await fetch('/api/update/restart', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ relaunch_desktop: isDesktopShell() }),
    });
  } catch (_) {}

  // 等待旧服务退出并轮询 /api/health 恢复后刷新页面
  let attempts = 0;
  const waitRestart = async () => {
    attempts++;
    try {
      if (attempts >= 2) {
        const r = await fetch('/api/health', { cache: 'no-store' });
        if (r.ok) {
          window.location.reload();
          return;
        }
      }
    } catch (_) {}
    if (attempts < 30) {
      setTimeout(waitRestart, 900);
    } else if ($('updateStatusText')) {
      $('updateStatusText').textContent = '请手动关闭并重新双击「自动改卷工作台.exe」启动新版。';
    }
  };
  setTimeout(waitRestart, 1200);
}

if ($('btnOpenUpdate')) $('btnOpenUpdate').onclick = openUpdateDialog;
if ($('btnCloseUpdateDlg')) $('btnCloseUpdateDlg').onclick = () => $('updateDialog')?.close();
if ($('btnRecheckUpdate')) $('btnRecheckUpdate').onclick = () => checkForWorkbenchUpdates(true);
if ($('btnApplyUpdate')) $('btnApplyUpdate').onclick = doApplyUpdate;
if ($('btnRestartWorkbench')) $('btnRestartWorkbench').onclick = doRestartWorkbench;
if ($('btnUpdateInstallPip')) {
  $('btnUpdateInstallPip').onclick = async () => {
    const btn = $('btnUpdateInstallPip');
    btn.disabled = true;
    if ($('updateStatusText')) $('updateStatusText').textContent = '正在测速选源安装新增依赖...';
    try {
      const res = await api('/api/repair/pip', { method: 'POST', body: '{}' });
      if ($('updateStatusText')) $('updateStatusText').textContent = res.ok ? '新增依赖安装完成，可以重启工作台了' : '部分依赖安装失败，可点「AI 帮手」排查';
      showBanner('gui', res.ok ? '依赖安装完成' : '依赖安装未完全成功', 4500);
    } catch (err) {
      if ($('updateErrText')) {
        $('updateErrText').textContent = '依赖安装失败：' + err.message;
        $('updateErrText').classList.remove('hidden');
      }
    } finally {
      btn.disabled = false;
    }
  };
}
