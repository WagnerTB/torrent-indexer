import { ADMIN, MEDIA, h, btn, toast } from './shared.js';

const KEY = 'admin_password';
const REFRESH_MS = 15000;
const WAKE_DAYS = ['Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb', 'Dom'];

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function stateTone(service) {
  if (service.state === 'restarting' || service.state === 'paused') return 'warn';
  if (service.state !== 'running') return 'stopped';
  if (service.health === 'unhealthy') return 'bad';
  if (service.health === 'starting') return 'warn';
  return 'ok';
}

function stateLabel(service) {
  if (service.state === 'running') {
    if (service.health === 'healthy') return 'saudável';
    if (service.health === 'unhealthy') return 'problema';
    if (service.health === 'starting') return 'iniciando';
    return 'rodando';
  }
  const labels = {
    exited: 'parado',
    paused: 'pausado',
    restarting: 'reiniciando',
    created: 'criado',
    dead: 'morto',
    removing: 'removendo',
    unknown: 'desconhecido',
  };
  return labels[service.state] || service.state || 'desconhecido';
}

function servicesSummary(services) {
  const running = services.filter((service) => service.state === 'running').length;
  const stopped = services.filter((service) => service.state !== 'running').length;
  const unhealthy = services.filter(
    (service) => service.health === 'unhealthy' || service.state === 'restarting'
  ).length;
  return { running, stopped, unhealthy, total: services.length };
}

