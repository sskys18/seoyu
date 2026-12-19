(() => {
  'use strict';

  const root = document.getElementById('analytics');
  const dataNode = document.getElementById('usage-data');
  if (!root || !dataNode || root.dataset.usageDashboard === 'ready') return;
  root.dataset.usageDashboard = 'ready';

  const escapeText = value => String(value ?? '');
  const finite = value => typeof value === 'number' && Number.isFinite(value);
  const amount = value => finite(value) && value >= 0;
  const count = value => Number.isInteger(value) && value >= 0;
  const validDay = value => {
    if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
    const date = new Date(`${value}T00:00:00Z`);
    return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value;
  };
  const componentNames = ['input', 'output', 'cacheRead', 'cacheWrite'];
  const componentLabels = {
    input: 'Input',
    output: 'Output',
    cacheRead: 'Cache read',
    cacheWrite: 'Cache write'
  };
  const modelPalette = [
    '#2878b5', '#cf6a26', '#23866b', '#a34a79', '#7658a5',
    '#a17a17', '#2e8291', '#b34c43', '#526fa4', '#62863a'
  ];

  function normalizeComponents(value, integerOnly) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
    const result = {};
    for (const key of componentNames) {
      const item = value[key];
      if (!amount(item) || (integerOnly && !Number.isInteger(item))) return null;
      result[key] = item;
    }
    return result;
  }

  function cleanString(value) {
    return typeof value === 'string' ? value.trim() : '';
  }

  function normalizeRow(row) {
    if (!row || typeof row !== 'object' || !validDay(row.day) || !['Mac', 'OCI'].includes(row.platform)) return null;
    const startDay = validDay(row.startDay) ? row.startDay : null;
    const endDay = validDay(row.endDay) ? row.endDay : null;
    const end = typeof row.end === 'string' && /^([01]\d|2[0-3]):[0-5]\d$/.test(row.end) ? row.end : null;
    return {
      day: row.day,
      platform: row.platform,
      surface: cleanString(row.surface),
      model: cleanString(row.model),
      project: typeof row.project === 'string' && row.project.trim() ? row.project.trim() : null,
      session: typeof row.session === 'string' && row.session.trim() ? row.session.trim() : null,
      end,
      how: typeof row.how === 'string' && row.how.trim() ? row.how.trim() : null,
      cost: amount(row.cost) ? row.cost : null,
      tokens: amount(row.tokens) ? row.tokens : null,
      hours: amount(row.hours) ? row.hours : null,
      requests: count(row.requests) ? row.requests : null,
      calls: count(row.calls) ? row.calls : null,
      parts: normalizeComponents(row.parts, false),
      counts: normalizeComponents(row.counts, true),
      savings: finite(row.savings) ? row.savings : null,
      itemized: count(row.itemized) ? row.itemized : null,
      measured: count(row.measured) ? row.measured : null,
      priced: count(row.priced) ? row.priced : null,
      missingCost: count(row.missingCost) ? row.missingCost : null,
      startDay,
      endDay
    };
  }

  let payload;
  try {
    payload = JSON.parse(dataNode.textContent || '');
  } catch (_) {
    showFailure('Usage data is not valid JSON.');
    return;
  }
  if (!payload || typeof payload !== 'object' || !validDay(payload.today) || !Array.isArray(payload.rows)) {
    showFailure('Usage data is missing a valid KST date or row list.');
    return;
  }

  const today = payload.today;
  const minimumDay = shiftDay(today, -29);
  const rows = payload.rows.map(normalizeRow).filter(Boolean);
  const state = {
    range: '7d',
    start: shiftDay(today, -6),
    end: today,
    platform: 'All',
    metric: 'cost',
    modelSort: 'tokens',
    projectSort: 'hours',
    selectedModel: null,
    selectedProject: null,
    selectedProjectDay: null,
    drilldownDate: null
  };

  const shell = document.createElement('div');
  shell.className = 'usage-dashboard';
  const controls = document.createElement('div');
  controls.className = 'usage-controls';
  controls.setAttribute('aria-label', 'Usage filters');
  const rangeRow = document.createElement('div');
  rangeRow.className = 'usage-control-row';
  const rangeGroup = document.createElement('div');
  rangeGroup.className = 'usage-control-group';
  rangeGroup.setAttribute('role', 'group');
  rangeGroup.setAttribute('aria-label', 'Date range');
  const rangeButtons = new Map();
  for (const [value, label] of [['today', 'Today'], ['7d', '7D'], ['30d', '30D'], ['custom', 'Custom']]) {
    const button = makeButton(label, 'usage-choice', () => {
      state.range = value;
      if (value === 'today') {
        state.start = today;
        state.end = today;
      } else if (value === '7d') {
        state.start = shiftDay(today, -6);
        state.end = today;
      } else if (value === '30d') {
        state.start = shiftDay(today, -29);
        state.end = today;
      }
      dateFrom.value = state.start;
      dateTo.value = state.end;
      state.drilldownDate = null;
      renderAll();
    });
    button.setAttribute('aria-pressed', String(value === state.range));
    rangeButtons.set(value, button);
    rangeGroup.append(button);
  }
  rangeRow.append(rangeGroup);

  const customDates = document.createElement('div');
  customDates.className = 'usage-custom-dates';
  const dateFrom = document.createElement('input');
  dateFrom.type = 'date';
  dateFrom.setAttribute('aria-label', 'Custom range start date');
  dateFrom.value = state.start;
  dateFrom.min = minimumDay;
  dateFrom.max = today;
  const dateFromLabel = document.createElement('label');
  dateFromLabel.className = 'usage-date-field';
  dateFromLabel.append(text('span', 'From'), dateFrom);
  const dateTo = document.createElement('input');
  dateTo.type = 'date';
  dateTo.setAttribute('aria-label', 'Custom range end date');
  dateTo.value = state.end;
  dateTo.min = minimumDay;
  dateTo.max = today;
  const dateToLabel = document.createElement('label');
  dateToLabel.className = 'usage-date-field';
  dateToLabel.append(text('span', 'To'), dateTo);
  customDates.append(dateFromLabel, dateToLabel);
  rangeRow.append(customDates);

  const platformRow = document.createElement('div');
  platformRow.className = 'usage-control-row';
  const platformGroup = document.createElement('div');
  platformGroup.className = 'usage-control-group';
  platformGroup.setAttribute('role', 'group');
  platformGroup.setAttribute('aria-label', 'Platform');
  const platformButtons = new Map();
  for (const platform of ['All', 'Mac', 'OCI']) {
    const button = makeButton(platform, 'usage-choice', () => {
      state.platform = platform;
      state.drilldownDate = null;
      renderAll();
    });
    button.setAttribute('aria-pressed', String(platform === state.platform));
    platformButtons.set(platform, button);
    platformGroup.append(button);
  }
  const rangeDescription = document.createElement('p');
  rangeDescription.className = 'usage-range-description';
  rangeDescription.setAttribute('aria-live', 'polite');
  platformRow.append(platformGroup);
  controls.append(rangeRow, platformRow, rangeDescription);

  const tabNav = document.createElement('nav');
  tabNav.className = 'usage-tabs';
  tabNav.setAttribute('aria-label', 'Usage dashboard views');
  const panels = new Map();
  const panelContents = new Map();
  for (const [key, label] of [
    ['overview', 'Overview'], ['models', 'Models'], ['projects', 'Projects'], ['efficiency', 'Efficiency']
  ]) {
    const link = document.createElement('a');
    link.href = `#${key}`;
    link.textContent = label;
    link.dataset.view = key;
    link.addEventListener('click', event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      history.pushState(null, '', link.hash);
      renderAll();
    });
    tabNav.append(link);
    const panel = document.createElement('section');
    panel.className = 'usage-panel';
    panel.id = key;
    panel.setAttribute('aria-label', label);
    const heading = document.createElement('h2');
    heading.textContent = label;
    const content = document.createElement('div');
    content.className = 'usage-panel-content';
    panel.append(heading, content);
    if (key === 'efficiency') {
      const notes = document.createElement('div');
      notes.className = 'usage-weekly-reference';
      const noteLabel = document.createElement('p');
      noteLabel.className = 'usage-note-label';
      noteLabel.textContent = 'Fixed reference: Mac seven-day summary, independent of the selected range and platform filter.';
      notes.append(noteLabel);
      const weeklyNotes = document.getElementById('weekly-notes');
      if (weeklyNotes) notes.append(weeklyNotes);
      panel.append(notes);
    }
    panels.set(key, panel);
    panelContents.set(key, content);
    shell.append(panel);
  }

  root.replaceChildren(shell);
  root.insertBefore(controls, shell);
  root.insertBefore(tabNav, controls);

  dateFrom.addEventListener('change', applyCustomDates);
  dateTo.addEventListener('change', applyCustomDates);
  window.addEventListener('hashchange', renderAll);
  renderAll();

  function showFailure(message) {
    const notice = document.createElement('p');
    notice.className = 'usage-error';
    notice.setAttribute('role', 'alert');
    notice.textContent = message;
    root.replaceChildren(notice);
  }

  function makeButton(label, className, onClick) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = className;
    button.textContent = label;
    button.addEventListener('click', onClick);
    return button;
  }

  function applyCustomDates() {
    state.range = 'custom';
    state.start = dateFrom.value;
    state.end = dateTo.value;
    state.drilldownDate = null;
    renderAll();
  }

  function shiftDay(day, delta) {
    if (!validDay(day)) return '';
    const date = new Date(`${day}T00:00:00Z`);
    date.setUTCDate(date.getUTCDate() + delta);
    return date.toISOString().slice(0, 10);
  }

  function daySpan(start, end) {
    if (!validDay(start) || !validDay(end) || start > end || end > today) return [];
    const days = [];
    for (let day = start; day <= end; day = shiftDay(day, 1)) days.push(day);
    return days;
  }

  function dayLabel(day, withYear) {
    if (!validDay(day)) return 'Unknown date';
    const date = new Date(`${day}T00:00:00Z`);
    return new Intl.DateTimeFormat('en', {
      month: 'short', day: 'numeric', ...(withYear ? { year: 'numeric' } : {}), timeZone: 'UTC'
    }).format(date);
  }

  function exactNumber(value) {
    return new Intl.NumberFormat('en-US', { maximumFractionDigits: 6 }).format(value);
  }

  function compactNumber(value) {
    return new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 }).format(value);
  }

  function currency(value) {
    if (value !== 0 && Math.abs(value) < .01) return value < 0 ? '−<$0.01' : '<$0.01';
    return new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD'}).format(value);
  }

  function preciseCurrency(value) {
    return `$${exactNumber(value)}`;
  }

  function metricFormat(metric, value) {
    if (value === null || !finite(value)) return 'Unavailable';
    if (metric === 'cost' || metric === 'savings') return currency(value);
    if (metric === 'hours') return `${new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 }).format(value)} h`;
    if (metric === 'hit') return `${(value * 100).toFixed(1)}%`;
    if (metric === 'share') return `${(value * 100).toFixed(1)}%`;
    return compactNumber(value);
  }

  function detailedValue(metric, value) {
    if (value === null || !finite(value)) return 'Unavailable';
    if (metric === 'cost' || metric === 'savings') return preciseCurrency(value);
    if (metric === 'hours') return `${exactNumber(value)} h`;
    if (metric === 'hit' || metric === 'share') return `${(value * 100).toFixed(3)}%`;
    return exactNumber(value);
  }

  function valueNode(metric, value, title, className) {
    const node = document.createElement('span');
    node.className = className || 'usage-value';
    node.textContent = metricFormat(metric, value);
    if (value !== null && finite(value)) node.title = detailedValue(metric, value);
    return node;
  }

  function metricRowsForDay(day, platform) {
    return rows.filter(row => row.day === day && row.platform === platform);
  }

  function scopedRows(sourceRows = rows) {
    return sourceRows.filter(row => state.platform === 'All' || row.platform === state.platform);
  }

  function dataRows(sourceRows) {
    return sourceRows.filter(row => row.model !== '');
  }

  function platformRowsForMetric(day, platform, metric) {
    const dayRows = metricRowsForDay(day, platform);
    if (metric === 'hours' || metric === 'requests') {
      if (platform !== 'Mac') return { observed: false, value: null, complete: false, supported: false };
      const sessionRows = dayRows.filter(row => row.model === '');
      const values = sessionRows.map(row => row[metric]).filter(value => value !== null);
      return {
        observed: sessionRows.length > 0,
        value: values.length ? values.reduce((sum, value) => sum + value, 0) : null,
        complete: sessionRows.length > 0 && values.length > 0,
        supported: true
      };
    }
    const usageRows = dataRows(dayRows);
    const missingRows = usageRows.filter(row => row[metric] === null);
    const values = usageRows.map(row => row[metric]).filter(value => value !== null);
    const missingCost = usageRows.reduce((sum, row) => sum + (row.missingCost || 0), 0);
    const costCoverageKnown = metric !== 'cost' || usageRows.every(row => row.missingCost !== null);
    const value = values.length ? values.reduce((sum, item) => sum + item, 0) : null;
    return {
      observed: usageRows.length > 0,
      value,
      complete: usageRows.length > 0 && missingRows.length === 0 && costCoverageKnown && (metric !== 'cost' || missingCost === 0),
      supported: true
    };
  }

  function metricForDay(day, metric, platform = state.platform) {
    if ((metric === 'hours' || metric === 'requests') && platform === 'OCI') {
      return { observed: false, value: null, complete: false, supported: false, partial: false };
    }
    const platforms = metric === 'hours' || metric === 'requests'
      ? ['Mac']
      : platform === 'All' ? ['Mac', 'OCI'] : [platform];
    const values = platforms.map(name => platformRowsForMetric(day, name, metric));
    const known = values.map(item => item.value).filter(value => value !== null);
    const observed = values.some(item => item.observed);
    const complete = values.length > 0 && values.every(item => item.complete) && day < today;
    return {
      observed,
      value: known.length ? known.reduce((sum, value) => sum + value, 0) : null,
      complete,
      supported: true,
      partial: observed && day === today,
      coveredPlatforms: values.filter(item => item.complete).length,
      platformCount: values.length
    };
  }

  function rangeMetric(metric, days = currentDays()) {
    if ((metric === 'hours' || metric === 'requests') && state.platform === 'OCI') {
      return { value: null, complete: false, supported: false, days: [], knownDays: 0, completeDays: 0 };
    }
    if (!days.length) return { value: null, complete: false, supported: true, days: [], knownDays: 0, completeDays: 0 };
    const daily = days.map(day => ({ day, ...metricForDay(day, metric) }));
    const known = daily.filter(item => item.value !== null);
    return {
      value: known.length ? known.reduce((sum, item) => sum + item.value, 0) : null,
      complete: daily.every(item => item.complete),
      supported: true,
      days: daily,
      knownDays: known.length,
      completeDays: daily.filter(item => item.complete).length,
      observedDays: daily.filter(item => item.observed).length
    };
  }

  function currentDays() {
    return daySpan(state.start, state.end);
  }

  function hasInvalidRange() {
    return !validDay(state.start) || !validDay(state.end) || state.start < minimumDay || state.end < minimumDay ||
      state.start > state.end || state.end > today;
  }

  function describeRange() {
    if (hasInvalidRange()) return 'Choose a KST date range within the retained 30 days.';
    const days = currentDays();
    const dates = days.length === 1
      ? `${dayLabel(days[0], true)} KST`
      : `${dayLabel(days[0], true)} to ${dayLabel(days[days.length - 1], true)} KST`;
    return `${dates} · ${state.platform} · ${days.length} calendar ${days.length === 1 ? 'day' : 'days'}`;
  }

  function metricSubtext(result, metric) {
    if (!result.supported) return 'Not available for OCI';
    if (result.value === null) return 'Unavailable for this range';
    if (result.complete) return `${result.knownDays} of ${result.days.length} dates covered`;
    const known = `${result.knownDays} of ${result.days.length} dates have values`;
    const todayText = result.days.some(item => item.day === today) ? ' · today is partial' : '';
    return `Known subtotal · ${known}${todayText}`;
  }

  function append(parent, ...children) {
    for (const child of children) if (child) parent.append(child);
    return parent;
  }

  function text(tag, value, className) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.textContent = escapeText(value);
    return node;
  }

  function block(title, className, note) {
    const section = document.createElement('section');
    section.className = `usage-block${className ? ` ${className}` : ''}`;
    const heading = document.createElement('h3');
    heading.textContent = title;
    section.append(heading);
    if (note) section.append(text('p', note, 'usage-muted'));
    return section;
  }

  function metricCard(label, metric, result, note) {
    const card = document.createElement('article');
    card.className = 'usage-kpi';
    card.append(text('p', label, 'usage-kpi-label'));
    const display = document.createElement('strong');
    display.className = 'usage-kpi-value';
    if (!result.supported) {
      display.textContent = 'N/A';
      display.title = 'Not available for OCI';
    } else if (result.value === null) {
      display.textContent = result.noSample ? 'No eligible tokens' : 'Unavailable';
    } else {
      display.textContent = metricFormat(metric, result.value);
      display.title = detailedValue(metric, result.value);
    }
    if (result.value !== null && result.supported) {
      const details = document.createElement('details');
      const summary = document.createElement('summary');
      summary.append(display);
      details.append(summary, text('small', `Exact: ${display.title}`));
      card.append(details);
    } else card.append(display);
    card.append(text('p', note || metricSubtext(result, metric), 'usage-kpi-note'));
    return card;
  }

  function calculateRate(sourceRows, coverageDays = null) {
    const usage = dataRows(sourceRows);
    const knownRows = usage.filter(row => row.counts !== null);
    if (!usage.length || !knownRows.length) return { value: null, known: knownRows.length, rows: usage.length, read: null, incoming: null, noSample: false };
    const read = knownRows.reduce((sum, row) => sum + row.counts.cacheRead, 0);
    const incoming = knownRows.reduce((sum, row) => sum + row.counts.input + row.counts.cacheRead + row.counts.cacheWrite, 0);
    const coverage = coverageDays === null || countCoverage(coverageDays);
    const complete = knownRows.length === usage.length && coverage;
    return {
      value: incoming > 0 ? read / incoming : null,
      knownValue: incoming > 0 ? read / incoming : null,
      known: knownRows.length,
      rows: usage.length,
      read,
      incoming,
      complete,
      coverage,
      noSample: complete && incoming === 0
    };
  }

  function countCoverage(days) {
    if (!days.length) return false;
    const platforms = state.platform === 'All' ? ['Mac', 'OCI'] : [state.platform];
    return days.every(day => platforms.every(platform => {
      const usage = dataRows(metricRowsForDay(day, platform));
      return usage.length > 0 && usage.every(row => row.counts !== null);
    }));
  }

  function rateForDay(day, platform = state.platform) {
    const platforms = platform === 'All' ? ['Mac', 'OCI'] : [platform];
    const parts = platforms.map(name => {
      const usage = dataRows(metricRowsForDay(day, name));
      const measured = usage.filter(row => row.counts !== null);
      const read = measured.reduce((sum, row) => sum + (row.counts ? row.counts.cacheRead : 0), 0);
      const incoming = measured.reduce((sum, row) => sum + (row.counts ? row.counts.input + row.counts.cacheRead + row.counts.cacheWrite : 0), 0);
      return { usage, measured, read, incoming, complete: usage.length > 0 && measured.length === usage.length };
    });
    const allUsage = parts.reduce((sum, part) => sum + part.usage.length, 0);
    const allMeasured = parts.reduce((sum, part) => sum + part.measured.length, 0);
    const read = parts.reduce((sum, part) => sum + part.read, 0);
    const incoming = parts.reduce((sum, part) => sum + part.incoming, 0);
    const complete = parts.every(part => part.complete);
    return {
      value: incoming > 0 ? read / incoming : null,
      read,
      incoming,
      complete,
      knownRows: allMeasured,
      totalRows: allUsage,
      partial: day === today,
      noSample: complete && incoming === 0
    };
  }

  function aggregateField(sourceRows, field, requirePriced) {
    const relevant = sourceRows;
    const known = relevant.map(row => row[field]).filter(value => value !== null && finite(value));
    const missingPrice = requirePriced ? relevant.reduce((sum, row) => sum + (row.missingCost || 0), 0) : 0;
    const priceCoverageKnown = !requirePriced || relevant.every(row => row.missingCost !== null);
    return {
      value: known.length ? known.reduce((sum, value) => sum + value, 0) : null,
      complete: relevant.length > 0 && known.length === relevant.length && priceCoverageKnown && missingPrice === 0,
      rows: relevant.length,
      knownRows: known.length,
      missingPrice
    };
  }

  function sumComponent(sourceRows, property, component) {
    const relevant = dataRows(sourceRows);
    const known = relevant.filter(row => row[property] !== null);
    if (!known.length) return { value: null, complete: false, knownRows: 0, rows: relevant.length };
    const value = known.reduce((sum, row) => sum + row[property][component], 0);
    return { value, complete: known.length === relevant.length, knownRows: known.length, rows: relevant.length };
  }

  function rangeRows() {
    const selected = new Set(currentDays());
    return scopedRows().filter(row => selected.has(row.day));
  }

  function modelGroups(sourceRows = rangeRows()) {
    const groups = new Map();
    for (const row of dataRows(sourceRows)) {
      if (!groups.has(row.model)) groups.set(row.model, []);
      groups.get(row.model).push(row);
    }
    return [...groups.entries()].map(([name, items]) => ({ name, rows: items }));
  }

  function projectGroups(sourceRows = rangeRows()) {
    const groups = new Map();
    for (const row of sourceRows) {
      if (!row.project) continue;
      if (!groups.has(row.project)) groups.set(row.project, []);
      groups.get(row.project).push(row);
    }
    return [...groups.entries()].map(([name, items]) => ({ name, rows: items }));
  }

  function rowMetricForGroup(groupRows, field) {
    const data = field === 'hours' || field === 'requests'
      ? groupRows.filter(row => row.platform === 'Mac' && row.model === '')
      : dataRows(groupRows);
    return aggregateField(data, field, field === 'cost');
  }

  function modelShareTotals(groups) {
    const costs = groups.map(group => aggregateField(group.rows, 'cost', true).value).filter(value => value !== null);
    const tokens = groups.map(group => aggregateField(group.rows, 'tokens', false).value).filter(value => value !== null);
    return {
      cost: costs.length ? costs.reduce((sum, value) => sum + value, 0) : null,
      tokens: tokens.length ? tokens.reduce((sum, value) => sum + value, 0) : null
    };
  }

  function modelColor(name) {
    let hash = 0;
    for (const char of name) hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
    return modelPalette[hash % modelPalette.length];
  }

  function modelNameNode(name) {
    const line = document.createElement('span');
    line.className = 'usage-name-line';
    const swatch = document.createElement('span');
    swatch.className = 'usage-model-swatch';
    swatch.setAttribute('aria-hidden', 'true');
    swatch.style.setProperty('--usage-model-color', modelColor(name));
    append(line, swatch, text('span', name, 'usage-name'));
    return line;
  }

  function summaryMetric(label, metric, result) {
    const item = document.createElement('div');
    item.className = 'usage-summary-metric';
    item.append(text('span', label, 'usage-muted'));
    const value = text('strong', result.value === null ? 'Unavailable' : `${result.complete ? '' : '≥ '}${metricFormat(metric, result.value)}`);
    if (result.value !== null) value.title = detailedValue(metric, result.value);
    item.append(value);
    return item;
  }

  function renderAll() {
    const active = activeView();
    for (const [key, panel] of panels) {
      const visible = key === active;
      panel.hidden = !visible;
      panel.setAttribute('aria-hidden', String(!visible));
    }
    tabNav.querySelectorAll('a[data-view]').forEach(link => {
      const current = link.dataset.view === active;
      if (current) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });
    for (const [key, button] of rangeButtons) button.setAttribute('aria-pressed', String(key === state.range));
    for (const [key, button] of platformButtons) button.setAttribute('aria-pressed', String(key === state.platform));
    customDates.hidden = state.range !== 'custom';
    rangeDescription.textContent = describeRange();
    const invalid = hasInvalidRange();
    rangeDescription.classList.toggle('usage-range-error', invalid);
    root.classList.toggle('usage-range-invalid', invalid);
    if (invalid) {
      for (const content of panelContents.values()) content.replaceChildren(text('p', 'Choose a valid custom date range to view usage.', 'usage-empty'));
      return;
    }
    const render = {overview: renderOverview, models: renderModels, projects: renderProjects, efficiency: renderEfficiency};
    render[active](panelContents.get(active));
  }

  function activeView() {
    const hash = window.location.hash.slice(1).toLowerCase();
    if (hash === 'cache') return 'efficiency';
    return ['overview', 'models', 'projects', 'efficiency'].includes(hash) ? hash : 'overview';
  }

  function setView(view) {
    if (window.location.hash !== `#${view}`) window.location.hash = view;
    else renderAll();
  }

  function setDrilldownDate(day) {
    state.drilldownDate = day;
    if (activeView() !== 'overview') return setView('overview');
    if (activeView() !== 'overview') setView('overview');
    else renderOverview(panelContents.get('overview'));
  }

  function renderOverview(container) {
    container.replaceChildren();
    const days = currentDays();
    const kpis = document.createElement('div');
    kpis.className = 'usage-kpis';
    const cost = rangeMetric('cost', days);
    const tokens = rangeMetric('tokens', days);
    const hours = rangeMetric('hours', days);
    const hit = calculateRate(rangeRows(), days);
    kpis.append(
      metricCard('Cost', 'cost', cost),
      metricCard('Tokens', 'tokens', tokens),
      metricCard('Cache hit', 'hit', { value: hit.value, noSample: hit.noSample, supported: true, complete: hit.complete, knownDays: 0, days: [] },
        hit.value === null
          ? hit.noSample ? 'No cache-eligible tokens in covered rows' : `${hit.known} of ${hit.rows} model rows measured${hit.coverage === false ? ' · selected dates not fully covered' : ''}`
          : `${hit.known} of ${hit.rows} model rows measured`),
      metricCard('Active hours', 'hours', hours, state.platform === 'OCI' ? 'Mac sessions only' : metricSubtext(hours, 'hours'))
    );
    container.append(kpis);

    const trend = block('Daily trend', 'usage-trend-block', 'Select a metric, then choose any date for its breakdown. Unavailable dates remain gaps, not zeroes.');
    const metricPicker = document.createElement('div');
    metricPicker.className = 'usage-sort-controls';
    metricPicker.setAttribute('role', 'group');
    metricPicker.setAttribute('aria-label', 'Trend metric');
    for (const [key, label] of [['cost', 'Cost'], ['tokens', 'Tokens'], ['hours', 'Hours'], ['requests', 'Requests']]) {
      const button = makeButton(label, 'usage-sort-choice', () => {
        state.metric = key;
        renderOverview(container);
      });
      button.setAttribute('aria-pressed', String(state.metric === key));
      metricPicker.append(button);
    }
    trend.append(metricPicker);
    if ((state.metric === 'hours' || state.metric === 'requests') && state.platform === 'OCI') {
      trend.append(text('p', 'Hours and requests are Mac session measures and are not available for OCI.', 'usage-empty'));
    } else {
      const chart = renderTrend(currentDays(), state.metric);
      trend.append(chart);
    }
    container.append(trend);

    const tops = document.createElement('div');
    tops.className = 'usage-overview-lists';
    tops.append(renderTopModels(), renderTopProjects());
    container.append(tops);
    container.append(renderDayComparison());
    if (state.drilldownDate) container.append(renderDailyDrilldown(state.drilldownDate));
  }

  function renderTrend(days, metric) {
    const wrapper = document.createElement('div');
    wrapper.className = 'usage-chart-scroll';
    const chart = document.createElement('div');
    chart.className = 'usage-chart';
    chart.setAttribute('role', 'group');
    chart.setAttribute('aria-label', `${metric} by KST date`);
    const samples = days.map(day => ({ day, ...metricForDay(day, metric) }));
    const finiteValues = samples.map(item => item.value).filter(value => value !== null);
    const max = finiteValues.length ? Math.max(...finiteValues) : 0;
    for (const sample of samples) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = `usage-chart-day${sample.value === null ? ' is-unavailable' : ''}${sample.partial ? ' is-partial' : ''}${state.drilldownDate === sample.day ? ' is-selected' : ''}`;
      button.setAttribute('aria-label', `${dayLabel(sample.day, true)}: ${sample.value === null ? 'unavailable' : `${sample.complete ? '' : 'at least '}${detailedValue(metric, sample.value)}`}${sample.partial ? ', today is partial' : ''}. Open daily details.`);
      button.title = `${dayLabel(sample.day, true)} KST: ${sample.value === null ? 'Unavailable' : detailedValue(metric, sample.value)}${sample.partial ? ' (partial day)' : ''}`;
      const bar = document.createElement('span');
      bar.className = 'usage-chart-bar';
      const height = sample.value === null ? 0 : max > 0 ? Math.max(3, sample.value / max * 100) : 3;
      bar.style.setProperty('--usage-bar-height', `${height}%`);
      bar.setAttribute('aria-hidden', 'true');
      button.append(bar, text('span', sample.day.slice(-2), 'usage-chart-label'));
      button.addEventListener('click', () => setDrilldownDate(sample.day));
      chart.append(button);
    }
    wrapper.append(chart);
    const legend = text('p', 'Values show the reported total for that KST date. Hover or focus a bar for the precise value.', 'usage-chart-note');
    wrapper.append(legend);
    return wrapper;
  }

  function renderTopModels() {
    const section = block('Top models', 'usage-top-list', 'Ranked by known tokens in the selected range. Empty session rows are never model entries.');
    const groups = modelGroups();
    const totals = modelShareTotals(groups);
    groups.sort((a, b) => {
      const av = aggregateField(a.rows, 'tokens', false).value;
      const bv = aggregateField(b.rows, 'tokens', false).value;
      return (bv ?? -1) - (av ?? -1) || a.name.localeCompare(b.name);
    });
    if (!groups.length) return append(section, text('p', 'No model rows are available for this range.', 'usage-empty'));
    for (const group of groups.slice(0, 5)) {
      const button = makeButton('', 'usage-top-link', () => {
        state.selectedModel = group.name;
        setView('models');
      });
      const name = modelNameNode(group.name);
      const tokens = aggregateField(group.rows, 'tokens', false);
      const share = tokens.value !== null && totals.tokens > 0 ? tokens.value / totals.tokens : null;
      const meta = document.createElement('span');
      meta.className = 'usage-top-meta';
      meta.append(valueNode('tokens', tokens.value, 'Known tokens'));
      meta.append(text('span', share === null ? 'Share unavailable' : `${(share * 100).toFixed(1)}% share`, 'usage-muted'));
      button.append(name, meta);
      section.append(button);
    }
    return section;
  }

  function renderTopProjects() {
    const section = block('Top projects', 'usage-top-list', 'Mac project attribution in the selected range.');
    const groups = projectGroups().filter(group => group.rows.some(row => row.platform === 'Mac'));
    groups.sort((a, b) => {
      const av = aggregateField(a.rows.filter(row => row.model), 'tokens', false).value;
      const bv = aggregateField(b.rows.filter(row => row.model), 'tokens', false).value;
      const aHours = rowMetricForGroup(a.rows, 'hours').value;
      const bHours = rowMetricForGroup(b.rows, 'hours').value;
      return (bv ?? bHours ?? -1) - (av ?? aHours ?? -1) || a.name.localeCompare(b.name);
    });
    if (!groups.length) return append(section, text('p', 'No Mac project attribution is available for this range.', 'usage-empty'));
    for (const group of groups.slice(0, 5)) {
      const button = makeButton('', 'usage-top-link', () => {
        state.selectedProject = group.name;
        state.selectedProjectDay = null;
        setView('projects');
      });
      button.append(text('span', group.name, 'usage-name'));
      const metrics = document.createElement('span');
      metrics.className = 'usage-top-meta';
      const hoursValue = rowMetricForGroup(group.rows, 'hours');
      const tokensValue = aggregateField(group.rows.filter(row => row.model), 'tokens', false);
      metrics.append(valueNode('hours', hoursValue.value, 'Active hours'));
      if (tokensValue.value !== null) metrics.append(valueNode('tokens', tokensValue.value, 'Known tokens'));
      button.append(metrics);
      section.append(button);
    }
    return section;
  }

  function renderDayComparison() {
    const yesterday = shiftDay(today, -1);
    const previous = shiftDay(today, -2);
    const metrics = ['cost', 'tokens', 'hours', 'requests'];
    const records = metrics.map(metric => ({
      metric,
      current: metricForDay(yesterday, metric),
      previous: metricForDay(previous, metric)
    })).filter(item => item.current.complete && item.previous.complete && item.current.value !== null && item.previous.value !== null);
    const section = block('Yesterday vs previous complete day', 'usage-comparison', 'Only shown when both KST dates are fully covered.');
    if (!records.length) {
      section.hidden = true;
      return section;
    }
    const list = document.createElement('div');
    list.className = 'usage-comparison-grid';
    for (const item of records) {
      const cell = document.createElement('article');
      cell.className = 'usage-comparison-card';
      cell.append(text('h4', item.metric === 'cost' ? 'Cost' : item.metric === 'tokens' ? 'Tokens' : item.metric === 'hours' ? 'Active hours' : 'Requests'));
      const current = text('strong', metricFormat(item.metric, item.current.value));
      current.title = detailedValue(item.metric, item.current.value);
      const compare = text('p', `${dayLabel(yesterday, true)} vs ${dayLabel(previous, true)}`);
      const delta = item.previous.value === 0
        ? (item.current.value === 0 ? 'No change from zero' : 'No percentage baseline')
        : `${item.current.value === item.previous.value ? 'No change' : item.current.value > item.previous.value ? 'Up' : 'Down'} ${Math.abs((item.current.value - item.previous.value) / item.previous.value * 100).toFixed(1)}%`;
      cell.append(current, compare, text('p', `${metricFormat(item.metric, item.previous.value)} prior day · ${delta}`, 'usage-muted'));
      list.append(cell);
    }
    section.append(list);
    return section;
  }

  function renderDailyDrilldown(day) {
    const section = block(`Daily detail · ${dayLabel(day, true)} KST`, 'usage-daily-drilldown');
    const close = makeButton('Close daily details', 'usage-close', () => setDrilldownDate(null));
    close.setAttribute('aria-label', 'Close daily details');
    section.append(close);
    const summary = document.createElement('div');
    summary.className = 'usage-summary-grid';
    for (const [metric, label] of [['cost', 'Cost'], ['tokens', 'Tokens'], ['hours', 'Active hours'], ['requests', 'Requests']]) {
      const result = metricForDay(day, metric);
      summary.append(summaryMetric(label, metric, result));
    }
    const rate = rateForDay(day);
    const cache = document.createElement('div');
    cache.className = 'usage-summary-metric';
    cache.append(text('span', 'Cache hit', 'usage-muted'));
    cache.append(text('strong', rate.noSample ? 'No eligible tokens' : rate.value === null ? 'Unavailable' : `${(rate.value * 100).toFixed(1)}%`));
    if (rate.knownRows > 0) cache.append(text('small', `${exactNumber(rate.read)} / ${exactNumber(rate.incoming)} cache-eligible tokens`));
    summary.append(cache);
    section.append(summary);

    const usage = rows.filter(row => row.day === day && (state.platform === 'All' || row.platform === state.platform) && row.model);
    const models = document.createElement('div');
    models.className = 'usage-daily-splits';
    models.append(text('h4', 'Models'));
    const byModel = groupRows(usage, row => row.model);
    if (!byModel.length) models.append(text('p', 'No model rows for this date.', 'usage-empty'));
    for (const group of byModel) {
      const button = makeButton('', 'usage-daily-link', () => {
        state.selectedModel = group.name;
        setView('models');
      });
      button.append(modelNameNode(group.name));
      const stats = document.createElement('span');
      stats.className = 'usage-top-meta';
      stats.append(valueNode('cost', aggregateField(group.rows, 'cost', true).value, 'Cost'));
      stats.append(valueNode('tokens', aggregateField(group.rows, 'tokens', false).value, 'Tokens'));
      button.append(stats);
      models.append(button);
    }
    const projects = document.createElement('div');
    projects.className = 'usage-daily-splits';
    projects.append(text('h4', 'Projects'));
    const projectRows = state.platform === 'OCI' ? [] : metricRowsForDay(day, 'Mac').filter(row => row.project);
    const byProject = groupRows(projectRows, row => row.project);
    if (!byProject.length) projects.append(text('p', 'No Mac project rows for this date.', 'usage-empty'));
    for (const group of byProject) {
      const button = makeButton('', 'usage-daily-link', () => {
        state.selectedProject = group.name;
        state.selectedProjectDay = day;
        setView('projects');
      });
      button.append(text('span', group.name, 'usage-name'));
      const stats = document.createElement('span');
      stats.className = 'usage-top-meta';
      stats.append(valueNode('hours', rowMetricForGroup(group.rows, 'hours').value, 'Active hours'));
      stats.append(valueNode('tokens', aggregateField(group.rows.filter(row => row.model), 'tokens', false).value, 'Tokens'));
      button.append(stats);
      projects.append(button);
    }
    section.append(models, projects);
    return section;
  }

  function groupRows(sourceRows, keyFn) {
    const map = new Map();
    for (const row of sourceRows) {
      const key = keyFn(row);
      if (!key) continue;
      if (!map.has(key)) map.set(key, []);
      map.get(key).push(row);
    }
    return [...map.entries()].map(([name, items]) => ({ name, rows: items }));
  }

  function renderSortControls(parent, kind) {
    const controls = document.createElement('div');
    controls.className = 'usage-sort-controls';
    controls.setAttribute('role', 'group');
    controls.setAttribute('aria-label', `${kind} sort order`);
    const options = kind === 'model'
      ? [['tokens', 'Tokens'], ['cost', 'Cost'], ['share', 'Token share'], ['costShare', 'Cost share']]
      : [['hours', 'Hours'], ['tokens', 'Tokens'], ['cost', 'Cost'], ['share', 'Token share'], ['costShare', 'Cost share']];
    const selected = kind === 'model' ? state.modelSort : state.projectSort;
    for (const [key, label] of options) {
      const button = makeButton(`Sort: ${label}`, 'usage-sort-choice', () => {
        if (kind === 'model') state.modelSort = key;
        else state.projectSort = key;
        if (kind === 'model') state.selectedModel = null;
        else state.selectedProject = null;
        renderAll();
      });
      button.setAttribute('aria-pressed', String(key === selected));
      controls.append(button);
    }
    parent.append(controls);
  }

  function valueForSort(group, sort) {
    if (sort === 'share') return group.tokenShare;
    if (sort === 'costShare') return group.costShare;
    return rowMetricForGroup(group.rows, sort).value;
  }

  function renderModels(container) {
    container.replaceChildren();
    const groups = modelGroups();
    const totals = modelShareTotals(groups);
    for (const group of groups) {
      const tokenValue = aggregateField(group.rows, 'tokens', false).value;
      const costValue = aggregateField(group.rows, 'cost', true).value;
      group.tokenShare = tokenValue !== null && totals.tokens > 0 ? tokenValue / totals.tokens : null;
      group.costShare = costValue !== null && totals.cost > 0 ? costValue / totals.cost : null;
    }
    const controls = document.createElement('div');
    controls.className = 'usage-list-heading';
    controls.append(text('p', 'Each model is isolated by its reported name. “Mixed” or “unknown” rows remain separate when present in the source. Amounts are known subtotals when dates are unavailable.', 'usage-muted'));
    renderSortControls(controls, 'model');
    container.append(controls);
    groups.sort((a, b) => {
      const av = valueForSort(a, state.modelSort);
      const bv = valueForSort(b, state.modelSort);
      return (bv ?? -1) - (av ?? -1) || a.name.localeCompare(b.name);
    });
    if (!groups.length) container.append(text('p', 'No model rows are available for this range and platform.', 'usage-empty'));
    const list = document.createElement('div');
    list.className = 'usage-rank-list';
    groups.forEach((group, index) => {
      const row = document.createElement('article');
      row.className = `usage-rank-item${state.selectedModel === group.name ? ' is-selected' : ''}`;
      const button = makeButton('', 'usage-rank-button', () => {
        state.selectedModel = state.selectedModel === group.name ? null : group.name;
        renderModels(container);
      });
      button.setAttribute('aria-expanded', String(state.selectedModel === group.name));
      button.append(modelNameNode(group.name));
      const stats = document.createElement('span');
      stats.className = 'usage-rank-stats';
      const cost = aggregateField(group.rows, 'cost', true);
      const tokens = aggregateField(group.rows, 'tokens', false);
      cost.complete = cost.complete && rangeMetric('cost').complete;
      tokens.complete = tokens.complete && rangeMetric('tokens').complete;
      stats.append(
        labeledValue('Cost', cost.value, 'cost', cost.complete),
        labeledValue('Tokens', tokens.value, 'tokens', tokens.complete),
        labeledValue('Known cost share', group.costShare, 'share', group.costShare !== null),
        labeledValue('Known token share', group.tokenShare, 'share', group.tokenShare !== null)
      );
      button.append(stats, text('span', state.selectedModel === group.name ? 'Hide details' : 'Show details', 'usage-expand-label'));
      row.append(button);
      list.append(row);
      if (state.selectedModel === group.name) list.append(renderModelDetail(group));
    });
    container.append(list);
    if (!groups.length) return;
  }

  function labeledValue(label, value, metric, complete) {
    const cell = document.createElement('span');
    cell.className = 'usage-labeled-value';
    cell.append(text('span', label, 'usage-muted'));
    const valueText = text('strong', value === null ? 'Unavailable' : `${complete || metric === 'savings' ? '' : '≥ '}${metricFormat(metric, value)}`);
    if (value !== null) valueText.title = detailedValue(metric, value);
    cell.append(valueText);
    return cell;
  }

  function renderModelDetail(group) {
    const detail = document.createElement('div');
    detail.className = 'usage-detail';
    detail.setAttribute('role', 'region');
    detail.setAttribute('aria-label', `${group.name} details`);
    const daily = block('Daily usage', 'usage-detail-block', 'Missing dates are shown as unavailable rather than zero.');
    const dayList = document.createElement('div');
    dayList.className = 'usage-daily-list';
    for (const day of currentDays()) {
      const entries = group.rows.filter(row => row.day === day);
      const values = document.createElement('div');
      values.className = 'usage-daily-item';
      values.append(text('span', dayLabel(day, true)));
      if (!entries.length) {
        values.append(text('span', 'Unavailable', 'usage-muted'));
      } else {
        const c = aggregateField(entries, 'cost', true);
        const t = aggregateField(entries, 'tokens', false);
        c.complete = c.complete && metricForDay(day, 'cost').complete;
        t.complete = t.complete && metricForDay(day, 'tokens').complete;
        values.append(text('span', `${c.value === null ? 'Unavailable' : `${c.complete ? '' : '≥ '}${metricFormat('cost', c.value)}`} · ${t.value === null ? 'Unavailable' : `${t.complete ? '' : '≥ '}${metricFormat('tokens', t.value)}`}`));
      }
      dayList.append(values);
    }
    daily.append(dayList);
    detail.append(daily);

    const componentSection = block('Cost and token components', 'usage-detail-block');
    const componentRows = makeComponentTable(group.rows);
    componentSection.append(componentRows);
    detail.append(componentSection);

    const calls = groupRows(group.rows, row => row.surface || 'Unknown surface');
    const callsSection = block('Calls by surface', 'usage-detail-block');
    if (!calls.length || !calls.some(item => item.rows.some(row => row.calls !== null))) {
      callsSection.append(text('p', 'Surface call counts are unavailable for this model.', 'usage-empty'));
    } else {
      const callList = document.createElement('div');
      callList.className = 'usage-daily-list';
      calls.sort((a, b) => a.name.localeCompare(b.name));
      for (const item of calls) {
        const result = aggregateField(item.rows, 'calls', false);
        const line = document.createElement('div');
        line.className = 'usage-daily-item';
        line.append(text('span', item.name), text('span', result.value === null ? 'Unavailable' : `${result.complete ? '' : '≥ '}${exactNumber(result.value)} calls`));
        callList.append(line);
      }
      callsSection.append(callList);
    }
    detail.append(callsSection);
    return detail;
  }

  function makeComponentTable(sourceRows) {
    const wrap = document.createElement('div');
    wrap.className = 'usage-component-grid';
    const rowsForCost = dataRows(sourceRows);
    for (const property of ['parts', 'counts']) {
      const section = document.createElement('div');
      section.className = 'usage-component-group';
      section.append(text('h4', property === 'parts' ? 'USD components' : 'Token components'));
      for (const key of componentNames) {
        const result = sumComponent(rowsForCost, property, key);
        const line = document.createElement('div');
        line.className = 'usage-daily-item';
        const metric = property === 'parts' ? 'cost' : 'tokens';
        const value = result.value === null ? 'Unavailable' : `${result.complete ? '' : '≥ '}${metricFormat(metric, result.value)}`;
        line.append(text('span', componentLabels[key]), text('span', value));
        if (result.value !== null) line.lastChild.title = detailedValue(metric, result.value);
        section.append(line);
      }
      const objRows = rowsForCost.filter(row => row[property] !== null).length;
      section.append(text('p', `${objRows} of ${rowsForCost.length} model rows itemized`, 'usage-muted'));
      wrap.append(section);
    }
    return wrap;
  }

  function renderProjects(container) {
    container.replaceChildren();
    const groups = projectGroups().filter(group => group.rows.some(row => row.platform === 'Mac'));
    const tokenTotal = groups.map(group => aggregateField(group.rows.filter(row => row.model), 'tokens', false).value)
      .filter(value => value !== null).reduce((sum, value) => sum + value, 0);
    const costTotal = groups.map(group => aggregateField(group.rows.filter(row => row.model), 'cost', true).value)
      .filter(value => value !== null).reduce((sum, value) => sum + value, 0);
    for (const group of groups) {
      const tokens = aggregateField(group.rows.filter(row => row.model), 'tokens', false).value;
      const costs = aggregateField(group.rows.filter(row => row.model), 'cost', true).value;
      group.tokenShare = tokens !== null && tokenTotal > 0 ? tokens / tokenTotal : null;
      group.costShare = costs !== null && costTotal > 0 ? costs / costTotal : null;
    }
    const controls = document.createElement('div');
    controls.className = 'usage-list-heading';
    controls.append(text('p', 'Project totals include only rows attributed to a project. Shares use known project-attributed amounts. Sessions are Mac-only; OCI rows do not carry project or session labels.', 'usage-muted'));
    renderSortControls(controls, 'project');
    container.append(controls);
    groups.sort((a, b) => {
      const av = valueForSort(a, state.projectSort);
      const bv = valueForSort(b, state.projectSort);
      return (bv ?? -1) - (av ?? -1) || a.name.localeCompare(b.name);
    });
    if (!groups.length) {
      container.append(text('p', state.platform === 'OCI' ? 'OCI usage has no project attribution.' : 'No project attribution is available for this range.', 'usage-empty'));
      return;
    }
    const list = document.createElement('div');
    list.className = 'usage-rank-list';
    for (const group of groups) {
      const row = document.createElement('article');
      row.className = `usage-rank-item${state.selectedProject === group.name ? ' is-selected' : ''}`;
      const button = makeButton('', 'usage-rank-button', () => {
        state.selectedProject = state.selectedProject === group.name ? null : group.name;
        state.selectedProjectDay = null;
        renderProjects(container);
      });
      button.setAttribute('aria-expanded', String(state.selectedProject === group.name));
      button.append(text('span', group.name, 'usage-name'));
      const stats = document.createElement('span');
      stats.className = 'usage-rank-stats';
      const cost = aggregateField(group.rows.filter(item => item.model), 'cost', true);
      const tokens = aggregateField(group.rows.filter(item => item.model), 'tokens', false);
      const costCoverage = rangeMetricForPlatform('cost', 'Mac').complete;
      const tokenCoverage = rangeMetricForPlatform('tokens', 'Mac').complete;
      cost.complete = cost.complete && costCoverage;
      tokens.complete = tokens.complete && tokenCoverage;
      const hours = rowMetricForGroup(group.rows, 'hours');
      stats.append(
        labeledValue('Cost', cost.value, 'cost', cost.complete),
        labeledValue('Tokens', tokens.value, 'tokens', tokens.complete),
        labeledValue('Known cost share', group.costShare, 'share', group.costShare !== null),
        labeledValue('Known token share', group.tokenShare, 'share', group.tokenShare !== null),
        labeledValue('Hours', hours.value, 'hours', hours.complete)
      );
      button.append(stats, text('span', state.selectedProject === group.name ? 'Hide details' : 'Show details', 'usage-expand-label'));
      row.append(button);
      list.append(row);
      if (state.selectedProject === group.name) list.append(renderProjectDetail(group));
    }
    container.append(list);
  }

  function sessionsForProject(project, dayFilter) {
    const selected = new Set(currentDays());
    const sessionMap = new Map();
    for (const row of rows) {
      if (row.platform !== 'Mac' || row.project !== project || !row.session) continue;
      const sessionDay = row.endDay || row.day;
      if (!selected.has(sessionDay) || (dayFilter && sessionDay !== dayFilter)) continue;
      const key = `${project}\u0000${row.session}`;
      if (!sessionMap.has(key)) {
        sessionMap.set(key, {
          name: row.session, project, startDay: row.startDay, endDay: row.endDay,
          end: null, how: null, hours: [], requests: [], tokenValues: [], tokenRows: 0,
          costValues: [], costRows: 0, missingCost: 0, missingCostKnown: true
        });
      }
      const session = sessionMap.get(key);
      if (row.startDay && (!session.startDay || row.startDay < session.startDay)) session.startDay = row.startDay;
      if (row.endDay && (!session.endDay || row.endDay > session.endDay)) session.endDay = row.endDay;
      if (row.end && row.endDay === row.day) session.end = row.end;
      if (row.how) session.how = row.how;
      if (row.hours !== null) session.hours.push(row.hours);
      if (row.requests !== null) session.requests.push(row.requests);
      if (row.model) {
        session.tokenRows += 1;
        session.costRows += 1;
        if (row.tokens !== null) session.tokenValues.push(row.tokens);
        if (row.cost !== null) session.costValues.push(row.cost);
        if (row.missingCost === null) session.missingCostKnown = false;
        session.missingCost += row.missingCost || 0;
      }
    }
    return [...sessionMap.values()].map(session => ({
      ...session,
      hoursValue: session.hours.length ? session.hours.reduce((sum, value) => sum + value, 0) : null,
      requestsValue: session.requests.length ? session.requests.reduce((sum, value) => sum + value, 0) : null,
      tokensValue: session.tokenRows > 0 && session.tokenValues.length === session.tokenRows
        ? session.tokenValues.reduce((sum, value) => sum + value, 0) : null,
      costValue: session.costRows > 0 && session.costValues.length === session.costRows && session.missingCostKnown && session.missingCost === 0
        ? session.costValues.reduce((sum, value) => sum + value, 0) : null
    })).sort((a, b) => (b.endDay || '').localeCompare(a.endDay || '') || (b.end || '').localeCompare(a.end || '') || a.name.localeCompare(b.name));
  }

  function renderProjectDetail(group) {
    const detail = document.createElement('div');
    detail.className = 'usage-detail';
    detail.setAttribute('role', 'region');
    detail.setAttribute('aria-label', `${group.name} project details`);
    const daily = block('Daily project breakdown', 'usage-detail-block', 'Choose a date to filter the session list below.');
    const dayList = document.createElement('div');
    dayList.className = 'usage-daily-list';
    for (const day of currentDays()) {
      const entries = group.rows.filter(row => row.day === day);
      const line = document.createElement('div');
      line.className = 'usage-daily-item';
      const dateButton = makeButton(dayLabel(day, true), 'usage-day-select', () => {
        state.selectedProjectDay = state.selectedProjectDay === day ? null : day;
        renderProjects(panelContents.get('projects'));
      });
      dateButton.setAttribute('aria-pressed', String(state.selectedProjectDay === day));
      line.append(dateButton);
      if (!entries.length) {
        line.append(text('span', 'Unavailable', 'usage-muted'));
      } else {
        const costs = aggregateField(entries.filter(row => row.model), 'cost', true);
        const tokens = aggregateField(entries.filter(row => row.model), 'tokens', false);
        const hours = rowMetricForGroup(entries, 'hours');
        costs.complete = costs.complete && metricForDay(day, 'cost', 'Mac').complete;
        tokens.complete = tokens.complete && metricForDay(day, 'tokens', 'Mac').complete;
        line.append(text('span', `${costs.value === null ? 'Unavailable' : `${costs.complete ? '' : '≥ '}${metricFormat('cost', costs.value)}`} · ${tokens.value === null ? 'Unavailable' : `${tokens.complete ? '' : '≥ '}${metricFormat('tokens', tokens.value)}`} · ${hours.value === null ? 'Unavailable' : metricFormat('hours', hours.value)}`));
      }
      dayList.append(line);
    }
    daily.append(dayList);
    detail.append(daily);

    const components = block('Project cost and token components', 'usage-detail-block');
    components.append(makeComponentTable(group.rows));
    detail.append(components);

    const sessions = sessionsForProject(group.name, state.selectedProjectDay);
    const sessionSection = block(state.selectedProjectDay ? `Sessions ending ${dayLabel(state.selectedProjectDay, true)}` : 'Project sessions', 'usage-detail-block', 'End times are KST and appear only on the session end date.');
    if (!sessions.length) {
      sessionSection.append(text('p', 'No session details are available for this project and date range.', 'usage-empty'));
    } else {
      const sessionList = document.createElement('div');
      sessionList.className = 'usage-session-list';
      for (const session of sessions) {
        const card = document.createElement('article');
        card.className = 'usage-session';
        card.append(text('h4', session.name));
        const dates = session.startDay && session.endDay
          ? `${dayLabel(session.startDay, true)} to ${dayLabel(session.endDay, true)}` : 'Session dates unavailable';
        card.append(text('p', dates, 'usage-muted'));
        if (session.end && session.endDay) card.append(text('p', `Ended ${session.endDay} at ${session.end} KST`));
        const sessionStats = document.createElement('div');
        sessionStats.className = 'usage-session-stats';
        sessionStats.append(
          labeledValue('Hours', session.hoursValue, 'hours', session.hoursValue !== null),
          labeledValue('Requests', session.requestsValue, 'tokens', session.requestsValue !== null),
          labeledValue('Tokens', session.tokensValue, 'tokens', session.tokensValue !== null),
          labeledValue('Cost', session.costValue, 'cost', session.costValue !== null)
        );
        card.append(sessionStats);
        card.append(text('p', session.how || 'How not recorded', 'usage-how'));
        sessionList.append(card);
      }
      sessionSection.append(sessionList);
    }
    detail.append(sessionSection);
    return detail;
  }

  function renderEfficiency(container) {
    container.replaceChildren();
    const sourceRows = rangeRows();
    const selectedUsageRows = dataRows(sourceRows);
    const rate = calculateRate(sourceRows, currentDays());
    const savings = aggregateField(selectedUsageRows, 'savings', false);
    savings.complete = savings.complete && currentDays().every(day => metricForDay(day, 'cost').complete);
    const efficiencyKpis = document.createElement('div');
    efficiencyKpis.className = 'usage-kpis usage-efficiency-kpis';
    const cacheResult = {
      value: rate.value,
      noSample: rate.noSample,
      complete: rate.complete,
      supported: true,
      knownDays: rate.known,
      days: Array.from({ length: rate.rows }, () => null)
    };
    efficiencyKpis.append(metricCard('Cache hit rate', 'hit', cacheResult,
      rate.value === null
        ? rate.noSample ? 'No cache-eligible tokens in covered rows' : `${rate.known} of ${rate.rows} model rows measured${rate.coverage === false ? ' · selected dates not fully covered' : ''}`
        : `${rate.known} of ${rate.rows} model rows measured · ${compactNumber(rate.read)} read / ${compactNumber(rate.incoming)} eligible tokens`));
    efficiencyKpis.append(metricCard('Estimated cache savings', 'savings', {
      value: savings.value, complete: savings.complete, supported: true,
      knownDays: savings.knownRows, days: Array.from({ length: savings.rows }, () => null)
    }, savings.value === null ? 'Unavailable for this range' : `${savings.knownRows} of ${savings.rows} model rows report savings`));
    const sessionStats = efficiencySessions();
    efficiencyKpis.append(
      metricCard('Tokens per request', 'tokens', { value: sessionStats.tokensPerRequest, complete: sessionStats.requestCoverage, supported: state.platform !== 'OCI', knownDays: 0, days: [] }, sessionStats.requestNote),
      metricCard('Tokens per active hour', 'tokens', { value: sessionStats.tokensPerHour, complete: sessionStats.hourCoverage, supported: state.platform !== 'OCI', knownDays: 0, days: [] }, sessionStats.hourNote)
    );
    container.append(efficiencyKpis);

    const projection = projection30();
    const projectionSection = block('30-day cost projection', 'usage-projection', 'Average cost across the six most recent complete dates before today, multiplied by 30.');
    if (projection.value === null) {
      projectionSection.append(text('p', `Unavailable: ${projection.dates.length} of 6 prior complete dates are available.`, 'usage-empty'));
    } else {
      const summary = document.createElement('div');
      summary.className = 'usage-projection-value';
      const projected = text('strong', currency(projection.value));
      projected.title = preciseCurrency(projection.value);
      summary.append(projected, text('span', `${currency(projection.dailyAverage)} average per complete day`));
      projectionSection.append(summary, text('p', `Sample dates: ${projection.dates.map(day => dayLabel(day, true)).join(', ')}`, 'usage-muted'));
    }
    container.append(projectionSection);

    const rates = block('Daily and model cache hit rate', 'usage-hit-rates', 'Hit rate = cacheRead / (input + cacheRead + cacheWrite). Rates are based on token counts, not costs.');
    rates.append(renderDailyRates(), renderModelRates());
    container.append(rates);

    const efficiency = block('Per-request and per-hour efficiency', 'usage-efficiency-ratios', 'Only Mac sessions whose start and end dates both fall inside the selected range are included.');
    const ratioGrid = document.createElement('div');
    ratioGrid.className = 'usage-summary-grid';
    ratioGrid.append(
      ratioCard('Tokens per request', sessionStats.tokensPerRequest, 'tokens', sessionStats.requestNote),
      ratioCard('Cost per request', sessionStats.costPerRequest, 'cost', sessionStats.requestNote),
      ratioCard('Tokens per active hour', sessionStats.tokensPerHour, 'tokens', sessionStats.hourNote),
      ratioCard('Requests per active hour', sessionStats.requestsPerHour, 'requests', sessionStats.hourNote),
      ratioCard('Cost per active hour', sessionStats.costPerHour, 'cost', sessionStats.hourNote)
    );
    efficiency.append(ratioGrid);
    container.append(efficiency);

    const breakdown = block('Component and platform breakdown', 'usage-platform-breakdown', 'Component subtotals use reported parts and counts only. Coverage is shown for each platform.');
    const visiblePlatforms = state.platform === 'All' ? ['Mac', 'OCI'] : [state.platform];
    const platformGrid = document.createElement('div');
    platformGrid.className = 'usage-platform-grid';
    for (const platform of visiblePlatforms) platformGrid.append(renderPlatformBreakdown(platform));
    breakdown.append(platformGrid);
    if (state.platform === 'All') breakdown.append(renderPlatformBreakdown('All'));
    container.append(breakdown);
  }

  function ratioCard(label, value, metric, note) {
    const card = document.createElement('article');
    card.className = 'usage-summary-metric';
    card.append(text('span', label, 'usage-muted'));
    const display = text('strong', value === null ? 'Unavailable' : metricFormat(metric, value));
    if (value !== null) display.title = detailedValue(metric, value);
    card.append(display, text('small', note));
    return card;
  }

  function efficiencySessions() {
    if (state.platform === 'OCI') {
      return {
        tokensPerRequest: null, costPerRequest: null, tokensPerHour: null,
        requestsPerHour: null, costPerHour: null,
        requestCoverage: false, hourCoverage: false,
        requestNote: 'Not available for OCI', hourNote: 'Not available for OCI'
      };
    }
    const inRangeRows = rows.filter(row => row.platform === 'Mac' && row.startDay && row.endDay &&
      row.startDay >= state.start && row.endDay <= state.end && row.startDay <= row.endDay);
    const usageRows = dataRows(inRangeRows);
    const sessionRows = inRangeRows.filter(row => row.model === '');
    const requestRows = sessionRows.filter(row => row.requests !== null);
    const hourRows = sessionRows.filter(row => row.hours !== null);
    const requestMetric = aggregateField(requestRows, 'requests', false);
    const hourMetric = aggregateField(hourRows, 'hours', false);
    const tokenMetric = aggregateField(usageRows, 'tokens', false);
    const costMetric = aggregateField(usageRows, 'cost', true);
    const requestCount = requestMetric.value;
    const hourTotal = hourMetric.value;
    const tokenTotal = tokenMetric.complete ? tokenMetric.value : null;
    const costTotal = costMetric.complete ? costMetric.value : null;
    const sessionKeys = new Set(sessionRows.map(row => row.session
      ? `${row.project || ''}\u0000${row.session}` : `${row.project || ''}:${row.startDay}:${row.endDay}`));
    const requestCoverage = requestCount !== null && tokenTotal !== null;
    const hourCoverage = hourTotal !== null && tokenTotal !== null;
    return {
      tokensPerRequest: requestCount > 0 && tokenTotal !== null ? tokenTotal / requestCount : null,
      costPerRequest: requestCount > 0 && costTotal !== null ? costTotal / requestCount : null,
      tokensPerHour: hourTotal > 0 && tokenTotal !== null ? tokenTotal / hourTotal : null,
      requestsPerHour: hourTotal > 0 && requestCount !== null ? requestCount / hourTotal : null,
      costPerHour: hourTotal > 0 && costTotal !== null ? costTotal / hourTotal : null,
      requestCoverage,
      hourCoverage,
      requestNote: requestCount === 0 ? 'No requests in the in-range sessions' : `${sessionKeys.size} sessions with start and end dates inside the selected range`,
      hourNote: hourTotal === 0 ? 'No active hours in the in-range sessions' : `${sessionKeys.size} sessions with start and end dates inside the selected range`
    };
  }

  function projection30() {
    const end = state.end === today ? shiftDay(today, -1) : state.end;
    const candidates = daySpan(shiftDay(end, -5), end).reverse();
    const complete = [];
    for (const day of candidates) {
      const result = metricForDay(day, 'cost');
      if (result.complete && result.value !== null) complete.push({ day, value: result.value });
      if (complete.length === 6) break;
    }
    if (complete.length < 6) return { value: null, dailyAverage: null, dates: complete.map(item => item.day) };
    const dailyAverage = complete.reduce((sum, item) => sum + item.value, 0) / complete.length;
    return { value: dailyAverage * 30, dailyAverage, dates: complete.map(item => item.day).reverse() };
  }

  function renderDailyRates() {
    const section = document.createElement('div');
    section.className = 'usage-rate-list';
    section.append(text('h4', 'By date'));
    const days = currentDays();
    if (!days.length) return append(section, text('p', 'No dates selected.', 'usage-empty'));
    for (const day of days) {
      const result = rateForDay(day);
      const line = document.createElement('div');
      line.className = 'usage-daily-item';
      const choose = makeButton(dayLabel(day, true), 'usage-day-select', () => setDrilldownDate(day));
      line.append(choose);
      const value = result.noSample ? 'No eligible tokens' : result.value === null ? 'Unavailable' : `${(result.value * 100).toFixed(1)}%`;
      line.append(text('span', `${value} · ${result.knownRows}/${result.totalRows} rows measured${result.partial ? ' · partial day' : ''}`));
      if (result.value !== null) line.lastChild.title = `${(result.value * 100).toFixed(4)}% (${exactNumber(result.read)} / ${exactNumber(result.incoming)} tokens)`;
      section.append(line);
    }
    return section;
  }

  function renderModelRates() {
    const section = document.createElement('div');
    section.className = 'usage-rate-list';
    section.append(text('h4', 'By model'));
    const groups = modelGroups();
    if (!groups.length) return append(section, text('p', 'No model rows are available.', 'usage-empty'));
    groups.sort((a, b) => a.name.localeCompare(b.name));
    for (const group of groups) {
      const rate = calculateRate(group.rows);
      const line = document.createElement('div');
      line.className = 'usage-daily-item';
      line.append(modelNameNode(group.name));
      line.append(text('span', rate.noSample ? `No eligible tokens · ${rate.known}/${rate.rows} rows measured` : rate.value === null ? `Unavailable · ${rate.known}/${rate.rows} rows measured` : `${(rate.value * 100).toFixed(1)}% · ${rate.known}/${rate.rows} rows measured`));
      if (rate.value !== null) line.lastChild.title = `${(rate.value * 100).toFixed(4)}% (${exactNumber(rate.read)} / ${exactNumber(rate.incoming)} tokens)`;
      section.append(line);
    }
    return section;
  }

  function renderPlatformBreakdown(platform) {
    const days = new Set(currentDays());
    const sourceRows = rows.filter(row => days.has(row.day) && (platform === 'All' || row.platform === platform));
    const usage = dataRows(sourceRows);
    const article = document.createElement('article');
    article.className = 'usage-platform-card';
    article.append(text('h4', platform));
    const totals = document.createElement('div');
    totals.className = 'usage-platform-totals';
    const cost = rangeMetricForPlatform('cost', platform);
    const tokens = rangeMetricForPlatform('tokens', platform);
    totals.append(labeledValue('Cost', cost.value, 'cost', cost.complete), labeledValue('Tokens', tokens.value, 'tokens', tokens.complete));
    article.append(totals);
    const componentHeading = document.createElement('p');
    componentHeading.className = 'usage-note-label';
    componentHeading.textContent = 'Component totals';
    article.append(componentHeading);
    const table = document.createElement('div');
    table.className = 'usage-component-grid';
    for (const [property, title, metric] of [['parts', 'USD', 'cost'], ['counts', 'Tokens', 'tokens']]) {
      const group = document.createElement('div');
      group.className = 'usage-component-group';
      group.append(text('h5', title));
      for (const component of componentNames) {
        const result = sumComponent(usage, property, component);
        const line = document.createElement('div');
        line.className = 'usage-daily-item';
        line.append(text('span', componentLabels[component]));
        const shown = result.value === null ? 'Unavailable' : `${result.complete ? '' : '≥ '}${metricFormat(metric, result.value)}`;
        line.append(text('span', shown));
        if (result.value !== null) line.lastChild.title = detailedValue(metric, result.value);
        group.append(line);
      }
      group.append(text('p', `${usage.filter(row => row[property] !== null).length} of ${usage.length} model rows itemized`, 'usage-muted'));
      table.append(group);
    }
    article.append(table);
    const quality = document.createElement('div');
    quality.className = 'usage-coverage';
    quality.append(text('h5', 'Measurement coverage'));
    const fields = [
      ['itemized', 'Itemized turns'], ['measured', 'Measured turns'],
      ['priced', 'Priced turns'], ['missingCost', 'Missing prices']
    ];
    for (const [field, label] of fields) {
      const values = usage.map(row => row[field]).filter(value => value !== null);
      const value = values.length ? values.reduce((sum, item) => sum + item, 0) : null;
      const line = document.createElement('div');
      line.className = 'usage-daily-item';
      const complete = values.length === usage.length;
      line.append(text('span', label), text('span', value === null ? 'Unavailable' : `${complete ? '' : '≥ '}${exactNumber(value)}`));
      quality.append(line);
    }
    const savings = aggregateField(usage, 'savings', false);
    quality.append(labeledValue('Estimated savings', savings.value, 'savings', savings.complete));
    article.append(quality);
    return article;
  }

  function rangeMetricForPlatform(metric, platform) {
    const days = currentDays();
    if ((metric === 'hours' || metric === 'requests') && platform === 'OCI') {
      return { value: null, complete: false };
    }
    const results = days.map(day => metricForDay(day, metric, platform));
    const known = results.map(item => item.value).filter(value => value !== null);
    return {
      value: known.length ? known.reduce((sum, value) => sum + value, 0) : null,
      complete: results.length > 0 && results.every(item => item.complete)
    };
  }
})();
