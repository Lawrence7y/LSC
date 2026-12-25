/* LSC 支持服务管理台：所有服务端数据只通过 textContent / DOM API 渲染，禁止任何 HTML 注入写法。 */
(function () {
  'use strict';

  var state = {
    releases: [],
    feedback: [],
    feedbackTotal: 0,
    feedbackLimit: 50,
    feedbackOffset: 0,
    feedbackRequestSeq: 0,
    detailRequestSeq: 0,
    selectedFeedbackId: null,
    selectedFeedback: null,
    editingReleaseId: null,
    releaseEditSubmitting: false,
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function make(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function setStatus(message, isError) {
    var node = byId('global-status');
    node.textContent = message || '';
    node.className = isError ? 'status error' : 'status';
  }

  function setPageError(message) {
    var node = byId('feedback-page-error');
    if (node) node.textContent = message || '';
  }

  function setFormDisabled(form, disabled) {
    if (!form) return;
    var controls = form.querySelectorAll('input, select, textarea, button');
    for (var i = 0; i < controls.length; i++) {
      controls[i].disabled = disabled;
    }
  }

  var CREATE_INSTALLER_INPUT_IDS = [
    'release-installer-url',
    'release-installer-sha256',
    'release-installer-size',
  ];
  var EDIT_INSTALLER_INPUT_IDS = [
    'release-edit-installer-url',
    'release-edit-installer-sha256',
    'release-edit-installer-size',
  ];

  function setInstallerInputsDisabled(ids, disabled) {
    ids.forEach(function (id) {
      var input = byId(id);
      if (!input) return;
      if (disabled) input.value = '';
      input.disabled = disabled;
    });
  }

  function syncCreateInstallerInputs() {
    var isStore = byId('release-channel').value === 'store';
    setInstallerInputsDisabled(CREATE_INSTALLER_INPUT_IDS, isStore);
  }

  function parseInstallerSize(raw) {
    var value = String(raw || '').trim();
    if (!value) return null;
    var parsed = Number(value);
    if (!Number.isFinite(parsed) || parsed < 1 || Math.floor(parsed) !== parsed) return null;
    return parsed;
  }

  async function api(path, options) {
    var opts = options || {};
    var method = opts.method || 'GET';
    var headers = { Accept: 'application/json' };
    var init = { method: method, headers: headers, credentials: 'same-origin' };
    if (opts.body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    if (method !== 'GET' && method !== 'HEAD') {
      headers['X-Requested-With'] = 'lsc-admin';
    }
    var res;
    try {
      res = await fetch(path, init);
    } catch (err) {
      throw new Error('无法连接支持服务');
    }
    var data = null;
    if (res.status !== 204) {
      try {
        data = await res.json();
      } catch (err) {
        data = null;
      }
    }
    if (!res.ok) {
      var message = data && data.error && data.error.message ? data.error.message : '请求失败 (HTTP ' + res.status + ')';
      var error = new Error(message);
      error.status = res.status;
      throw error;
    }
    return data;
  }

  function showLogin() {
    byId('app-view').hidden = true;
    byId('login-view').hidden = false;
    byId('admin-key').focus();
  }

  function showApp() {
    byId('login-view').hidden = true;
    byId('app-view').hidden = false;
  }

  function handleAuthError(err) {
    if (err && err.status === 401) {
      showLogin();
      return true;
    }
    return false;
  }

  function formatTime(value) {
    if (!value) return '-';
    return String(value);
  }

  function renderFeedbackList() {
    var container = byId('feedback-list');
    clearNode(container);
    if (!state.feedback.length) {
      container.appendChild(make('p', 'muted', '暂无反馈'));
      return;
    }
    state.feedback.forEach(function (item) {
      var button = make('button', 'feedback-item');
      button.type = 'button';
      button.setAttribute('data-feedback-id', item.id);
      if (item.id === state.selectedFeedbackId) button.className += ' active';
      var row = make('div', 'row');
      row.appendChild(make('span', '', item.kind + ' · ' + item.status));
      row.appendChild(make('span', '', formatTime(item.createdAt)));
      button.appendChild(row);
      button.appendChild(make('div', 'summary', item.summary || ''));
      var meta = make('div', 'row');
      meta.appendChild(make('span', '', 'v' + (item.version || '?')));
      meta.appendChild(make('span', '', item.channel || ''));
      button.appendChild(meta);
      button.addEventListener('click', function () {
        selectFeedback(item.id);
      });
      container.appendChild(button);
    });
  }

  function renderPager() {
    var total = Number.isFinite(state.feedbackTotal) ? state.feedbackTotal : state.feedback.length;
    var limit = state.feedbackLimit > 0 ? state.feedbackLimit : 50;
    var pages = total > 0 ? Math.ceil(total / limit) : 0;
    var page = pages > 0 ? Math.floor(state.feedbackOffset / limit) + 1 : 0;
    var info = byId('feedback-page-info');
    if (info) {
      info.textContent = '第 ' + page + ' / ' + pages + ' 页 · 共 ' + total + ' 条';
    }
    var prev = byId('feedback-prev');
    var next = byId('feedback-next');
    if (prev) prev.disabled = state.feedbackOffset <= 0;
    if (next) next.disabled = state.feedbackOffset + limit >= total;
  }

  function appendDefinition(list, label, value) {
    list.appendChild(make('dt', '', label));
    list.appendChild(make('dd', '', value === null || value === undefined || value === '' ? '-' : value));
  }

  function buildVersionSelect(currentValue) {
    var select = make('select');
    select.id = 'feedback-fixed-version';
    var blank = make('option', '', '不关联');
    blank.value = '';
    select.appendChild(blank);
    var seen = {};
    state.releases.forEach(function (release) {
      if (seen[release.version]) return;
      seen[release.version] = true;
      var option = make('option', '', release.version);
      option.value = release.version;
      select.appendChild(option);
    });
    if (currentValue && !seen[currentValue]) {
      var extra = make('option', '', currentValue);
      extra.value = currentValue;
      select.appendChild(extra);
    }
    select.value = currentValue || '';
    return select;
  }

  function renderFeedbackDetail() {
    var container = byId('feedback-detail');
    clearNode(container);
    container.className = 'detail';
    container.removeAttribute('data-feedback-id');
    var item = state.selectedFeedback;
    if (!item) {
      container.className = 'detail muted';
      container.textContent = state.selectedFeedbackId ? '正在加载反馈详情…' : '选择左侧反馈查看详情';
      return;
    }

    container.setAttribute('data-feedback-id', item.id);
    var dl = make('dl');
    appendDefinition(dl, 'ID', item.id);
    appendDefinition(dl, '类型', item.kind + (item.category ? ' / ' + item.category : ''));
    appendDefinition(dl, '状态', item.status);
    appendDefinition(dl, '版本', 'v' + item.version + ' · ' + item.channel + ' · ' + item.platform);
    appendDefinition(dl, '创建时间', formatTime(item.createdAt));
    appendDefinition(dl, '更新时间', formatTime(item.updatedAt));
    appendDefinition(dl, '联系方式', item.contact);
    container.appendChild(dl);

    container.appendChild(make('h3', '', '问题描述'));
    container.appendChild(make('pre', '', item.description));

    container.appendChild(make('h3', '', '日志（客户端脱敏后提交）'));
    container.appendChild(make('pre', '', item.logs || '（未附带日志）'));

    container.appendChild(make('h3', '', '附件'));
    if (!item.attachments || !item.attachments.length) {
      container.appendChild(make('p', 'muted', '无附件'));
    } else {
      var ul = make('ul', 'attachment-list');
      item.attachments.forEach(function (att) {
        var li = make('li');
        var link = make('a', '', '下载附件 ' + att.mime + ' · ' + att.size + ' B · 到期 ' + formatTime(att.expiresAt));
        link.href = '/api/v1/admin/feedback/' + encodeURIComponent(item.id) + '/attachments/' + encodeURIComponent(att.id);
        link.setAttribute('download', '');
        link.rel = 'noopener';
        li.appendChild(link);
        ul.appendChild(li);
      });
      container.appendChild(ul);
    }

    container.appendChild(make('h3', '', '处理反馈'));
    var form = make('form');
    form.id = 'feedback-update-form';

    var statusLabel = make('label', '', '状态');
    statusLabel.setAttribute('for', 'feedback-status');
    form.appendChild(statusLabel);
    var statusSelect = make('select');
    statusSelect.id = 'feedback-status';
    ['new', 'processing', 'accepted', 'resolved', 'closed'].forEach(function (value) {
      var option = make('option', '', value);
      option.value = value;
      statusSelect.appendChild(option);
    });
    statusSelect.value = item.status;
    form.appendChild(statusSelect);

    var replyLabel = make('label', '', '回复（最多 2000 字符）');
    replyLabel.setAttribute('for', 'feedback-reply');
    form.appendChild(replyLabel);
    var replyInput = make('textarea');
    replyInput.id = 'feedback-reply';
    replyInput.rows = 4;
    replyInput.maxLength = 2000;
    replyInput.value = item.reply || '';
    form.appendChild(replyInput);

    var fixedLabel = make('label', '', '关联修复版本');
    fixedLabel.setAttribute('for', 'feedback-fixed-version');
    form.appendChild(fixedLabel);
    var fixedSelect = buildVersionSelect(item.fixedVersion);
    form.appendChild(fixedSelect);

    var actions = make('div', 'detail-actions');
    var saveButton = make('button', '', '保存更新');
    saveButton.type = 'submit';
    var deleteButton = make('button', 'danger', '删除反馈');
    deleteButton.type = 'button';
    actions.appendChild(saveButton);
    actions.appendChild(deleteButton);
    form.appendChild(actions);

    // 该表单属于渲染时的 detailRequestSeq 与反馈 ID；后续 await 返回时必须仍属于同一条目，
    // 否则说明用户已切换到其它反馈：不得覆盖新条目的详情、输入内容或清空选择。
    var ownerId = item.id;
    var ownerSeq = state.detailRequestSeq;

    form.addEventListener('submit', async function (event) {
      event.preventDefault();
      if (saveButton.disabled || state.detailRequestSeq !== ownerSeq || state.selectedFeedbackId !== ownerId) return;
      setFormDisabled(form, true);
      try {
        var fixedValue = fixedSelect.value || null;
        var updated = await api('/api/v1/admin/feedback/' + encodeURIComponent(ownerId), {
          method: 'PATCH',
          body: {
            status: statusSelect.value,
            reply: replyInput.value,
            fixedVersion: fixedValue,
          },
        });
        var stillCurrent = state.detailRequestSeq === ownerSeq && state.selectedFeedbackId === ownerId;
        if (stillCurrent) {
          state.selectedFeedback = updated;
        }
        // 无论是否已切换条目，服务器保存都已生效：刷新列表数据（不覆盖当前选中的详情/输入）
        setStatus('反馈已更新', false);
        await loadFeedback();
        if (state.detailRequestSeq === ownerSeq && state.selectedFeedbackId === ownerId) {
          renderFeedbackDetail();
        }
      } catch (err) {
        if (state.detailRequestSeq === ownerSeq && state.selectedFeedbackId === ownerId) {
          if (!handleAuthError(err)) setStatus(err.message || '更新失败', true);
        } else if (err && err.status === 401) {
          handleAuthError(err);
        }
      } finally {
        if (state.detailRequestSeq === ownerSeq && state.selectedFeedbackId === ownerId) {
          setFormDisabled(form, false);
          saveButton.disabled = false;
        }
      }
    });

    deleteButton.addEventListener('click', async function () {
      if (deleteButton.disabled) return;
      if (!window.confirm('确认删除该反馈及其全部附件？此操作不可恢复。')) return;
      if (state.detailRequestSeq !== ownerSeq || state.selectedFeedbackId !== ownerId) return;
      setFormDisabled(form, true);
      try {
        await api('/api/v1/admin/feedback/' + encodeURIComponent(ownerId), { method: 'DELETE' });
        if (state.detailRequestSeq === ownerSeq && state.selectedFeedbackId === ownerId) {
          state.selectedFeedbackId = null;
          state.selectedFeedback = null;
          state.detailRequestSeq += 1;
          setStatus('反馈已删除', false);
          renderFeedbackDetail();
        } else {
          setStatus('反馈已删除', false);
        }
        // 删除后列表刷新；若 total 缩水导致当前 offset 越界，loadFeedback 会退回有效页
        await loadFeedback();
      } catch (err) {
        if (state.detailRequestSeq === ownerSeq && state.selectedFeedbackId === ownerId) {
          if (!handleAuthError(err)) setStatus(err.message || '删除失败', true);
        } else if (err && err.status === 401) {
          handleAuthError(err);
        }
      } finally {
        if (state.detailRequestSeq === ownerSeq && state.selectedFeedbackId === ownerId) {
          setFormDisabled(form, false);
          deleteButton.disabled = false;
        }
      }
    });

    container.appendChild(form);
  }

  async function selectFeedback(id) {
    var seq = ++state.detailRequestSeq;
    state.selectedFeedbackId = id;
    // 加载新详情期间立即移除上一条详情表单，避免继续编辑上一条的内容
    state.selectedFeedback = null;
    renderFeedbackList();
    renderFeedbackDetail();
    try {
      var detail = await api('/api/v1/admin/feedback/' + encodeURIComponent(id));
      // 快速切换详情时，旧响应不得覆盖后选择的记录
      if (seq !== state.detailRequestSeq || state.selectedFeedbackId !== id) return;
      state.selectedFeedback = detail;
      renderFeedbackDetail();
    } catch (err) {
      if (seq !== state.detailRequestSeq || state.selectedFeedbackId !== id) return;
      if (err && err.status === 404) {
        state.selectedFeedback = null;
        renderFeedbackDetail();
        setStatus('该反馈不存在或已被删除', true);
        await loadFeedback();
        return;
      }
      if (!handleAuthError(err)) setStatus(err.message || '加载反馈失败', true);
    }
  }

  /**
   * 加载反馈列表。options 可带目标 offset/limit：只有请求成功后才提交到 state，
   * 翻页失败不会改动当前页 offset；total 缩水导致目标页越界时自动退回有效页重载。
   * 返回 true 表示本次加载已成功提交，false 表示失败/被更新请求取代。
   */
  async function loadFeedback(options) {
    var opts = options || {};
    var targetOffset = typeof opts.offset === 'number' ? opts.offset : state.feedbackOffset;
    var targetLimit = typeof opts.limit === 'number' ? opts.limit : state.feedbackLimit;
    if (!(targetLimit > 0)) targetLimit = 50;
    if (!(targetOffset >= 0)) targetOffset = 0;
    var seq = ++state.feedbackRequestSeq;
    var filter = byId('feedback-status-filter').value;
    var query = '?limit=' + encodeURIComponent(targetLimit) + '&offset=' + encodeURIComponent(targetOffset);
    if (filter) query += '&status=' + encodeURIComponent(filter);
    try {
      var data = await api('/api/v1/admin/feedback' + query);
      if (seq !== state.feedbackRequestSeq) return false; // 过期响应不覆盖当前页
      var items = data && data.items ? data.items : [];
      var total = data && typeof data.total === 'number' ? data.total : items.length;
      // total 缩水（外部删除/筛选变化）：目标 offset 已超出有效范围 → 退回有效页重新加载
      if (total > 0 && targetOffset >= total) {
        var validOffset = Math.floor((total - 1) / targetLimit) * targetLimit;
        return loadFeedback({ offset: validOffset, limit: targetLimit });
      }
      state.feedbackLimit = targetLimit;
      state.feedbackOffset = total === 0 ? 0 : targetOffset;
      state.feedback = items;
      state.feedbackTotal = total;
      setPageError('');
      renderFeedbackList();
      renderPager();
      return true;
    } catch (err) {
      if (seq !== state.feedbackRequestSeq) return false;
      if (!handleAuthError(err)) setPageError(err.message || '加载反馈失败');
      return false;
    }
  }

  function renderReleaseList() {
    var container = byId('release-list');
    clearNode(container);
    if (!state.releases.length) {
      container.appendChild(make('p', 'muted', '暂无发布记录（无已发布版本时公开接口返回 published=false，桌面端提示暂无已发布版本）'));
      return;
    }
    state.releases.forEach(function (release) {
      var item = make('div', 'release-item');
      if (release.id === state.editingReleaseId) item.setAttribute('data-editing', '1');
      var left = make('div');
      var head = make('div');
      head.appendChild(make('span', 'tag', release.channel));
      head.appendChild(document.createTextNode(' v' + release.version + ' · ' + release.status + ' · ' + release.priority));
      if (release.storeTested) {
        head.appendChild(document.createTextNode(' · 商店已实测'));
      }
      left.appendChild(head);
      if (release.title) left.appendChild(make('div', '', release.title));
      if (release.highlights && release.highlights.length) {
        left.appendChild(make('div', 'meta', release.highlights.join(' / ')));
      }
      left.appendChild(make('div', 'meta', '下载链接：' + (release.downloadUrl || '（无）')));
      if (release.channel === 'standalone') {
        left.appendChild(make('div', 'meta', '安装包直链：' + (release.installerUrl || '（无）')));
        left.appendChild(make('div', 'meta', '安装包 SHA-256：' + (release.installerSha256 || '（无）')));
        left.appendChild(make('div', 'meta', '安装包大小：' + (release.installerSize ? release.installerSize + ' 字节' : '（无）')));
      }
      left.appendChild(make('div', 'meta', '更新于 ' + formatTime(release.updatedAt) + ' · 发布 ' + formatTime(release.publishedAt)));

      var actions = make('div', 'actions');
      var editButton = make('button', 'secondary', '编辑');
      editButton.type = 'button';
      editButton.addEventListener('click', function () {
        openReleaseEditor(release.id);
      });
      actions.appendChild(editButton);
      if (release.status !== 'published') {
        var publishButton = make('button', '', '发布');
        publishButton.type = 'button';
        publishButton.addEventListener('click', function () {
          patchRelease(release.id, { status: 'published' });
        });
        actions.appendChild(publishButton);
      } else {
        var unpublishButton = make('button', 'secondary', '下架');
        unpublishButton.type = 'button';
        unpublishButton.addEventListener('click', function () {
          patchRelease(release.id, { status: 'draft' });
        });
        actions.appendChild(unpublishButton);
      }
      var deleteButton = make('button', 'danger', '删除');
      deleteButton.type = 'button';
      deleteButton.addEventListener('click', async function () {
        if (!window.confirm('确认删除发布记录 v' + release.version + '？')) return;
        try {
          await api('/api/v1/admin/releases/' + encodeURIComponent(release.id), { method: 'DELETE' });
          if (state.editingReleaseId === release.id) closeReleaseEditor();
          setStatus('发布记录已删除', false);
          await loadReleases();
          await loadFeedback();
          if (state.selectedFeedbackId) await selectFeedback(state.selectedFeedbackId);
        } catch (err) {
          if (!handleAuthError(err)) setStatus(err.message || '删除失败', true);
        }
      });
      actions.appendChild(deleteButton);

      item.appendChild(left);
      item.appendChild(actions);
      container.appendChild(item);
    });
  }

  function closeReleaseEditor() {
    state.editingReleaseId = null;
    var form = byId('release-edit-form');
    if (form) form.hidden = true;
    renderReleaseList();
  }

  function openReleaseEditor(releaseId) {
    if (state.releaseEditSubmitting) return;
    var release = state.releases.find(function (item) { return item.id === releaseId; });
    if (!release) return;
    state.editingReleaseId = releaseId;
    var form = byId('release-edit-form');
    setFormDisabled(form, false);
    byId('release-edit-heading').textContent = '编辑发布记录 v' + release.version;
    byId('release-edit-id').value = release.id;
    byId('release-edit-ident').textContent = release.channel + ' · v' + release.version;
    byId('release-edit-title').value = release.title || '';
    byId('release-edit-priority').value = release.priority || 'normal';
    byId('release-edit-status').value = release.status || 'draft';
    byId('release-edit-highlights').value = (release.highlights || []).join('\n');
    var urlInput = byId('release-edit-download-url');
    urlInput.value = release.downloadUrl || '';
    byId('release-edit-installer-url').value = release.installerUrl || '';
    byId('release-edit-installer-sha256').value = release.installerSha256 || '';
    byId('release-edit-installer-size').value = release.installerSize ? String(release.installerSize) : '';
    var testedInput = byId('release-edit-store-tested');
    testedInput.checked = Boolean(release.storeTested);
    if (release.channel === 'store') {
      urlInput.value = '';
      urlInput.disabled = true;
      testedInput.disabled = false;
      setInstallerInputsDisabled(EDIT_INSTALLER_INPUT_IDS, true);
    } else {
      urlInput.disabled = false;
      testedInput.checked = false;
      testedInput.disabled = true;
      setInstallerInputsDisabled(EDIT_INSTALLER_INPUT_IDS, false);
    }
    form.hidden = false;
    form.scrollIntoView({ block: 'nearest' });
    renderReleaseList();
    byId('release-edit-title').focus();
  }

  async function submitReleaseEdit(event) {
    event.preventDefault();
    if (state.releaseEditSubmitting) return; // 防止双击/重复提交产生多次 PATCH
    var form = byId('release-edit-form');
    var id = byId('release-edit-id').value;
    var release = state.releases.find(function (item) { return item.id === id; });
    if (!release) {
      setStatus('发布记录不存在，可能已被删除', true);
      closeReleaseEditor();
      return;
    }
    var isStore = release.channel === 'store';
    var highlights = byId('release-edit-highlights').value.split('\n').map(function (line) {
      return line.trim();
    }).filter(function (line) {
      return line.length > 0;
    });
    var patch = {
      title: byId('release-edit-title').value.trim(),
      priority: byId('release-edit-priority').value,
      highlights: highlights,
      status: byId('release-edit-status').value,
    };
    if (isStore) {
      patch.storeTested = byId('release-edit-store-tested').checked;
      patch.downloadUrl = null;
      patch.installerUrl = null;
      patch.installerSha256 = null;
      patch.installerSize = null;
    } else {
      patch.downloadUrl = byId('release-edit-download-url').value.trim() || null;
      patch.installerUrl = byId('release-edit-installer-url').value.trim() || null;
      patch.installerSha256 = byId('release-edit-installer-sha256').value.trim() || null;
      patch.installerSize = parseInstallerSize(byId('release-edit-installer-size').value);
      patch.storeTested = false;
    }
    state.releaseEditSubmitting = true;
    setFormDisabled(form, true);
    try {
      await api('/api/v1/admin/releases/' + encodeURIComponent(id), { method: 'PATCH', body: patch });
      setStatus('发布记录已更新', false);
      closeReleaseEditor();
      await loadReleases();
      await loadFeedback();
    } catch (err) {
      if (!handleAuthError(err)) setStatus(err.message || '更新失败', true);
    } finally {
      state.releaseEditSubmitting = false;
      if (form) setFormDisabled(form, false);
    }
  }

  async function patchRelease(id, patch) {
    try {
      await api('/api/v1/admin/releases/' + encodeURIComponent(id), { method: 'PATCH', body: patch });
      setStatus('发布状态已更新', false);
      await loadReleases();
      await loadFeedback();
    } catch (err) {
      if (!handleAuthError(err)) setStatus(err.message || '更新失败', true);
    }
  }

  async function loadReleases() {
    try {
      var data = await api('/api/v1/admin/releases');
      state.releases = data && data.items ? data.items : [];
      renderReleaseList();
    } catch (err) {
      if (!handleAuthError(err)) setStatus(err.message || '加载发布记录失败', true);
    }
  }

  async function refreshAll() {
    setStatus('', false);
    await loadReleases();
    await loadFeedback();
    if (state.selectedFeedbackId) {
      await selectFeedback(state.selectedFeedbackId);
    }
  }

  function bindEvents() {
    byId('login-form').addEventListener('submit', async function (event) {
      event.preventDefault();
      var errorNode = byId('login-error');
      errorNode.textContent = '';
      var input = byId('admin-key');
      var submit = event.target.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        await api('/api/v1/admin/login', { method: 'POST', body: { key: input.value } });
        input.value = '';
        showApp();
        await refreshAll();
      } catch (err) {
        errorNode.textContent = err.message || '登录失败';
      } finally {
        submit.disabled = false;
      }
    });

    byId('logout-button').addEventListener('click', async function () {
      try {
        await api('/api/v1/admin/logout', { method: 'POST', body: {} });
      } catch (err) {
        /* 会话已失效也回到登录页 */
      }
      state.selectedFeedback = null;
      state.selectedFeedbackId = null;
      state.detailRequestSeq += 1;
      closeReleaseEditor();
      showLogin();
    });

    byId('cleanup-button').addEventListener('click', async function () {
      try {
        var result = await api('/api/v1/admin/maintenance/cleanup', { method: 'POST', body: {} });
        var attachmentsDeleted = result && result.attachmentsDeleted ? result.attachmentsDeleted : 0;
        var logsCleared = result && result.logsCleared ? result.logsCleared : 0;
        setStatus('已清理到期附件：' + attachmentsDeleted + ' 个，到期日志：' + logsCleared + ' 条', false);
        await refreshAll();
      } catch (err) {
        if (!handleAuthError(err)) setStatus(err.message || '清理失败', true);
      }
    });

    byId('refresh-feedback').addEventListener('click', function () {
      loadFeedback();
    });

    byId('feedback-status-filter').addEventListener('change', function () {
      // 筛选变化时请求第 1 页；只有成功后才提交 offset
      loadFeedback({ offset: 0 });
    });

    byId('feedback-page-size').addEventListener('change', function () {
      var select = byId('feedback-page-size');
      var previous = state.feedbackLimit;
      var next = parseInt(select.value, 10);
      if (!(next > 0)) next = 50;
      loadFeedback({ offset: 0, limit: next }).then(function (ok) {
        if (!ok) select.value = String(previous);
      });
    });

    byId('feedback-prev').addEventListener('click', function () {
      if (state.feedbackOffset <= 0) return;
      var target = Math.max(0, state.feedbackOffset - state.feedbackLimit);
      loadFeedback({ offset: target });
    });

    byId('feedback-next').addEventListener('click', function () {
      if (state.feedbackOffset + state.feedbackLimit >= state.feedbackTotal) return;
      var target = state.feedbackOffset + state.feedbackLimit;
      loadFeedback({ offset: target });
    });

    byId('release-edit-form').addEventListener('submit', submitReleaseEdit);
    byId('release-edit-cancel').addEventListener('click', closeReleaseEditor);
    byId('release-channel').addEventListener('change', syncCreateInstallerInputs);
    syncCreateInstallerInputs();

    byId('release-form').addEventListener('submit', async function (event) {
      event.preventDefault();
      var channel = byId('release-channel').value;
      var version = byId('release-version').value.trim();
      var title = byId('release-title').value.trim();
      var priority = byId('release-priority').value;
      var downloadUrl = byId('release-download-url').value.trim();
      var installerUrl = byId('release-installer-url').value.trim();
      var installerSha256 = byId('release-installer-sha256').value.trim();
      var installerSize = parseInstallerSize(byId('release-installer-size').value);
      var status = byId('release-status').value;
      var highlights = byId('release-highlights').value.split('\n').map(function (line) {
        return line.trim();
      }).filter(function (line) {
        return line.length > 0;
      });
      var storeTested = byId('release-store-tested').checked;
      var body = {
        channel: channel,
        version: version,
        title: title,
        priority: priority,
        highlights: highlights,
        downloadUrl: channel === 'store' ? null : (downloadUrl || null),
        installerUrl: channel === 'store' ? null : (installerUrl || null),
        installerSha256: channel === 'store' ? null : (installerSha256 || null),
        installerSize: channel === 'store' ? null : installerSize,
        storeTested: channel === 'store' ? storeTested : false,
        status: status,
      };
      try {
        await api('/api/v1/admin/releases', { method: 'POST', body: body });
        setStatus('发布记录已保存', false);
        byId('release-form').reset();
        syncCreateInstallerInputs();
        await loadReleases();
        await loadFeedback();
      } catch (err) {
        if (!handleAuthError(err)) setStatus(err.message || '保存失败', true);
      }
    });
  }

  async function boot() {
    bindEvents();
    try {
      await api('/api/v1/admin/session');
      showApp();
      await refreshAll();
    } catch (err) {
      showLogin();
    }
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
