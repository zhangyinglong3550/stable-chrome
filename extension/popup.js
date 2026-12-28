const statusEl = document.getElementById('bridge');
document.getElementById('extId').textContent = chrome.runtime.id;

async function check() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 2500);
  try {
    const res = await fetch('http://127.0.0.1:19527/doctor', { cache: 'no-store', signal: controller.signal });
    const { extension } = await res.json();
    const states = {
      ready: '在线', connecting: '等待首次轮询', executing: '执行命令中',
      sw_silent: '未收到扩展心跳', command_stuck: '命令超时', poll_stalled: '轮询停滞',
    };
    statusEl.textContent = states[extension.status] || (extension.online ? '在线' : '等待扩展连接');
    statusEl.className = extension.online ? 'ok' : 'bad';
  } catch (e) {
    statusEl.className = 'bad';
    statusEl.textContent = 'Bridge 无响应，请运行 sbc recover';
    console.warn('[stable-chrome] doctor failed', e);
  } finally {
    clearTimeout(timer);
  }
}

document.getElementById('retry').addEventListener('click', async () => {
  try {
    await chrome.runtime.sendMessage({ type: 'stable-chrome-wake' });
    setTimeout(check, 350);
  } catch (e) {
    statusEl.textContent = '后台未响应，请重新加载扩展';
    console.warn('[stable-chrome] wake failed', e);
  }
});
document.getElementById('reload').addEventListener('click', () => chrome.runtime.reload());
check();