function formatTime(value) {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

function wakeDaysLabel(days) {
  return (Array.isArray(days) ? days : [])
    .map((day) => WAKE_DAYS[Number(day)] || '')
    .filter(Boolean)
    .join(', ');
}

function wakeDaysText(days) {
  const list = Array.isArray(days) ? days.map(Number).sort((a, b) => a - b) : [];
  if (list.length === 7) return 'todos os dias';
  if (list.join(',') === '0,1,2,3,4') return 'dias úteis';
  if (list.join(',') === '5,6') return 'fim de semana';
  return wakeDaysLabel(list) || 'nenhum dia';
}

function wakeLastText(schedule) {
  if (!schedule || !schedule.last_run_at) return 'nunca executada';
  const origin = schedule.last_source === 'manual' ? 'manual' : 'agenda';
  const when = formatTime(schedule.last_run_at);
  if (schedule.last_result === 'error') {
    return `falhou ${origin} em ${when}${schedule.last_error ? ' · ' + schedule.last_error : ''}`;
  }
  return `executou ${origin} em ${when}`;
}

function accessError(error) {
  const message = String((error && error.message) || error || 'erro');
  if (/fetch|network|load failed/i.test(message)) {
    return 'Não foi possível falar com o admin-agent. Confirme que você está na LAN e que o serviço está no ar.';
  }
  return message;
}

export function initAdmin(pane) {
  let unlocked = false;
  let loading = false;
  let busyService = '';
  let services = [];
  let auditItems = [];
  let deploy = null;
  let deployLog = [];
  let deployBusy = false;
  let query = '';
  let filter = 'all';
  let updatedAt = '';
  let lastError = '';
  let refs = null;
  let wakeSchedules = [];
  let wakeStatus = null;
  let wakeStatusError = '';
  let wakeEditing = '';
  let wakeBusy = '';
  let wakeDraftDays = new Set([0, 1, 2, 3, 4]);
  let toolsUsers = [];
  let toolsAllowed = [];
  let toolsLoaded = false;
  let toolsLoading = false;
  let toolsSaving = false;
  let toolsError = '';

  async function request(path, options = {}, password = null) {
    const pass = password === null ? (sessionStorage.getItem(KEY) || '') : password;
    const headers = Object.assign({ 'X-Admin-Password': pass }, options.headers || {});
    const response = await fetch(ADMIN + path, {
      cache: 'no-store',
      ...options,
      headers,
    });
    let payload = null;
    try { payload = await response.json(); } catch (error) { payload = null; }
    return { response, payload };
  }

  async function api(path, options) {
    const { response, payload } = await request(path, options);
    if (response.status === 401) {
      sessionStorage.removeItem(KEY);
      unlocked = false;
      renderLock('Senha inválida ou sessão expirada.');
      throw new Error('senha inválida');
    }
    if (!response.ok || !payload || payload.ok === false) {
      throw new Error((payload && payload.error) || `HTTP ${response.status}`);
    }
    return payload;
  }

  function lockScreen(message) {
    const wrap = h('div', 'hx-admin-lock', '');
    const card = h('div', 'hx-admin-lock-card', '');
    const icon = h('div', 'hx-admin-lock-icon', '🔒');
    icon.setAttribute('aria-hidden', 'true');
    const title = h('h2', 'hx-admin-lock-title', 'Administração');
    const sub = h('p', 'hx-admin-lock-sub', 'Acesso restrito à LAN. Informe a senha dedicada do admin-agent.');
    const input = document.createElement('input');
    input.type = 'password';
    input.className = 'hx-input hx-admin-password';
    input.placeholder = 'Senha do admin-agent';
    input.autocomplete = 'current-password';
    input.setAttribute('aria-label', 'Senha do admin-agent');
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        enter();
      }
    });
    const error = h('div', 'hx-error', message || '');
    const submit = btn('Entrar', 'hx-btn-primary hx-admin-enter', () => enter());
    const hint = h(
      'p',
      'hx-admin-hint',
      'A senha fica apenas nesta aba (sessionStorage) e é enviada no header para a Pi.'
    );
    const row = h('div', 'hx-admin-lock-form', '');
    row.append(input, submit);
    card.append(icon, title, sub, row, error, hint);
    wrap.appendChild(card);
    clear(pane);
    pane.appendChild(wrap);
    input.focus();

    async function enter() {
      const pass = input.value.trim();
      if (!pass) {
        error.textContent = 'Informe a senha.';
        input.focus();
        return;
      }
      submit.disabled = true;
      submit.textContent = 'Verificando...';
      error.textContent = '';
      try {
        const { response, payload } = await request('/admin/ping', {}, pass);
        if (!response.ok || !payload || payload.ok === false) {
          throw new Error((payload && payload.error) || 'senha inválida');
        }
        sessionStorage.setItem(KEY, pass);
        unlocked = true;
        renderMain();
        await load(true);
      } catch (err) {
        sessionStorage.removeItem(KEY);
        unlocked = false;
        error.textContent = accessError(err);
        submit.disabled = false;
        submit.textContent = 'Entrar';
        input.select();
      }
    }
  }

  function renderLock(message) {
    refs = null;
    lockScreen(message);
  }

  function renderMain() {
    refs = null;
    clear(pane);
    const root = h('div', 'hx-admin', '');
    const head = h('div', 'hx-admin-head', '');
    const heading = h('div', 'hx-admin-heading', '');
    heading.append(
      h('h2', 'hx-admin-title', 'Administração'),
      h('div', 'hx-admin-sub', 'Containers Docker do Pi · acesso pela LAN')
    );
    const actions = h('div', 'hx-admin-head-actions', '');
    const refresh = btn('Atualizar', '', () => load(true));
    const logout = btn('Sair', '', () => {
      sessionStorage.removeItem(KEY);
      unlocked = false;
      renderLock('Sessão encerrada.');
    });
    actions.append(refresh, logout);
    head.append(heading, actions);

    const summary = h('div', 'hx-admin-summary', '');
    const toolbar = h('div', 'hx-admin-toolbar', '');
    const search = document.createElement('input');
    search.type = 'search';
    search.className = 'hx-input hx-admin-search';
    search.placeholder = 'Buscar serviço, imagem...';
    search.setAttribute('aria-label', 'Buscar serviço');
    search.addEventListener('input', () => {
      query = search.value.trim().toLowerCase();
      renderList();
    });
    const select = document.createElement('select');
    select.className = 'hx-select hx-admin-filter';
    select.setAttribute('aria-label', 'Filtrar serviços');
    for (const [value, label] of [
      ['all', 'Todos'],
      ['running', 'Rodando'],
      ['stopped', 'Parados'],
      ['problem', 'Com problema'],
    ]) {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = label;
      select.appendChild(option);
    }
    select.addEventListener('change', () => {
      filter = select.value;
      renderList();
    });
    const updated = h('span', 'hx-admin-updated', 'carregando...');
    toolbar.append(search, select, updated);

    const error = h('div', 'hx-admin-error', '');
    error.hidden = true;

    const deploySection = h('div', 'hx-admin-deploy', '');
    const deployRow = h('div', 'hx-admin-row', '');
    const deployMain = h('div', 'hx-admin-main', '');
    const deployName = h('div', 'hx-admin-name', 'Deploy do Aldebaran');
    const deployMeta = h('div', 'hx-admin-meta', '');
    const deployState = h('span', 'hx-admin-tone--neutral', 'ocioso');
    deployMeta.append(
      h('span', '', 'app Android'),
      h('span', 'hx-admin-sep', '·'),
      deployState
    );
    const deployMessage = h(
      'div',
      'hx-admin-meta hx-admin-meta--muted',
      'git pull + build + publish'
    );
    deployMain.append(deployName, deployMeta, deployMessage);
    const deployActions = h('div', 'hx-admin-actions', '');
    const deployUpdateBtn = btn('Atualizar git', '', () => triggerDeploy('update'));
    const deployBtn = btn('Build no GitHub e lançar', 'hx-btn-primary', () => triggerDeploy('deploy'));
    const deployLogBtn = btn('Log', '', () => toggleDeployLog());
    deployActions.append(deployUpdateBtn, deployBtn, deployLogBtn);
    deployRow.append(deployMain, deployActions);

    const deployOptions = h('div', 'hx-admin-deploy-options', '');
    const deployBumpLabel = document.createElement('label');
    const deployBump = document.createElement('input');
    deployBump.type = 'checkbox';
    deployBump.checked = true;
    deployBumpLabel.append(deployBump, document.createTextNode(
      ' Criar versão nova (patch) se a atual já estiver publicada'
    ));
    deployOptions.append(deployBumpLabel);

    const deployNotes = document.createElement('textarea');
    deployNotes.className = 'hx-input hx-admin-deploy-notes';
    deployNotes.rows = 3;
    deployNotes.maxLength = 4000;
    deployNotes.placeholder = 'O que mudou nesta versão? Uma linha por item (opcional)';
    deployNotes.setAttribute('aria-label', 'Notas do build');
    const deployLogNode = h('pre', 'hx-admin-deploy-log', '');
    deployLogNode.hidden = true;
    deploySection.append(deployRow, deployOptions, deployNotes, deployLogNode);

    const wakeSection = h('div', 'hx-admin-deploy', '');
    const wakeRow = h('div', 'hx-admin-row', '');
    const wakeMain = h('div', 'hx-admin-main', '');
    const wakeName = h('div', 'hx-admin-name', 'Ligar PC automaticamente');
    const wakeStatusEl = h('span', 'hx-admin-tone--neutral', 'verificando PC...');
    const wakeMeta = h('div', 'hx-admin-meta', '');
    wakeMeta.append(
      h('span', '', 'agenda semanal via Wake-on-LAN'),
      h('span', 'hx-admin-sep', '·'),
      wakeStatusEl
    );
    const wakeHint = h(
      'div',
      'hx-admin-meta hx-admin-meta--muted',
      'Horários no fuso do Pi · o PC é acordado pelo gaming-agent.'
    );
    wakeMain.append(wakeName, wakeMeta, wakeHint);
    const wakeActions = h('div', 'hx-admin-actions', '');
    const wakeNowBtn = btn('Ligar agora', '', () => wakeNow());
    const wakeNewBtn = btn('Nova agenda', 'hx-btn-primary', () => openWakeForm('new'));
    wakeActions.append(wakeNowBtn, wakeNewBtn);
    wakeRow.append(wakeMain, wakeActions);

    const wakeForm = h('div', 'hx-wake-form', '');
    wakeForm.hidden = true;

    const wakeLabelField = h('label', 'hx-wake-field', '');
    wakeLabelField.appendChild(h('span', '', 'Nome'));
    const wakeLabel = document.createElement('input');
    wakeLabel.type = 'text';
    wakeLabel.className = 'hx-input';
    wakeLabel.maxLength = 80;
    wakeLabel.placeholder = 'Ex.: Rotina da manhã';
    wakeLabel.setAttribute('aria-label', 'Nome da agenda');
    wakeLabelField.appendChild(wakeLabel);

    const wakeTimeField = h('label', 'hx-wake-field hx-wake-field--time', '');
    wakeTimeField.appendChild(h('span', '', 'Horário'));
    const wakeTime = document.createElement('input');
    wakeTime.type = 'time';
    wakeTime.className = 'hx-input';
    wakeTime.step = '60';
    wakeTime.setAttribute('aria-label', 'Horário da agenda');
    wakeTimeField.appendChild(wakeTime);

    const wakeDaysField = h('div', 'hx-wake-field', '');
    wakeDaysField.appendChild(h('span', '', 'Dias'));
    const wakeDaysBox = h('div', 'hx-wake-days', '');
    const wakeDayButtons = [];
    WAKE_DAYS.forEach((label, index) => {
      const dayBtn = h('button', 'hx-wake-day', label);
      dayBtn.type = 'button';
      dayBtn.dataset.day = String(index);
      dayBtn.setAttribute('aria-pressed', wakeDraftDays.has(index) ? 'true' : 'false');
      dayBtn.addEventListener('click', () => {
        if (wakeDraftDays.has(index)) wakeDraftDays.delete(index);
        else wakeDraftDays.add(index);
        renderWakeForm();
      });
      wakeDayButtons.push(dayBtn);
      wakeDaysBox.appendChild(dayBtn);
    });
    wakeDaysField.appendChild(wakeDaysBox);

    const wakeEnabledLabel = h('label', 'hx-wake-enabled', '');
    const wakeEnabled = document.createElement('input');
    wakeEnabled.type = 'checkbox';
    wakeEnabled.checked = true;
    wakeEnabledLabel.append(wakeEnabled, document.createTextNode(' Agenda ativa'));

    const wakeFormFields = h('div', 'hx-wake-fields', '');
    wakeFormFields.append(wakeLabelField, wakeTimeField);
    const wakeFormActions = h('div', 'hx-wake-actions', '');
    const wakeSaveBtn = btn('Salvar agenda', 'hx-btn-primary', () => saveWakeSchedule());
    const wakeCancelBtn = btn('Cancelar', '', () => closeWakeForm());
    wakeFormActions.append(wakeCancelBtn, wakeSaveBtn);
    const wakeFormError = h('div', 'hx-error', '');
    wakeForm.append(
      wakeFormFields,
      wakeDaysField,
      wakeEnabledLabel,
      wakeFormActions,
      wakeFormError
    );

    const wakeList = h('div', 'hx-admin-list', '');
    wakeSection.append(wakeRow, wakeForm, wakeList);

    const toolsSection = h('div', 'hx-admin-deploy', '');
    const toolsRow = h('div', 'hx-admin-row', '');
    const toolsMain = h('div', 'hx-admin-main', '');
    toolsMain.append(
      h('div', 'hx-admin-name', 'Ferramentas da Casa'),
      h(
        'div',
        'hx-admin-meta hx-admin-meta--muted',
        'Escolha quem pode usar as ferramentas de PC e Qwen (desligar, cancelar, iniciar/parar Qwen) no app.'
      )
    );
    const toolsActions = h('div', 'hx-admin-actions', '');
    const toolsSave = btn('Salvar', 'hx-btn-primary', () => saveTools());
    toolsActions.appendChild(toolsSave);
    toolsRow.append(toolsMain, toolsActions);
    const toolsBody = h('div', 'hx-admin-list', '');
    toolsSection.append(toolsRow, toolsBody);

    const list = h('div', 'hx-admin-list', '');
    const auditTitle = h('h3', 'hx-admin-section-title', 'Ações recentes');
    const audit = h('div', 'hx-admin-audit', '');
    root.append(head, deploySection, wakeSection, toolsSection, summary, toolbar, error, list, auditTitle, audit);
    pane.appendChild(root);

    refs = {
      root,
      summary,
      toolbar,
      search,
      select,
      updated,
      error,
      list,
      audit,
      refresh,
      deployState,
      deployMessage,
      deployUpdateBtn,
      deployBtn,
      deployBump,
      deployNotes,
      deployLogBtn,
      deployLog: deployLogNode,
      wakeStatus: wakeStatusEl,
      wakeNowBtn,
      wakeNewBtn,
      wakeForm,
      wakeLabel,
      wakeTime,
      wakeDayButtons,
      wakeEnabled,
      wakeSaveBtn,
      wakeCancelBtn,
      wakeFormError,
      wakeList,
      toolsBody,
      toolsSave,
    };
    renderTools();
    load(false);
  }

  function filteredServices() {
    return services.filter((service) => {
      if (filter === 'running' && service.state !== 'running') return false;
      if (filter === 'stopped' && service.state === 'running') return false;
      if (filter === 'problem' && !(service.health === 'unhealthy' || service.state === 'restarting')) return false;
      if (!query) return true;
      const text = [service.name, service.service, service.image, service.status, service.state]
        .join(' ')
        .toLowerCase();
      return text.includes(query);
    });
  }

  function renderSummary() {
    if (!refs) return;
    const counts = servicesSummary(services);
    clear(refs.summary);
    for (const [tone, label, value] of [
      ['ok', 'Rodando', counts.running],
      ['stopped', 'Parados', counts.stopped],
      ['bad', 'Com problema', counts.unhealthy],
      ['neutral', 'Total', counts.total],
    ]) {
      const item = h('div', 'hx-admin-stat', '');
      item.append(
        h('span', 'hx-admin-stat-value hx-admin-tone--' + tone, String(value)),
        h('span', 'hx-admin-stat-label', label)
      );
      refs.summary.appendChild(item);
    }
  }

  function renderList() {
    if (!refs) return;
    clear(refs.list);
    const items = filteredServices();
    if (!items.length) {
      refs.list.appendChild(h('div', 'hx-admin-empty', 'Nenhum serviço encontrado.'));
      return;
    }
    for (const service of items) {
      const row = h('div', 'hx-admin-row', '');
      const main = h('div', 'hx-admin-main', '');
      const nameLine = h('div', 'hx-admin-name', '');
      const dot = h('span', 'hx-admin-dot hx-admin-tone--' + stateTone(service), '');
      dot.setAttribute('aria-hidden', 'true');
      nameLine.appendChild(dot);
      nameLine.appendChild(h('span', '', service.name));
      if (service.critical) nameLine.appendChild(h('span', 'hx-admin-badge', 'crítico'));
      if (service.protected) nameLine.appendChild(h('span', 'hx-admin-badge hx-admin-badge--lock', 'protegido'));
      const meta = h('div', 'hx-admin-meta', '');
      meta.append(
        h('span', '', service.service),
        h('span', 'hx-admin-sep', '·'),
        h('span', 'hx-admin-tone--' + stateTone(service), stateLabel(service)),
        h('span', 'hx-admin-sep', '·'),
        h('span', '', service.status || 'sem status')
      );
      const detail = h('div', 'hx-admin-meta hx-admin-meta--muted', '');
      detail.append(h('span', '', service.image || 'imagem desconhecida'));
      if (service.ports && service.ports.length) {
        detail.append(h('span', 'hx-admin-sep', '·'));
        detail.append(h('span', '', service.ports.join(', ')));
      }
      main.append(nameLine, meta, detail);

      const actions = h('div', 'hx-admin-actions', '');
      const busy = busyService === service.service;
      if (service.can_start) {
        const start = btn('Iniciar', 'hx-admin-ok', () => confirmAction(service, 'start'));
        start.disabled = busy;
        actions.appendChild(start);
      }
      if (service.can_stop) {
        const stop = btn('Parar', 'hx-admin-danger', () => confirmAction(service, 'stop'));
        stop.disabled = busy;
        actions.appendChild(stop);
      }
      if (service.can_restart) {
        const restart = btn('Reiniciar', '', () => confirmAction(service, 'restart'));
        restart.disabled = busy;
        actions.appendChild(restart);
      }
      if (busy) actions.appendChild(h('span', 'hx-admin-busy', 'aguarde...'));
      if (!actions.childNodes.length) actions.appendChild(h('span', 'hx-admin-busy', 'sem ações'));
      row.append(main, actions);
      refs.list.appendChild(row);
    }
  }

  function renderAudit() {
    if (!refs) return;
    clear(refs.audit);
    if (!auditItems.length) {
      refs.audit.appendChild(h('div', 'hx-admin-empty', 'Nenhuma ação registrada.'));
      return;
    }
    for (const item of auditItems) {
      const row = h('div', 'hx-admin-audit-row', '');
      const when = h('span', 'hx-admin-audit-time', formatTime(item.ts));
      let text = '';
      if (item.event === 'auth_failed') {
        text = 'Senha inválida';
      } else if (item.event === 'action') {
        const labels = { start: 'Iniciar', stop: 'Parar', restart: 'Reiniciar' };
        text = `${labels[item.action] || item.action} ${item.service}`;
      } else if (item.event === 'deploy') {
        const label = item.action === 'update' ? 'Atualizar git' : 'Build do app';
        text = item.state ? `${label} (${deployLabel(item.state)})` : label;
      } else if (item.event === 'wake') {
        text = 'Ligar PC (manual)';
      } else if (item.event === 'wake_schedule') {
        const labels = {
          create: 'Criar agenda',
          update: 'Editar agenda',
          delete: 'Excluir agenda',
          run: item.client === 'scheduler' ? 'Agenda disparou' : 'Ligar pela agenda',
        };
        text = labels[item.action] || item.action || 'Agenda';
        if (item.label) text += ` · ${item.label}`;
      } else {
        text = item.event || 'evento';
      }
      const result = h(
        'span',
        'hx-admin-audit-result ' + (item.result === 'error' ? 'hx-admin-tone--bad' : 'hx-admin-tone--ok'),
        item.result === 'error' ? 'falhou' : (item.result ? 'ok' : '')
      );
      row.append(when, h('span', 'hx-admin-audit-text', text), result);
      refs.audit.appendChild(row);
    }
  }

  function renderError(message) {
    if (!refs) return;
    lastError = message || '';
    refs.error.hidden = !lastError;
    refs.error.textContent = lastError;
  }

  function renderWakeForm() {
    if (!refs || !refs.wakeForm) return;
    const open = wakeEditing === 'new' || !!wakeEditing;
    refs.wakeForm.hidden = !open;
    for (const dayBtn of refs.wakeDayButtons || []) {
      dayBtn.setAttribute(
        'aria-pressed',
        wakeDraftDays.has(Number(dayBtn.dataset.day)) ? 'true' : 'false'
      );
    }
    const saving = wakeBusy === 'save';
    refs.wakeSaveBtn.disabled = saving;
    refs.wakeSaveBtn.textContent = saving ? 'Salvando...' : 'Salvar agenda';
    refs.wakeNewBtn.disabled = saving;
    if (!open) refs.wakeFormError.textContent = '';
  }

  function openWakeForm(id) {
    if (!refs) return;
    if (id === 'new') {
      const next = new Date(Date.now() + 60 * 60 * 1000);
      const hour = String(next.getHours()).padStart(2, '0');
      wakeDraftDays = new Set([0, 1, 2, 3, 4]);
      refs.wakeLabel.value = 'Ligar PC';
      refs.wakeTime.value = `${hour}:00`;
      refs.wakeEnabled.checked = true;
      wakeEditing = 'new';
    } else {
      const schedule = wakeSchedules.find((item) => item.id === id);
      if (!schedule) return;
      wakeDraftDays = new Set(
        (Array.isArray(schedule.days) ? schedule.days : []).map(Number)
      );
      refs.wakeLabel.value = schedule.label || 'Ligar PC';
      refs.wakeTime.value = schedule.time || '07:00';
      refs.wakeEnabled.checked = !!schedule.enabled;
      wakeEditing = id;
    }
    refs.wakeFormError.textContent = '';
    renderWakeForm();
    refs.wakeLabel.focus();
  }

  function closeWakeForm() {
    wakeEditing = '';
    renderWakeForm();
    renderWake();
  }

  function renderWakeStatus() {
    if (!refs || !refs.wakeStatus) return;
    const node = refs.wakeStatus;
    if (wakeStatusError) {
      node.textContent = 'admin-agent sem resposta do gaming-agent';
      node.className = 'hx-admin-tone--warn';
      node.title = wakeStatusError;
      return;
    }
    if (wakeStatus && wakeStatus.available === false) {
      node.textContent = 'gaming-agent indisponível';
      node.className = 'hx-admin-tone--warn';
      node.title = wakeStatus.error || '';
      return;
    }
    const online = !!(wakeStatus && wakeStatus.online);
    node.textContent = online ? 'PC online' : 'PC desligado';
    node.className = 'hx-admin-tone--' + (online ? 'ok' : 'stopped');
    node.title = wakeStatus && wakeStatus.checked_at ? 'checado em ' + formatTime(wakeStatus.checked_at) : '';
  }

  async function loadWakeStatus() {
    if (!unlocked) return;
    try {
      const payload = await api('/admin/wake/status');
      wakeStatus = payload;
      wakeStatusError = '';
    } catch (error) {
      wakeStatus = null;
      wakeStatusError = accessError(error);
    }
    renderWakeStatus();
  }

  function renderWake() {
    if (!refs || !refs.wakeList) return;
    clear(refs.wakeList);
    if (!wakeSchedules.length) {
      refs.wakeList.appendChild(h(
        'div',
        'hx-admin-empty',
        'Nenhuma agenda ainda. Use “Nova agenda” para ligar o PC em dias e horários fixos.'
      ));
      return;
    }
    for (const schedule of wakeSchedules) {
      const row = h('div', 'hx-admin-row', '');
      const main = h('div', 'hx-admin-main', '');
      const nameLine = h('div', 'hx-admin-name', '');
      const tone = schedule.enabled
        ? (schedule.last_result === 'error' ? 'bad' : 'ok')
        : 'stopped';
      const dot = h('span', 'hx-admin-dot hx-admin-tone--' + tone, '');
      dot.setAttribute('aria-hidden', 'true');
      nameLine.appendChild(dot);
      nameLine.appendChild(h('span', '', schedule.label || 'Ligar PC'));
      if (!schedule.enabled) nameLine.appendChild(h('span', 'hx-admin-badge hx-admin-badge--lock', 'pausada'));
      const meta = h('div', 'hx-admin-meta', '');
      meta.append(
        h('span', '', schedule.time || '--:--'),
        h('span', 'hx-admin-sep', '·'),
        h('span', '', wakeDaysText(schedule.days))
      );
      const last = h(
        'div',
        'hx-admin-meta hx-admin-meta--muted ' +
          (schedule.last_result === 'error' ? 'hx-admin-tone--bad' : ''),
        wakeLastText(schedule)
      );
      main.append(nameLine, meta, last);

      const actions = h('div', 'hx-admin-actions', '');
      const busy = !!wakeBusy;
      const runBtn = btn(
        wakeBusy === 'run:' + schedule.id ? 'Enviando...' : 'Ligar agora',
        '',
        () => runWakeSchedule(schedule)
      );
      runBtn.disabled = busy;
      const editBtn = btn('Editar', '', () => openWakeForm(schedule.id));
      editBtn.disabled = busy;
      const toggleBtn = btn(
        schedule.enabled ? 'Pausar' : 'Ativar',
        '',
        () => toggleWakeSchedule(schedule)
      );
      toggleBtn.disabled = busy;
      const deleteBtn = btn('Excluir', 'hx-admin-danger', () => deleteWakeSchedule(schedule));
      deleteBtn.disabled = busy;
      actions.append(runBtn, editBtn, toggleBtn, deleteBtn);
      row.append(main, actions);
      refs.wakeList.appendChild(row);
    }
  }

  async function wakeNow() {
    if (wakeBusy) return;
    if (!window.confirm('Enviar Wake-on-LAN para o PC agora?')) return;
    wakeBusy = 'now';
    renderWakeForm();
    renderWake();
    try {
      await api('/admin/wake', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ confirm: 'wake' }),
      });
      toast('Pacote WOL enviado. O PC deve ligar em instantes.');
      setTimeout(loadWakeStatus, 4000);
    } catch (error) {
      toast('Falha ao ligar o PC: ' + accessError(error), false);
    } finally {
      wakeBusy = '';
      renderWakeForm();
      renderWake();
    }
  }

  async function runWakeSchedule(schedule) {
    if (wakeBusy) return;
    if (!window.confirm(`Enviar Wake-on-LAN agora pela agenda “${schedule.label || 'Ligar PC'}”?`)) {
      return;
    }
    wakeBusy = 'run:' + schedule.id;
    renderWakeForm();
    renderWake();
    try {
      await api('/admin/wake/schedules/' + encodeURIComponent(schedule.id) + '/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      toast('Pedido de WOL enviado.');
      await load(true);
      setTimeout(loadWakeStatus, 4000);
    } catch (error) {
      toast('Falha ao ligar o PC: ' + accessError(error), false);
    } finally {
      wakeBusy = '';
      renderWakeForm();
      renderWake();
    }
  }

  async function toggleWakeSchedule(schedule) {
    if (wakeBusy) return;
    wakeBusy = 'toggle:' + schedule.id;
    renderWakeForm();
    renderWake();
    try {
      await api('/admin/wake/schedules/' + encodeURIComponent(schedule.id), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          label: schedule.label,
          time: schedule.time,
          days: schedule.days,
          enabled: !schedule.enabled,
        }),
      });
      toast(schedule.enabled ? 'Agenda pausada.' : 'Agenda ativada.');
      await load(true);
    } catch (error) {
      toast('Falha ao alterar agenda: ' + accessError(error), false);
    } finally {
      wakeBusy = '';
      renderWakeForm();
      renderWake();
    }
  }

  async function deleteWakeSchedule(schedule) {
    if (wakeBusy) return;
    if (!window.confirm(`Excluir a agenda “${schedule.label || 'Ligar PC'}”?`)) return;
    wakeBusy = 'delete:' + schedule.id;
    renderWakeForm();
    renderWake();
    try {
      await api('/admin/wake/schedules/' + encodeURIComponent(schedule.id), {
        method: 'DELETE',
      });
      toast('Agenda excluída.');
      await load(true);
    } catch (error) {
      toast('Falha ao excluir agenda: ' + accessError(error), false);
    } finally {
      wakeBusy = '';
      renderWakeForm();
      renderWake();
    }
  }

  async function saveWakeSchedule() {
    if (!refs || wakeBusy) return;
    const time = refs.wakeTime.value.trim();
    const label = refs.wakeLabel.value.trim();
    const days = Array.from(wakeDraftDays).sort((a, b) => a - b);
    const errorNode = refs.wakeFormError;
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(time)) {
      errorNode.textContent = 'Informe um horário válido (HH:MM).';
      refs.wakeTime.focus();
      return;
    }
    if (!days.length) {
      errorNode.textContent = 'Escolha pelo menos um dia.';
      return;
    }
    if (!label) {
      errorNode.textContent = 'Dê um nome para a agenda.';
      refs.wakeLabel.focus();
      return;
    }
    const isNew = wakeEditing === 'new';
    const path = isNew
      ? '/admin/wake/schedules'
      : '/admin/wake/schedules/' + encodeURIComponent(wakeEditing);
    wakeBusy = 'save';
    errorNode.textContent = '';
    renderWakeForm();
    renderWake();
    try {
      await api(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          label,
          time,
          days,
          enabled: refs.wakeEnabled.checked,
        }),
      });
      toast(isNew ? 'Agenda criada.' : 'Agenda atualizada.');
      wakeEditing = '';
      await load(true);
    } catch (error) {
      errorNode.textContent = accessError(error);
    } finally {
      wakeBusy = '';
      renderWakeForm();
      renderWake();
    }
  }

  function deployTone(state) {
    if (state === 'success') return 'ok';
    if (state === 'failed') return 'bad';
    if (state === 'starting' || state === 'running') return 'warn';
    return 'neutral';
  }

  function deployLabel(state) {
    const labels = {
      idle: 'ocioso',
      starting: 'iniciando',
      running: 'rodando',
      success: 'ok',
      failed: 'falhou',
      unknown: 'desconhecido',
    };
    return labels[state] || state || 'ocioso';
  }

  function renderDeploy() {
    if (!refs || !refs.deployState) return;
    const state = (deploy && deploy.state) || 'idle';
    const action = (deploy && deploy.action) || 'deploy';
    const actionLabel = action === 'update' ? 'git' : 'build';
    const message = state === 'idle' ? '' : (deploy && deploy.message);
    const version = deploy && deploy.version ? `versão ${deploy.version}` : '';
    const when = deploy && deploy.updated_at
      ? new Date(deploy.updated_at).toLocaleString()
      : '';
    refs.deployState.textContent = deployLabel(state);
    refs.deployState.className = 'hx-admin-tone--' + deployTone(state);
    const parts = [];
    if (deploy && state !== 'idle') parts.push(actionLabel);
    if (message) parts.push(message);
    if (version) parts.push(version);
    if (when) parts.push(when);
    refs.deployMessage.textContent = parts.join(' · ') || 'pronto para atualizar ou buildar';
    const busy = state === 'starting' || state === 'running';
    refs.deployUpdateBtn.disabled = busy || deployBusy;
    refs.deployBtn.disabled = busy || deployBusy;
    refs.deployUpdateBtn.textContent = busy && action === 'update'
      ? 'Atualizando...'
      : 'Atualizar git';
    refs.deployBtn.textContent = busy && action === 'deploy'
      ? 'Build em andamento...'
      : 'Build no GitHub e lançar';
    refs.deployLogBtn.disabled = !deployLog.length;
    if (!refs.deployLog.hidden) {
      refs.deployLog.textContent = deployLog.join('\n') || 'sem log ainda';
    }
  }

  function toggleDeployLog() {
    if (!refs) return;
    refs.deployLog.hidden = !refs.deployLog.hidden;
    refs.deployLogBtn.textContent = refs.deployLog.hidden ? 'Log' : 'Ocultar log';
    if (!refs.deployLog.hidden) {
      refs.deployLog.textContent = deployLog.join('\n') || 'sem log ainda';
      refs.deployLog.scrollTop = refs.deployLog.scrollHeight;
    }
  }

  async function triggerDeploy(action) {
    if (deployBusy) return;
    const isUpdate = action === 'update';
    const ok = window.confirm(
      isUpdate
        ? 'Atualizar o git local agora?\n\nIsso só faz fetch/pull; não builda nem publica.'
        : 'Rodar o build no GitHub Actions e publicar o Aldebaran agora?\n\n' +
          'As notas do build serão usadas como changelog. ' +
          'Se a versão atual já estiver publicada, ela será incrementada. ' +
          'O workflow do GitHub costuma levar alguns minutos.'
    );
    if (!ok) return;
    deployBusy = true;
    renderDeploy();
    try {
      await api(isUpdate ? '/admin/deploy/update' : '/admin/deploy', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(isUpdate
          ? { confirm: 'update' }
          : {
              confirm: 'deploy',
              notes: (refs.deployNotes.value || '').trim(),
              bump: refs.deployBump.checked,
            }),
      });
      toast(isUpdate ? 'Atualização do git iniciada.' : 'Build iniciado.');
      setTimeout(() => { if (unlocked) load(true); }, 1000);
    } catch (error) {
      toast('Falha: ' + accessError(error), false);
    } finally {
      deployBusy = false;
      renderDeploy();
    }
  }

  function updateToolsSave() {
    if (!refs || !refs.toolsSave) return;
    refs.toolsSave.disabled = !toolsLoaded || toolsLoading || toolsSaving;
    refs.toolsSave.textContent = toolsSaving ? 'Salvando...' : 'Salvar';
  }

  function renderTools() {
    if (!refs || !refs.toolsBody) return;
    clear(refs.toolsBody);
    updateToolsSave();
    if (!toolsLoaded && (toolsLoading || !toolsError)) {
      refs.toolsBody.appendChild(h('div', 'hx-admin-empty', 'Carregando contas do Jellyfin...'));
      return;
    }
    if (toolsError) {
      refs.toolsBody.appendChild(h('div', 'hx-admin-error', toolsError));
      const retryRow = h('div', 'hx-admin-actions', '');
      const retry = btn('Tentar novamente', '', () => loadTools(true));
      retry.disabled = toolsLoading;
      retryRow.appendChild(retry);
      refs.toolsBody.appendChild(retryRow);
      return;
    }
    if (!toolsUsers.length) {
      refs.toolsBody.appendChild(h('div', 'hx-admin-empty', 'Nenhuma conta encontrada no Jellyfin.'));
      return;
    }
    for (const user of toolsUsers) {
      const id = String(user.id);
      const admin = !!user.isAdmin;
      const row = h('div', 'hx-admin-row', '');
      const main = h('div', 'hx-admin-main', '');
      const label = document.createElement('label');
      label.className = 'hx-admin-name';
      const box = document.createElement('input');
      box.type = 'checkbox';
      box.checked = admin || toolsAllowed.includes(id);
      box.disabled = admin;
      box.dataset.userId = id;
      label.append(box, document.createTextNode(user.name || id));
      main.appendChild(label);
      if (admin) {
        main.appendChild(h('div', 'hx-admin-meta hx-admin-meta--muted', 'admin — sempre pode'));
      }
      row.appendChild(main);
      refs.toolsBody.appendChild(row);
    }
  }

  async function loadTools(force) {
    if (!unlocked || toolsLoading) return;
    if (toolsLoaded && !force) return;
    toolsLoading = true;
    toolsError = '';
    renderTools();
    try {
      let response = null;
      let payload = null;
      try {
        response = await fetch(MEDIA + '/tools/users', { cache: 'no-store' });
        try { payload = await response.json(); } catch (error) { payload = null; }
      } catch (error) {
        response = null;
      }
      if (!response || !response.ok || !payload || payload.ok === false || !Array.isArray(payload.users)) {
        toolsUsers = [];
        toolsLoaded = false;
        toolsError = 'Não foi possível carregar as contas do Jellyfin.';
        return;
      }
      const policy = await api('/admin/tools-policy');
      toolsUsers = payload.users;
      toolsAllowed = Array.isArray(policy.allowed) ? policy.allowed.map(String) : [];
      toolsLoaded = true;
    } catch (error) {
      toolsUsers = [];
      toolsLoaded = false;
      toolsError = 'Não foi possível carregar as permissões das ferramentas: ' + accessError(error);
    } finally {
      toolsLoading = false;
      renderTools();
    }
  }

  async function saveTools() {
    if (toolsSaving || !refs || !refs.toolsBody) return;
    const allowed = [];
    for (const box of refs.toolsBody.querySelectorAll('input[type="checkbox"]')) {
      if (box.checked && !box.disabled) allowed.push(box.dataset.userId);
    }
    toolsSaving = true;
    updateToolsSave();
    try {
      const payload = await api('/admin/tools-policy', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ allowed }),
      });
      toolsAllowed = Array.isArray(payload.allowed) ? payload.allowed.map(String) : allowed;
      toast('Permissões salvas.');
    } catch (error) {
      toast('Falha: ' + accessError(error), false);
    } finally {
      toolsSaving = false;
      updateToolsSave();
    }
  }

  function renderData() {
    if (!refs) return;
    renderSummary();
    renderList();
    renderAudit();
    renderDeploy();
    renderWakeForm();
    renderWake();
    renderWakeStatus();
    refs.updated.textContent = updatedAt
      ? 'atualizado ' + new Date(updatedAt).toLocaleTimeString()
      : 'atualizando...';
    refs.updated.title = updatedAt || '';
  }

  async function load(force) {
    if (loading || !unlocked) return;
    loading = true;
    if (!toolsLoaded || force) loadTools(force);
    if (force && refs && refs.refresh) {
      refs.refresh.disabled = true;
      refs.refresh.textContent = 'Atualizando...';
    }
    try {
      const [servicesPayload, auditPayload, deployPayload, wakePayload] = await Promise.all([
        api('/admin/services'),
        api('/admin/audit?limit=8'),
        api('/admin/deploy?lines=80').catch(() => ({ deploy: null, log_tail: [] })),
        api('/admin/wake/schedules').catch(() => null),
      ]);
      services = servicesPayload.services || [];
      auditItems = auditPayload.items || [];
      deploy = deployPayload.deploy || null;
      deployLog = deployPayload.log_tail || [];
      if (wakePayload) wakeSchedules = wakePayload.schedules || [];
      updatedAt = servicesPayload.generated_at || new Date().toISOString();
      renderError('');
      renderData();
      loadWakeStatus();
    } catch (error) {
      if (unlocked) renderError(accessError(error));
    } finally {
      loading = false;
      if (refs && refs.refresh) {
        refs.refresh.disabled = false;
        refs.refresh.textContent = 'Atualizar';
      }
    }
  }

  async function askConfirm(service, action) {
    const labels = { start: 'Iniciar', stop: 'Parar', restart: 'Reiniciar' };
    const label = labels[action] || action;
    const critical = !!service.critical;
    return new Promise((resolve) => {
      const backdrop = h('div', 'hx-backdrop', '');
      const shell = h('div', 'hx-shell hx-admin-dialog', '');
      shell.setAttribute('role', 'dialog');
      shell.setAttribute('aria-modal', 'true');
      shell.setAttribute('aria-labelledby', 'hx-admin-dialog-title');
      shell.tabIndex = -1;

      const head = h('div', 'hx-head', '');
      const title = h('h2', 'hx-head-title', `${label} ${service.name}`);
      title.id = 'hx-admin-dialog-title';
      const close = btn('Fechar', '', () => finish(false));
      head.append(title, close);

      const body = h('div', 'hx-body', '');
      const message = h(
        'p',
        'hx-admin-dialog-text',
        action === 'stop'
          ? 'O container será parado. Ele pode ficar indisponível até você iniciá-lo novamente.'
          : action === 'restart'
            ? 'O container será reiniciado. Haverá uma breve indisponibilidade.'
            : 'O container será iniciado.'
      );
      body.appendChild(message);
      if (critical) {
        body.appendChild(h(
          'div',
          'hx-admin-dialog-warn',
          'Serviço crítico: outros serviços ou a própria dashboard podem depender dele.'
        ));
      }
      let input = null;
      if (critical) {
        const field = h('div', 'hx-admin-dialog-field', '');
        field.appendChild(h('label', '', `Digite ${service.service} para confirmar`));
        input = document.createElement('input');
        input.type = 'text';
        input.className = 'hx-input';
        input.autocomplete = 'off';
        input.placeholder = service.service;
        field.appendChild(input);
        body.appendChild(field);
      }
      const error = h('div', 'hx-error', '');
      body.appendChild(error);

      const actions = h('div', 'hx-admin-dialog-actions', '');
      const cancel = btn('Cancelar', '', () => finish(false));
      const confirm = btn(label, action === 'stop' ? 'hx-admin-danger' : 'hx-btn-primary', () => {
        if (critical && input.value.trim() !== service.service) {
          error.textContent = `Digite exatamente "${service.service}".`;
          input.focus();
          return;
        }
        finish(true);
      });
      actions.append(cancel, confirm);
      shell.append(head, body, actions);
      document.body.append(backdrop, shell);

      const previous = document.activeElement;
      const onKey = (event) => {
        if (event.key === 'Escape') {
          event.preventDefault();
          finish(false);
        }
      };
      document.addEventListener('keydown', onKey);
      backdrop.addEventListener('click', () => finish(false));
      if (input) input.focus();
      else confirm.focus();

      function finish(value) {
        document.removeEventListener('keydown', onKey);
        backdrop.remove();
        shell.remove();
        if (previous && previous.isConnected && typeof previous.focus === 'function') {
          previous.focus();
        }
        resolve(value);
      }
    });
  }

  async function performAction(service, action) {
    const ok = await askConfirm(service, action);
    if (!ok) return;
    busyService = service.service;
    renderList();
    try {
      await api(
        '/admin/services/' + encodeURIComponent(service.service) + '/' + action,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ confirm: service.service }),
        }
      );
      const labels = { start: 'iniciado', stop: 'parado', restart: 'reiniciado' };
      toast(`${service.name} ${labels[action] || action}.`);
      await new Promise((resolve) => setTimeout(resolve, 800));
      await load(true);
      setTimeout(() => { if (unlocked) load(true); }, 3500);
    } catch (error) {
      toast('Falha: ' + accessError(error), false);
      await load(true);
    } finally {
      busyService = '';
      renderList();
    }
  }

  function confirmAction(service, action) {
    performAction(service, action);
  }

  function activate() {
    if (unlocked) {
      load(false);
      return;
    }
    const stored = sessionStorage.getItem(KEY);
    if (stored) {
      (async () => {
        try {
          const { response, payload } = await request('/admin/ping', {}, stored);
          if (!response.ok || !payload || payload.ok === false) {
            throw new Error((payload && payload.error) || 'senha inválida');
          }
          unlocked = true;
          renderMain();
          await load(true);
        } catch (error) {
          sessionStorage.removeItem(KEY);
          unlocked = false;
          renderLock(accessError(error));
        }
      })();
      return;
    }
    renderLock('');
  }

  renderLock('');
  setInterval(() => {
    if (!pane.hidden && unlocked && !loading && document.visibilityState === 'visible') {
      load(false);
    }
  }, REFRESH_MS);

  return { activate };
}
