// 构建详情页实时刷新：配额实耗、待补额状态、步骤状态与工位占用；结束态停止轮询并重载。
(function () {
  var script = document.currentScript;
  var buildId = script.getAttribute('data-build-id');
  var STEP_LABELS = {
    pending: '等待', queued: '排队等工位', budget_waiting: '等额度',
    running: '运行中', success: '成功', failed: '失败', cancelled: '已撤下'
  };
  var BUILD_LABELS = { running: '运行中', success: '成功', failed: '失败' };
  var QUOTA_STATUS = {
    ok: '额度充足',
    exhausted: '额度已用尽，未开工步骤不会开始',
    waiting_topup: '等待追加额度（余额转正后沿原进度继续）',
    finished: '构建已结束',
    finished_overrun: '构建已结束（有超额时长）'
  };

  function fmt(n) { return (n === null || n === undefined) ? '—' : Number(n).toFixed(2); }

  function setText(id, text) {
    var el = document.getElementById(id);
    if (el) el.textContent = text;
  }

  function updateQuota(q) {
    if (!q || !q.enabled) return;
    setText('quota-initial', fmt(q.initial_budget_seconds));
    setText('quota-added', fmt(q.added_budget_seconds));
    setText('quota-budget', fmt(q.budget_seconds));
    setText('quota-used', fmt(q.used_seconds));
    setText('quota-remaining', fmt(q.remaining_seconds));
    var remainingEl = document.getElementById('quota-remaining');
    if (remainingEl) remainingEl.classList.toggle('metric-bad', q.remaining_seconds <= 0);
    setText('quota-deficit', fmt(q.deficit_seconds));
    var deficitEl = document.getElementById('quota-deficit');
    if (deficitEl) deficitEl.classList.toggle('metric-bad', q.deficit_seconds > 0);

    var statusEl = document.getElementById('quota-status');
    if (statusEl) {
      statusEl.textContent = QUOTA_STATUS[q.status] || q.status;
      statusEl.className = 'quota-status status-' + q.status;
    }
    var waitingEl = document.getElementById('quota-waiting');
    if (waitingEl) {
      if (q.waiting_steps && q.waiting_steps.length) {
        var msg = '等待加额的步骤：' + q.waiting_steps.join('、');
        if (q.topup_to_resume_seconds) {
          msg += '；至少再追加 ' + Number(q.topup_to_resume_seconds).toFixed(3) + ' s 才能让余额转正';
        }
        waitingEl.textContent = msg;
      } else {
        waitingEl.textContent = '';
      }
    }
  }

  function updateSteps(build) {
    build.steps.forEach(function (s) {
      var row = document.getElementById('step-' + s.name);
      if (!row) return;
      var badge = row.querySelector('[data-field="state"]');
      if (badge) {
        badge.textContent = STEP_LABELS[s.state] || s.state;
        badge.className = 'badge state-' + s.state;
      }
      var slot = row.querySelector('[data-field="slot"]');
      if (slot) slot.textContent = s.slot_id || '—';
      var exit = row.querySelector('[data-field="exit"]');
      if (exit) exit.textContent = (s.exit_code === null || s.exit_code === undefined) ? '—' : s.exit_code;
      var charge = row.querySelector('[data-field="charge"]');
      if (charge) charge.textContent = fmt(s.charge_seconds) + ' s';
    });
  }

  function updatePool(pool) {
    var list = document.getElementById('pool-slots');
    if (!list) return;
    var items = pool.occupants.map(function (occ) {
      return '<li class="slot busy">工位 ' + occ.slot + ' · 构建 <code>' + occ.build_id + '</code></li>';
    });
    for (var i = 0; i < pool.available; i++) {
      items.push('<li class="slot free">空闲工位</li>');
    }
    list.innerHTML = items.join('');
    setText('pool-summary', '工位 ' + pool.in_use + ' / ' + pool.capacity + ' 占用，空闲 ' + pool.available);
  }

  var polling = true;
  var reloadScheduled = false;
  function poll() {
    if (!polling) return;
    fetch('/api/state')
      .then(function (r) { return r.json(); })
      .then(function (state) {
        var build = state.builds.filter(function (b) { return b.id === buildId; })[0];
        if (!build) return;
        updateQuota(build.quota);
        updateSteps(build);
        updatePool(state.pool);
        var badge = document.getElementById('build-state-badge');
        if (badge) {
          badge.textContent = BUILD_LABELS[build.state] || build.state;
          badge.className = 'badge state-' + build.state;
        }
        if (build.state !== 'running') {
          polling = false;
          // 结束态重载一次，显示下载链接/加额表单的最终可见性。
          if (!reloadScheduled) {
            reloadScheduled = true;
            setTimeout(function () { location.reload(); }, 600);
          }
        }
      })
      .catch(function () { /* 忽略单次轮询失败 */ });
  }

  setInterval(poll, 1000);
})();
