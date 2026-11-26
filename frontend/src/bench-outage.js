import {request} from './api.js';
import {el} from './dom.js';
import {status} from './widgets.js';

// 工台停用报停 + 整批重排试排/确认。挂在“承诺票与工台日程”页。
export async function benchOutage(root, role, onChanged) {
  const reviewer = role === 'reviewer';
  const notice = status('');
  const result = el('div', {class: 'outage-result', 'aria-live': 'polite'});

  const startInput = el('input', {name: 'start_day', type: 'text', placeholder: 'YYYY-MM-DD',
    'aria-label': '停用起 开始日', value: nextWeek(1)});
  const endInput = el('input', {name: 'end_day', type: 'text', placeholder: 'YYYY-MM-DD',
    'aria-label': '停用止 结束日', value: nextWeek(2)});
  const deadlineInput = el('input', {name: 'deadline_day', type: 'text', placeholder: 'YYYY-MM-DD',
    'aria-label': '重排截止日', value: addDays(nextWeek(1), 9)});
  const benchSelect = el('select', {name: 'bench', 'aria-label': '停用工台'});
  benchSelect.append(el('option', {value: ''}, '全部工台（A/B 都封）'));
  benchSelect.append(el('option', {value: 'BENCH-A'}, 'BENCH-A'));
  benchSelect.append(el('option', {value: 'BENCH-B'}, 'BENCH-B'));

  let lastPlan = null;

  function setNotice(message, variant) {
    notice.textContent = message || '';
    notice.className = 'status ' + (variant || '');
  }

  function payload() {
    return {
      start_day: startInput.value.trim(),
      end_day: endInput.value.trim(),
      deadline_day: deadlineInput.value.trim(),
      bench: benchSelect.value || null,
    };
  }

  function comparisonTable(plan) {
    const cols = [
      ['code', '票号'], ['piece', '饰件'],
      ['original_bench', '原工台'], ['original_start_day', '原开工日'], ['original_end_day', '原交期'],
      ['bench', '拟排工台'], ['start_day', '拟开工日'], ['end_day', '拟排完工日'],
      ['lateText', '是否晚交'], ['delay_days', '拖期天数'],
    ];
    const rows = plan.items.map(item => ({
      ...item,
      lateText: item.late ? ('晚交 ' + (item.delay_days ?? '') + ' 天') : '不晚交',
      delay_days: item.delay_days ?? 0,
    }));
    return el('div', {class: 'scroll compare-scroll'},
      el('table', {class: 'compare-table', 'aria-label': '原交期与拟排日期对照表'},
        el('caption', {}, '原交期与拟排日期对照'),
        el('thead', {}, el('tr', {}, cols.map(([, label]) => el('th', {scope: 'col'}, label)))),
        el('tbody', {}, rows.map(r => el('tr', {class: r.late ? 'is-late' : ''},
          cols.map(([key]) => el('td', {}, display(r[key]))))))));
  }

  function display(value) {
    if (value === null || value === undefined || value === '') return '—';
    if (typeof value === 'boolean') return value ? '是' : '否';
    return String(value);
  }

  function renderPlan(plan, opts = {}) {
    lastPlan = plan;
    result.replaceChildren();
    if (opts.recomputed) {
      result.append(status('日程基准已变化，已按最新签票整批重算，请核对新的拟排日期后再次确认。', 'error'));
    }
    if (!plan.items || !plan.items.length) {
      result.append(el('p', {class: 'status ok'}, '没有受停用影响的现行票，无需重排；停用日已封住新签与改签。'));
      return;
    }
    const metric = el('p', {class: 'plan-metrics'},
      '受影响 ', String(plan.items.length), ' 张 · 晚交件数 ',
      strong(String(plan.late_count ?? '—')), ' · 总拖期 ',
      strong(String(plan.total_delay_days ?? '—')), ' 天');
    result.append(metric, comparisonTable(plan));

    if (!plan.feasible) {
      result.append(el('p', {class: 'status error', role: 'alert'},
        '排不齐：截止日内无法为全部受影响票找到连续空档，保留原票（原票全部保留，不做切换）。'));
      return;
    }
    if (!reviewer) {
      result.append(el('p', {class: 'status'}, '只读视角：试排结果如上，确认切换由复核员执行。'));
      return;
    }
    const confirmBtn = el('button', {type: 'button', class: 'confirm-batch'}, '排齐确认 · 整批一次性切换');
    const confirmNotice = status('');
    confirmBtn.addEventListener('click', async () => {
      confirmBtn.disabled = true;
      confirmNotice.className = 'status';
      confirmNotice.textContent = '正在锁内复核并整批切换…';
      try {
        const data = await request('/promise_tickets/confirm-reschedule', {
          basis: plan.basis,
          deadline_day: plan.deadline_day,
          batch_code: plan.batch_code,
          items: plan.items.map(i => ({
            code: i.code, new_code: i.new_code, bench: i.bench, start_day: i.start_day,
            original_start_day: i.original_start_day, original_end_day: i.original_end_day,
            original_bench: i.original_bench,
          })),
        });
        confirmNotice.textContent = `已整批切换 ${data.switched ?? data.count ?? ''} 张票，停用日照旧封住。`;
        confirmNotice.classList.add('ok');
        result.replaceChildren(confirmNotice);
        await refreshClosures();
        if (onChanged) await onChanged();
      } catch (error) {
        confirmNotice.textContent = error.message;
        confirmNotice.classList.add('error');
        if (String(error.message).includes('重算')) {
          try {
            const fresh = await request('/promise_tickets/plan-reschedule', payload());
            renderPlan(fresh, {recomputed: true});
          } catch (e2) {
            result.append(status(e2.message, 'error'));
          }
        }
      } finally {
        confirmBtn.disabled = false;
      }
    });
    result.append(el('div', {class: 'confirm-row'}, confirmBtn, confirmNotice));
  }

  async function runPlan(andReport) {
    setNotice('');
    const body = payload();
    if (!body.start_day || !body.end_day || !body.deadline_day) {
      setNotice('请填齐停用起止日和重排截止日（YYYY-MM-DD）。', 'error');
      return;
    }
    try {
      if (andReport) {
        await request('/bench_closures/report', body);
        await refreshClosures();
        if (onChanged) await onChanged();
      }
      const plan = await request('/promise_tickets/plan-reschedule', body);
      renderPlan(plan);
    } catch (error) {
      setNotice(error.message, 'error');
    }
  }

  const reportBtn = el('button', {type: 'submit'}, '报停并试排');
  const planBtn = el('button', {type: 'button', class: 'quiet'}, '只整批试排 / 重算');
  planBtn.addEventListener('click', () => runPlan(false));
  const form = el('form', {class: 'outage-form'},
    el('div', {class: 'fields'},
      field('停用起（开始日）', startInput), field('停用止（结束日）', endInput),
      field('重排截止日', deadlineInput), field('停用工台（可不选＝全部）', benchSelect)),
    el('div', {class: 'outage-actions'}, reportBtn, planBtn),
    notice);
  form.addEventListener('submit', e => { e.preventDefault(); runPlan(true); });

  const closureList = el('div', {class: 'closure-list', 'aria-label': '已报停的停用区间'});
  async function refreshClosures() {
    closureList.replaceChildren();
    try {
      const rows = await request('/bench_closures');
      if (!rows.length) {
        closureList.append(el('p', {}, '尚未报停工台停用日。'));
        return;
      }
      closureList.append(el('h3', {}, '已报停的停用区间（照旧封住）'));
      rows.filter(r => r.state === '生效').forEach(r => closureList.append(
        el('span', {class: 'closure-chip'},
          `${r.bench || '全部工台'} · 停用 ${r.start_day} 至 ${r.end_day} · 截止 ${r.deadline_day}`)));
    } catch { /* 列表失败不阻塞表单 */ }
  }

  const section = el('section', {class: 'bench-outage', 'aria-label': '工台停用与整批重排'},
    el('h2', {}, '工台停用 · 报停与整批重排'),
    el('p', {class: 'intro'}, '班长在工台日程页面填停用起止日和重排截止日。报停后新签和改签都避开停用日；'
      + '按各票原预测工期上限（P80）给受影响的票在截止日内找连续空档，先让晚交件数最少，再让总拖期最短。'),
    reviewer ? form : el('p', {class: 'status'}, '只读视角：停用报停与确认切换由复核员（班长）操作。'),
    closureList,
    result);

  // 插到工台占用图之后；没有占用图就插到标题之后或根末尾。
  const cal = root.querySelector('.bench-calendar');
  if (cal) {
    cal.after(section);
  } else {
    const title = root.querySelector('.title');
    if (title) title.after(section);
    else root.append(section);
  }
  await refreshClosures();
  return section;
}

function field(label, input) {
  return el('label', {}, el('span', {}, label), input);
}
function strong(text) { return el('strong', {}, text); }

function toISO(d) { return d.toISOString().slice(0, 10); }
function nextWeek(daysAhead) {
  const d = new Date('2026-11-26T12:00:00Z');
  d.setUTCDate(d.getUTCDate() + daysAhead);
  return toISO(d);
}
function addDays(iso, n) {
  const d = new Date(iso + 'T12:00:00Z');
  d.setUTCDate(d.getUTCDate() + n);
  return toISO(d);
}
