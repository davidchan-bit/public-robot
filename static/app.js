(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const chatLog = $('chat-log');
  const chatHistory = [];
  let activeRegion = 'cn';

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function updateQuota(headers) {
    const remaining = headers.get('X-RateLimit-Remaining');
    const limit = headers.get('X-RateLimit-Limit');
    if (remaining !== null) {
      $('quota-badge').textContent = `今日剩余 ${remaining} / ${limit} 次`;
    }
  }

  async function api(path, options = {}) {
    const opts = Object.assign({ headers: {} }, options);
    if (opts.body && typeof opts.body !== 'string') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(path, opts);
    updateQuota(res.headers);
    let data = {};
    try { data = await res.json(); } catch (_) { /* ignore */ }
    if (!res.ok) {
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  }

  function showError(container, message) {
    container.replaceChildren(el('div', 'error', message));
  }

  function setLoading(button, loading, label) {
    button.disabled = loading;
    button.textContent = loading ? '处理中…' : label;
  }

  // Tabs
  $('tabs').addEventListener('click', (e) => {
    const btn = e.target.closest('.tab');
    if (!btn) return;
    document.querySelectorAll('.tab').forEach((t) => t.classList.remove('active'));
    document.querySelectorAll('.panel').forEach((p) => p.classList.remove('active'));
    btn.classList.add('active');
    $('panel-' + btn.dataset.tab).classList.add('active');
  });

  // Health / modes
  api('/api/health').then((data) => {
    $('chat-mode').textContent = data.chat_mode === 'model' ? `模型：${data.chat_model || '已配置'}` : '占位模式';
    $('chat-mode').classList.toggle('model', data.chat_mode === 'model');
    $('translate-mode').textContent = data.translate_mode === 'model' ? '模型模式' : '占位模式';
    $('translate-mode').classList.toggle('model', data.translate_mode === 'model');
    $('quota-badge').textContent = `每日限额 ${data.rate_limit_per_day} 次 / IP`;
  }).catch(() => {
    $('quota-badge').textContent = '服务连接异常';
  });

  // Chat
  function appendMessage(role, text) {
    const wrap = el('div', 'msg ' + (role === 'user' ? 'msg-user' : 'msg-bot'));
    wrap.append(el('div', 'msg-meta', role === 'user' ? '你' : '机器人'));
    wrap.append(el('div', 'bubble', text));
    chatLog.append(wrap);
    chatLog.scrollTop = chatLog.scrollHeight;
  }

  $('chat-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const input = $('chat-input');
    const text = input.value.trim();
    if (!text) return;
    input.value = '';
    appendMessage('user', text);
    const btn = $('chat-form').querySelector('button');
    setLoading(btn, true, '发送');
    try {
      const data = await api('/api/chat', { method: 'POST', body: { message: text, history: chatHistory } });
      appendMessage('assistant', data.reply);
      chatHistory.push({ role: 'user', content: text }, { role: 'assistant', content: data.reply });
      if (chatHistory.length > 20) chatHistory.splice(0, chatHistory.length - 20);
    } catch (err) {
      appendMessage('assistant', '出错了：' + err.message);
    } finally {
      setLoading(btn, false, '发送');
    }
  });

  $('chat-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      $('chat-form').requestSubmit();
    }
  });

  $('chat-quick').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    $('chat-input').value = chip.dataset.text;
    $('chat-input').focus();
  });

  // Weather
  async function loadWeather(city) {
    const result = $('weather-result');
    const btn = $('weather-form').querySelector('button');
    setLoading(btn, true, '查询');
    try {
      const data = await api('/api/weather?city=' + encodeURIComponent(city));
      result.replaceChildren();
      const cur = data.current;
      const box = el('div', 'current-weather');
      const left = el('div');
      left.append(el('div', 'place', data.location.name));
      left.append(el('div', 'place-sub', `时区 ${data.location.timezone} · 观测 ${cur.time || '-'}`));
      left.append(el('div', 'metrics'));
      const metrics = left.lastChild;
      [['体感', cur.apparent_temperature], ['湿度', cur.humidity], ['风速', cur.wind_speed]].forEach(([label, val]) => {
        const span = el('span');
        span.append(document.createTextNode(label + ' '));
        span.append(el('strong', '', val === null || val === undefined ? '-' : val));
        metrics.append(span);
      });
      const right = el('div', '', null);
      right.style.textAlign = 'right';
      right.append(el('div', 'temp', (cur.temperature === null ? '-' : cur.temperature) + '°C'));
      right.append(el('div', 'weather-desc', cur.description));
      box.append(left, right);
      result.append(box);

      const forecast = el('div', 'forecast');
      data.daily.forEach((day) => {
        const card = el('div', 'day-card');
        card.append(el('div', 'day-date', day.date));
        card.append(el('div', 'day-temps', `${day.min}° / ${day.max}°`));
        forecast.append(card);
      });
      result.append(forecast);
      const note = el('p', 'meta-note');
      note.append(document.createTextNode('数据来源：'));
      const link = el('a', '', data.source);
      link.href = data.source_url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      note.append(link);
      result.append(note);
    } catch (err) {
      showError(result, err.message);
    } finally {
      setLoading(btn, false, '查询');
    }
  }

  $('weather-form').addEventListener('submit', (e) => {
    e.preventDefault();
    loadWeather($('weather-city').value.trim() || '北京');
  });
  $('weather-quick').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    $('weather-city').value = chip.dataset.city;
    loadWeather(chip.dataset.city);
  });

  // Holidays
  const yearSelect = $('holiday-year');
  const thisYear = new Date().getFullYear();
  for (let y = thisYear - 2; y <= thisYear + 2; y++) {
    const opt = el('option', '', y);
    opt.value = String(y);
    if (y === thisYear) opt.selected = true;
    yearSelect.append(opt);
  }

  function buildCalendar(data) {
    const container = $('holiday-result');
    container.replaceChildren();
    const byDate = new Map();
    data.holidays.forEach((h) => byDate.set(h.date, h));

    const legend = el('div', 'legend');
    [['holiday', '假日'], ['workday', '调休上班'], ['weekend', '周末']].forEach(([cls, label]) => {
      const item = el('span');
      item.append(el('i', 'dot dot-' + cls), document.createTextNode(label));
      legend.append(item);
    });
    container.append(legend);

    const grid = el('div', 'month-grid');
    const todayIso = new Date().toISOString().slice(0, 10);
    for (let month = 0; month < 12; month++) {
      const box = el('div', 'month-box');
      box.append(el('div', 'month-title', `${data.year} 年 ${month + 1} 月`));
      const weekdays = el('div', 'weekdays');
      ['一', '二', '三', '四', '五', '六', '日'].forEach((d) => weekdays.append(el('div', '', d)));
      box.append(weekdays);
      const days = el('div', 'days');
      const firstOffset = (new Date(data.year, month, 1).getDay() + 6) % 7;
      const total = new Date(data.year, month + 1, 0).getDate();
      for (let i = 0; i < firstOffset; i++) days.append(el('div', 'day empty'));
      for (let d = 1; d <= total; d++) {
        const iso = `${data.year}-${String(month + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
        const info = byDate.get(iso);
        const cls = ['day', info ? info.type : '', iso === todayIso ? 'today' : ''].filter(Boolean).join(' ');
        const cell = el('div', cls, d);
        if (info) cell.title = `${iso} ${info.name}`;
        days.append(cell);
      }
      box.append(days);
      grid.append(box);
    }
    container.append(grid);

    const notable = data.holidays.filter((h) => h.type !== 'weekend');
    if (notable.length) {
      const list = el('div', 'holiday-list');
      notable.forEach((h) => {
        const item = el('div', 'holiday-item' + (h.type === 'workday' ? ' workday' : ''));
        item.append(el('span', 'date', h.date), el('span', 'name', h.name));
        list.append(item);
      });
      container.append(list);
    }
    const note = el('p', 'meta-note');
    note.append(document.createTextNode('数据来源：'));
    const link = el('a', '', data.source);
    link.href = data.source_url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    note.append(link);
    container.append(note);
  }

  async function loadHolidays() {
    const result = $('holiday-result');
    const notice = $('holiday-notice');
    const btn = $('holiday-load');
    notice.hidden = true;
    setLoading(btn, true, '加载日历');
    try {
      const data = await api(`/api/holidays?region=${activeRegion}&year=${yearSelect.value}`);
      $('holiday-source').textContent = `数据源：${data.source}`;
      if (data.notice) {
        notice.textContent = data.notice;
        notice.hidden = false;
      }
      buildCalendar(data);
    } catch (err) {
      showError(result, err.message);
    } finally {
      setLoading(btn, false, '加载日历');
    }
  }

  $('holiday-region').addEventListener('click', (e) => {
    const seg = e.target.closest('.seg');
    if (!seg) return;
    document.querySelectorAll('.seg').forEach((s) => s.classList.remove('active'));
    seg.classList.add('active');
    activeRegion = seg.dataset.region;
    loadHolidays();
  });
  $('holiday-load').addEventListener('click', loadHolidays);
  yearSelect.addEventListener('change', loadHolidays);
  loadHolidays();

  // Translate
  $('translate-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const text = $('translate-text').value.trim();
    if (!text) return;
    const result = $('translate-result');
    const btn = $('translate-form').querySelector('button');
    setLoading(btn, true, '翻译');
    try {
      const data = await api('/api/translate', {
        method: 'POST',
        body: { text, target: $('translate-target').value },
      });
      result.replaceChildren();
      const box = el('div', 'translated-box');
      box.append(el('div', 'translated-label', `译文（目标：${data.target}，${data.mode === 'model' ? '模型模式' : '占位模式'}）`));
      box.append(el('div', 'translated-text', data.translated));
      result.append(box);
      if (data.notice) result.append(el('p', 'meta-note', data.notice));
    } catch (err) {
      showError(result, err.message);
    } finally {
      setLoading(btn, false, '翻译');
    }
  });

  $('translate-quick').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    $('translate-text').value = chip.dataset.text;
    $('translate-target').value = chip.dataset.target;
  });
})();
