const start = document.getElementById('start');
const statusText = document.getElementById('status');
const qr = document.getElementById('qr');
const command = document.getElementById('command');
const ticket = window.location.hash.slice(1);
let qrUrl;

async function request(path, options) {
  const response = await fetch('/api/v1/qq/group/' + path, {cache: 'no-store', ...options});
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const error = new Error(data.detail?.message || '请求失败，请稍后重试');
    error.status = response.status;
    throw error;
  }
  return response;
}

function clearQr() {
  if (qrUrl) URL.revokeObjectURL(qrUrl);
  qrUrl = null;
  qr.hidden = true;
  qr.removeAttribute('src');
}

async function poll(headers) {
  try {
    const state = await (await request('status', {headers})).json();
    statusText.textContent = state.message || '正在生成 QQ 登录码';
    if (state.confirmation) {
      clearQr();
      command.value = '/瓦 确认 ' + state.confirmation;
      document.getElementById('confirmation').hidden = false;
      return;
    }
    if (['starting', 'waiting', 'scanned'].includes(state.state)) {
      if (state.has_qr && !qrUrl) {
        const response = await request('qr', {headers}).catch(error => {
          if (error.status !== 404) throw error;
        });
        if (response) {
          qrUrl = URL.createObjectURL(await response.blob());
          qr.src = qrUrl;
          qr.hidden = false;
        }
      }
      setTimeout(() => poll(headers), 1500);
      return;
    }
  } catch (error) {
    statusText.textContent = error.message;
  }
  clearQr();
  start.disabled = false;
}

if (!/^[A-Za-z0-9_-]{32}$/.test(ticket)) {
  start.disabled = true;
  statusText.textContent = '请从群里 /瓦 登录 的回复打开绑定入口';
}

start.addEventListener('click', async () => {
  start.disabled = true;
  statusText.textContent = '正在生成 QQ 登录码';
  try {
    const response = await request('start', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ticket})
    });
    const {browser_token} = await response.json();
    await poll({Authorization: 'Bearer ' + browser_token});
  } catch (error) {
    statusText.textContent = error.message;
    start.disabled = false;
  }
});

document.getElementById('copy').addEventListener('click', async () => {
  command.select();
  try {
    await navigator.clipboard.writeText(command.value);
    statusText.textContent = '已复制，请回到原群发送确认命令。';
  } catch {
    statusText.textContent = '请手动复制已选中的命令。';
  }
});
