// Shared navigation for the web and the held TV shell. The player uses the status text alone.
import { TV, button, dialog, h, ico, me } from './ui.js';

const TABS = [['home', 'Home', 'home'], ['movies', 'Movies', 'film'], ['shows', 'Shows', 'tv'],
  ['discover', 'Discover', 'compass'], ['admin', 'Admin', 'gear']];

export const banner = h('span.adm-status', { role: 'status' });
const activity = h('button.activity', { hidden: true, onclick: () => {
  const d = dialog('ADM activity', h('p', banner.textContent), h('.formend', button('Close', () => d.close(), 'pri')));
} });

export function setActivityText(text) {
  activity.hidden = !text;
  if (banner.textContent !== text) banner.textContent = text;
}

export function navigation(at) {
  const u = me.user;
  const find = () => { if (location.hash === '#/discover/search') document.querySelector('.search input')?.focus(); };
  const tabs = TABS.filter(([k]) => k !== 'admin' || u.role === 'admin' && !TV).map(([k, label, icon]) =>
    h('a', { href: '#/' + k, 'aria-current': k === at && 'page', onclick: () => {
      if (location.hash === '#/' + k) scrollTo({ top: 0, behavior: 'smooth' });
    } }, ico(icon), h('span', label)));
  activity.append(banner);
  return h('header.top',
    h('a.brand', { href: '#/home', 'aria-label': 'Kopyo home' }, 'kopyo'),
    h('nav.tabs', { 'aria-label': 'Main' }, tabs),
    activity,
    h('.side', h('a.round', { href: '#/discover/search', 'aria-label': 'Search', title: 'Search', onclick: find }, ico('search')),
      h('a.me', { href: '#/account', title: 'Your account', 'aria-label': `Your account, ${u.username}`,
        'aria-current': at === 'account' && 'page' }, h('i.av', u.username[0]), h('span', u.username))));
}
