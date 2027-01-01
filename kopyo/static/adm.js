// Handing a request to ADM: which agent does it, and with which model.
import { act, button, cap, dialog, fill, get, h, ico, post, toast } from './ui.js';

// "Codex on nas", "Claude Code (through telerouter)"
export const runnerName = r => r.label;
export const defaultName = model => model ? `Default (${model})` : 'Default, the agent decides';
const MODEL = /^[A-Za-z0-9._:/[\]@+-]{1,100}$/, MOST = 60;

// A choice that opens into a search box and a list. Some agents offer hundreds of models, and any other name can be typed.
// value '' is the default. It opens in the flow of the page, so nothing is cut off at the edge of a dialog.
export function modelPicker(label, onchange) {
  let models = [], fallback = '', value = '';
  const text = h('input', { type: 'text', placeholder: 'Search or type a name', 'aria-label': `${label}: search or type a name`, autocomplete: 'off', autocapitalize: 'none', spellcheck: 'false', oninput: () => list() });
  const items = h('.mlist', { role: 'listbox', 'aria-label': label }), pane = h('.mpane', { hidden: true }, h('label.search', ico('search'), text), items);
  const said = h('span'), face = h('button.mface', { type: 'button', 'aria-expanded': 'false', 'aria-label': label, onclick: () => open(pane.hidden) }, said, ico('down1'));
  const open = on => { pane.hidden = !on; face.setAttribute('aria-expanded', String(on)); if (on) { text.value = ''; list(); if (matchMedia('(hover: hover)').matches) text.focus(); } };
  const name = () => { said.textContent = value || defaultName(fallback); face.setAttribute('aria-label', `${label}: ${said.textContent}`); };
  const choose = v => { const other = v !== value; value = v; name(); open(false); face.focus({ focusVisible: false }); if (other) onchange?.(v); };
  const item = (v, words) => h('button.opt', { type: 'button', role: 'option', 'aria-selected': String(v === value), onclick: () => choose(v) }, ico('check'), h('span', words));
  const list = () => {
    const q = text.value.trim(), low = q.toLowerCase(), hits = models.filter(m => m.toLowerCase().includes(low)).sort((a, b) => (b.toLowerCase() === low) - (a.toLowerCase() === low));
    const own = !models.includes(value) && value && value.toLowerCase().includes(low) ? [value] : [];
    fill(items, (!q || 'default'.startsWith(low)) && item('', defaultName(fallback)), [...own, ...hits.slice(0, MOST)].map(m => item(m, m)),
      q && ![...models, value].includes(q) && (MODEL.test(q) ? item(q, `Use “${q}”`) : h('p', 'A name has no spaces or special characters.')),
      hits.length > MOST && h('p', `${hits.length - MOST} more. Type to find one.`));
  };
  pane.addEventListener('keydown', e => {
    const all = [...items.querySelectorAll('button')], at = all.indexOf(document.activeElement);
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); e.stopPropagation(); (all[at + (e.key === 'ArrowDown' ? 1 : -1)] || (at <= 0 && e.key === 'ArrowUp' ? text : all.at(-1)))?.focus({ focusVisible: true }); }
    else if (e.key === 'Enter' && e.target === text) { e.preventDefault(); (text.value.trim() ? all[0] : null)?.click(); }
    else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); open(false); face.focus(); }
  });
  const el = h('.mpick', face, pane);
  Object.defineProperty(el, 'value', { get: () => value });
  el.set = (m, standard, v = '') => { models = m; fallback = standard; value = v; name(); open(false); };
  return el;
}

export async function giveToAdm(r, changed, btn) {
  const here = location.hash, a = await act(btn, () => get('/api/admin/adm'));
  if (!a || location.hash !== here) return;
  const ready = a.runners.filter(x => !x.problem);
  if (!ready.length) {
    const d = dialog('No agent is ready', h('p', a.runners.length ? 'ADM needs an agent to do the work, and none of yours can take a job now:' : 'ADM needs an agent to do the work: Claude Code, Codex or Hermes on one of your machines. None is set up yet.'),
      a.runners.length > 0 && h('ul.rows', a.runners.map(x => h('li', h('.hit', h('span', h('b', runnerName(x)), h('small', cap(x.problem))))))),
      h('.formend', h('a.btn.pri', { href: '#/agents' }, 'Open the ADM settings'), button('Cancel', () => d.close(), 'quiet')));
    return;
  }
  let run = ready.find(x => x.id === a.agent.default_runner) || ready[0];
  const model = modelPicker('Model'), take = x => { run = x; model.set(x.models, x.default_model); model.querySelector("button").disabled = x.id === "builtin-hermes"; };
  const agents = h('.picks', { role: 'radiogroup', 'aria-label': 'Agent' }, a.runners.map(x => h('label.pick' + (x.problem ? '.not' : ''), h('input', { type: 'radio', name: 'runner', value: x.id, checked: x === run, disabled: !!x.problem, onchange: () => take(x) }),
    h('span', h('b', runnerName(x)), (x.problem || x.id === a.agent.default_runner) && h('small', x.problem ? cap(x.problem) : 'Your default')))));
  take(run);
  const d = dialog(`Give ${r.title} to ADM`, h('p', 'An agent looks for a better copy and puts it into your library.'), h('h3', 'Agent'), agents, h('h3', 'Model'), model,
    h('.formend', button('Start', b => act(b, async () => {
      await post(`/api/admin/requests/${r.id}/adm`, { runner: run.id, model: model.value });
      d.close(); toast(`${run.agent} is looking for ${r.title}`); await changed();
    }), 'pri'), button('Cancel', () => d.close(), 'quiet')));
}
