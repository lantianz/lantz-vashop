const $ = id => document.getElementById(id);
let token = '';
let generation = 0;
let timer;
let qrUrl;
let shownQrId;
let linked = false;

async function request(path, auth, options = {}) {
  const response = await fetch('/api/v1' + path, {
    ...options,
    headers: {Authorization: `Bearer ${auth}`, ...options.headers},
    cache: 'no-store'
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    const detail = error.detail;
    throw new Error(detail?.message || `请求失败 (${response.status})`);
  }
  return response;
}

async function json(path, auth, options) {
  return (await request(path, auth, options)).json();
}

function notice(message = '') {
  $('message').textContent = message;
}

function clearQr() {
  if (qrUrl) URL.revokeObjectURL(qrUrl);
  qrUrl = null;
  shownQrId = null;
  $('qr').hidden = true;
  $('qr').removeAttribute('src');
}

function stopPolling() {
  generation++;
  clearTimeout(timer);
  clearQr();
}

function showStatus(status) {
  linked = status.qq_linked;
  $('badge').textContent = linked ? '已绑定' : '待登录';
  $('login-message').textContent = status.message;
  $('login').textContent = linked ? '重新绑定 QQ' : 'QQ 扫码登录';
  $('logout').disabled = !linked && !['starting', 'waiting', 'scanned'].includes(status.state);
}

async function queryShop(current = generation) {
  const auth = token;
  $('shop').disabled = true;
  try {
    const data = await json('/shop/today', auth);
    if (current !== generation) return;
    $('date').textContent = `${data.date} · ${data.skins.length} 款皮肤`;
    $('skins').replaceChildren(...data.skins.map(skin => {
      const li = document.createElement('li');
      li.textContent = skin.name;
      return li;
    }));
    notice();
  } catch (error) {
    if (current !== generation) return;
    $('date').textContent = '';
    $('skins').replaceChildren();
    notice(error.message);
    const status = await json('/qq/login', auth).catch(() => null);
    if (status && current === generation) showStatus(status);
  } finally {
    if (current === generation) $('shop').disabled = false;
  }
}

async function poll(current) {
  if (current !== generation) return;
  const auth = token;
  try {
    const status = await json('/qq/login', auth);
    if (current !== generation) return;
    showStatus(status);
    if (status.has_qr && status.login_id !== shownQrId) {
      const response = await request(`/qq/login/${status.login_id}/qr`, auth);
      const blob = await response.blob();
      if (current !== generation) return;
      clearQr();
      qrUrl = URL.createObjectURL(blob);
      shownQrId = status.login_id;
      $('qr').src = qrUrl;
      $('qr').hidden = false;
    }
    if (['starting', 'waiting', 'scanned'].includes(status.state)) {
      timer = setTimeout(() => poll(current), 1500);
      return;
    }
    clearQr();
    if (status.state === 'success') await queryShop(current);
  } catch (error) {
    if (current === generation) {
      notice(error.message);
      clearQr();
    }
  }
}

async function connect() {
  stopPolling();
  const current = generation;
  token = $('token').value.trim();
  $('panel').hidden = true;
  $('connect').disabled = true;
  $('shop').disabled = false;
  $('login').disabled = false;
  $('date').textContent = '';
  $('skins').replaceChildren();
  try {
    const user = await json('/me', token);
    if (current !== generation) return;
    $('account').textContent = `已连接 · ${user.label}`;
    $('panel').hidden = false;
    notice();
    const status = await json('/qq/login', token);
    if (current !== generation) return;
    showStatus(status);
    if (['starting', 'waiting', 'scanned'].includes(status.state)) await poll(current);
  } catch (error) {
    if (current === generation) {
      $('account').textContent = '未连接';
      notice(error.message);
    }
  } finally {
    if (current === generation) $('connect').disabled = false;
  }
}

$('create').addEventListener('click', async () => {
  $('create').disabled = true;
  $('new-token').hidden = true;
  try {
    const user = await json('/users', $('admin').value.trim(), {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({label: $('label').value.trim()})
    });
    $('admin').value = '';
    $('issued').value = user.token;
    $('new-token').hidden = false;
    $('token').value = user.token;
    await connect();
  } catch (error) {
    notice(error.message);
  } finally {
    $('create').disabled = false;
  }
});
$('connect').addEventListener('click', connect);
$('login').addEventListener('click', async () => {
  stopPolling();
  const current = generation;
  const auth = token;
  $('shop').disabled = false;
  $('login').disabled = true;
  try {
    notice();
    const status = await json(`/qq/login?rebind=${linked}`, auth, {method: 'POST'});
    if (current !== generation) return;
    showStatus(status);
    await poll(current);
  } catch (error) {
    if (current === generation) notice(error.message);
  } finally {
    if (current === generation) $('login').disabled = false;
  }
});
$('logout').addEventListener('click', async () => {
  stopPolling();
  const current = generation;
  const auth = token;
  $('shop').disabled = false;
  $('login').disabled = false;
  try {
    await json('/qq/session', auth, {method: 'DELETE'});
    if (current !== generation) return;
    $('date').textContent = '';
    $('skins').replaceChildren();
    notice('已解除 QQ 绑定');
    const status = await json('/qq/login', auth);
    if (current === generation) showStatus(status);
  } catch (error) {
    if (current === generation) notice(error.message);
  }
});
$('shop').addEventListener('click', () => queryShop());
