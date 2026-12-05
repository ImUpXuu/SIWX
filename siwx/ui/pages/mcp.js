/* MCP 配置页 —— 服务器信息 / 工具开关 / 调用日志 */
const { esc, fetchJSON, toast } = window.SX;

function el(id) { return document.getElementById(id); }

let pollTimer = null;
let destroyed = false;   // 存活哨兵：首次拉取的 await 窗口内切页时，拦截定时器建立与 DOM 回写

/** 单个工具开关行（内置与插件工具同形状） */
function toolRow(t) {
  return `
    <label class="m-tool">
      <input type="checkbox" data-t="${esc(t.name)}" ${t.enabled ? 'checked' : ''}>
      <div><b>${esc(t.name)}</b><span>${esc(t.description)}</span></div>
    </label>`;
}

async function load() {
  try {
    const info = await fetchJSON('/api/mcp/info');
    const cmd = info.command;
    el('m-cmd').textContent = `"${cmd.command}" ${cmd.args.join(' ')}`;
    el('m-json').textContent = info.client_config;
    el('m-path').textContent = info.config_path;
    // 审计 A2：插件工具与内置工具分区展示——插件工具的权限等同插件本身
    // （任意 Python 执行），必须让用户看清来源区别
    const builtin = info.tools.filter(t => t.owner !== 'plugin');
    const plugin = info.tools.filter(t => t.owner === 'plugin');
    el('m-tools').innerHTML = info.tools.length
      ? (builtin.map(toolRow).join('') +
        (plugin.length ? `
      <div class="m-plugin-zone">
        <div class="m-plugin-head">以下工具由插件提供，权限等同插件本身（任意 Python 执行）</div>
        ${plugin.map(toolRow).join('')}
      </div>` : ''))
      : '<div class="empty">暂无注册工具</div>';
  } catch (e) {
    el('m-tools').innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
  el('m-save').addEventListener('click', save);
  el('m-all').addEventListener('click', () => setAllTools(true));
  el('m-none').addEventListener('click', () => setAllTools(false));
  document.querySelectorAll('.copy-btn').forEach(b => {
    b.addEventListener('click', () => copy(b.dataset.target, b));
  });

  // 启动 MCP 调用日志轮询
  pollLogs();
}

function setAllTools(on) {
  el('m-tools').querySelectorAll('input[type=checkbox]').forEach(cb => {
    cb.checked = on;
  });
}

async function save() {
  const tools = {};
  el('m-tools').querySelectorAll('input[type=checkbox]').forEach(cb => {
    tools[cb.dataset.t] = cb.checked;
  });
  const btn = el('m-save');
  btn.disabled = true;
  try {
    await fetchJSON('/api/mcp/config', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ tools }),
    });
    const msg = el('m-save-msg');
    if (msg) {
      msg.textContent = '已保存';
      setTimeout(() => { if (msg.isConnected) msg.textContent = ''; }, 3000);
    }
    toast('MCP 工具配置已保存');
  } catch (e) {
    toast('保存失败：' + e.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function copy(target, btn) {
  const text = el(target)?.textContent ?? '';
  const ok = await window.SX.copyText(text);
  if (!btn.isConnected) return;
  if (ok) {
    btn.textContent = '已复制';
    setTimeout(() => { if (btn.isConnected) btn.textContent = '复制'; }, 1500);
  } else {
    toast('复制失败，请手动选择', true);
  }
}

// ── MCP 调用日志 ───────────────────────────────────────────────

async function pollLogs() {
  if (pollTimer) clearInterval(pollTimer);
  const box = el('m-log');
  const render = (lines) => {
    // 用户上翻阅读时不再强制拽回底部（距底 >40px 视为正在阅读）
    const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    box.innerHTML = lines.map(ln => {
      let cls = 'log-line';
      if (ln.includes('[ERROR]')) cls += ' err';
      else if (ln.includes('完成')) cls += ' ok';
      return `<div class="${cls}">${esc(ln)}</div>`;
    }).join('') || '<div class="log-line dim">暂无日志…</div>';
    if (stick) box.scrollTop = box.scrollHeight;
  };
  const fetchLogs = async () => {
    if (destroyed || document.hidden) return;   // 已销毁或后台标签页：暂停轮询
    try {
      const d = await fetchJSON('/api/mcp/logs?limit=200');
      if (destroyed) return;                    // 拉取期间已销毁：丢弃响应，不写已脱离 DOM 的节点
      render(d.logs || []);
      el('m-log-meta').textContent = `日志文件: ${d.path || ''} · 共 ${d.total || 0} 行（最近）`;
    } catch (e) {
      if (destroyed) return;
      box.innerHTML = `<div class="log-line">获取日志失败: ${esc(e.message)}</div>`;
    }
  };
  await fetchLogs();
  if (destroyed) return;                       // 首次拉取期间已切页：不再建立定时器
  pollTimer = setInterval(fetchLogs, 2000);
}

export async function init() { destroyed = false; await load(); }
export function destroy() {
  destroyed = true;
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}
