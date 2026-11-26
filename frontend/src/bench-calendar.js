import {request} from './api.js';
import {el} from './dom.js';

function isoDates(start, end) {
  const values = [];
  let day = new Date(start + 'T12:00:00Z');
  const last = new Date(end + 'T12:00:00Z');
  while (day <= last && values.length < 64) {
    values.push(day.toISOString().slice(0,10));
    day.setUTCDate(day.getUTCDate() + 1);
  }
  return values;
}

export async function benchCalendar(root) {
  const [rows, closures] = await Promise.all([
    request('/promise_tickets'),
    request('/bench_closures').catch(() => []),
  ]);
  const active = rows.filter(row => row.state === '现行').sort((a,b) => a.start_day.localeCompare(b.start_day));
  const closed = (closures || []).filter(c => c.state === '生效');
  const closedDays = new Map(); // iso -> label
  for (const c of closed) {
    for (const day of isoDates(c.start_day, c.end_day)) {
      const scope = c.bench || 'ALL';
      if (!closedDays.has(day)) closedDays.set(day, new Set());
      closedDays.get(day).add(scope);
    }
  }

  const strip = el('section',{class:'bench-calendar','aria-label':'工台占用图'},
    el('h2',{},'两座工台的现行占用与停用日'));
  for (const bench of ['BENCH-A','BENCH-B']) {
    const tickets = active.filter(row => row.bench === bench);
    const benchClosed = closed.filter(c => !c.bench || c.bench === bench);
    const blockedCells = [...closedDays.entries()]
      .filter(([, scopes]) => scopes.has('ALL') || scopes.has(bench))
      .map(([day]) => el('i',{class:'closed-day', title:'停用日 '+day, 'aria-label':'停用日 '+day}));
    strip.append(el('div',{class:'bench-row'},el('h3',{},bench),
      benchClosed.length ? el('div',{class:'closure-blocks'}, benchClosed.map(c =>
        el('span',{class:'closure-range', title:'重排截止 '+c.deadline_day},
          '停用 '+c.start_day+' 至 '+c.end_day))) : null,
      tickets.length ? tickets.map(row => {
        const dates = isoDates(row.start_day,row.end_day);
        return el('article',{class:'ticket-block'},el('strong',{},row.code + ' · '+row.piece),
          el('p',{},row.start_day+' 至 '+row.end_day),
          el('div',{class:'occupied','aria-label':dates.length+' 天占用'},dates.map(day =>
            el('i',{class: closedDays.has(day) ? 'hit-closed' : '', title:day,'aria-hidden':'true'}))));
      }) : el('p',{},'尚无承诺票。'),
      blockedCells.length ? el('div',{class:'occupied closed-track','aria-label':'停用日'}, blockedCells) : null));
  }
  const old = root.querySelector('.bench-calendar');
  if (old) old.replaceWith(strip);
  else {
    const title = root.querySelector('.title');
    if (title) title.after(strip);
    else root.prepend(strip);
  }
  return strip;
}
