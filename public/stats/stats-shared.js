// Shared fetch/normalize logic for the three stats pages (index.html,
// player.html, deck.html). This used to be pasted identically into all three
// files' own <script> blocks (a known, flagged duplication risk - every past
// fix here had to be hand-applied three times). Extracted into one file since
// the data source itself changed (Google Sheets -> the app's own Postgres-
// backed API) and all three files needed editing anyway.
//
// Everything from here through normalizeStatsData() replaces what used to be
// gvizUrl/parseCSV/rowsToObjects/field/fetchSheet/fetchPlayerPfps/init() plus
// the "// ---------- normalize ----------" block at the top of each page's
// own renderAsync(). Each page's own page-specific rendering (players/decks/
// seats/awards/etc. sections) is unchanged and consumes the exact same
// variable names this now hands it.

const STATS_API_BASE = 'https://edh-backend.onrender.com';

const MANA_COLORS = { W:'#F4EFDD', U:'#3E7FC1', B:'#4A4750', R:'#B8402F', G:'#3C7A4C', C:'#9A958A' };
const COLOR_NAMES = { W:'White', U:'Blue', B:'Black', R:'Red', G:'Green', C:'Colorless' };

function escapeHTML(value){
  return String(value ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[ch]);
}

// Normalize a name for tolerant/case-insensitive matching (e.g. matching a
// deck name against its owner's active-deck set). Lowercase, strip everything
// but letters+digits.
function normKey(s){ return String(s || '').toLowerCase().replace(/[^a-z0-9]/g, ''); }

// ---------- making numbers self-explanatory ----------
// Every percentage should carry the sample it came from, so "100%" from one game
// can't pass for a trend. Renders inside .hbar-val: the % on top, "wins/games" below.
function pctN(rate, wins, n, unit){
  const sub = n ? `${wins}/${n}${unit ? ' ' + unit : ''}` : 'no games';
  return `${rate == null ? '—' : pct(rate)}<span class="hbar-n">${sub}</span>`;
}
// A one-line "what this is based on" note under a section description.
function isLink(v){ return typeof v === 'string' && /^https?:\/\/\S+$/i.test(v.trim()); }

async function fetchStatsJSON(){
  const [statsRes, playersRes] = await Promise.all([
    fetch(`${STATS_API_BASE}/stats/data`),
    fetch(`${STATS_API_BASE}/players`),
  ]);
  if (!statsRes.ok || !playersRes.ok) throw new Error('fetch-failed');
  const statsData = await statsRes.json();
  const playersData = await playersRes.json();
  if (!statsData.games || !statsData.games.length || !statsData.performance || !statsData.performance.length) {
    throw new Error('empty');
  }
  return { statsData, playersData };
}

// Builds the pfp/active-deck/owned-deck/deck-color/canonical-name maps
// directly from the GET /players response (the same one the live Tracker app
// itself uses) - this replaces fetching each player's own Sheet tab
// individually. A deck instance is "active" if its owner's decks list
// doesn't have it excluded or archived; "owned" mirrors that same active set. The
// Players table (via GET /players) is the authoritative deck registry, so
// its Color_ID should win over whatever Player_Performance's own Color_ID
// has for that deck, and its deck name/nickname is the canonical display name for a
// given deck_id (see normalizeStatsData's DeckId override - a deck logged
// once as "Jodah" and once as "Jodah " with a trailing space would otherwise
// show up as two separate deck entries despite deck_id already correctly
// linking them to the same real deck).
function buildPlayerDeckMaps(playersData){
  const map = {};
  const activeDecksByOwner = {};
  const archivedDecksByOwner = {};
  const ownedDecksByOwner = {};
  const deckColorFromSheet = {};
  const deckNameById = {};
  playersData.forEach(p => {
    const name = p.player_name;
    if (isLink(p.pfp)) map[name] = p.pfp.trim();
    const activeSet = new Set();
    const archivedSet = new Set();
    const ownedList = [];
    (p.decks || []).forEach(d => {
      const dn = d.deck;
      if (!dn) return;
      const displayName = (d.nickname || '').trim() || dn.trim();
      const colorId = d.colors || '';
      if (d.archived){
        archivedSet.add(normKey(dn));
        if (displayName !== dn.trim()) archivedSet.add(normKey(displayName));
      }
      if (!d.exclude && !d.archived){
        activeSet.add(normKey(dn));
        if (displayName !== dn.trim()) activeSet.add(normKey(displayName));
        ownedList.push({ name: displayName, colorId: colorId.trim() });
      }
      if (colorId.trim()) {
        deckColorFromSheet[normKey(dn)] = colorId.trim();
        deckColorFromSheet[normKey(displayName)] = colorId.trim();
      }
      if (d.id != null) deckNameById[d.id] = displayName;
    });
    activeDecksByOwner[name] = activeSet;
    archivedDecksByOwner[name] = archivedSet;
    ownedDecksByOwner[name] = ownedList;
  });
  return { map, activeDecksByOwner, archivedDecksByOwner, ownedDecksByOwner, deckColorFromSheet, deckNameById };
}

// A deck instance is "active" if its owner's deck list includes it
// (un-excluded and not archived). If we have no data at all for that owner (no matching
// player), fail open and treat it as active rather than silently hiding
// decks because of a data hiccup.
function isDeckActive(activeDecksByOwner, owner, deckName){
  const set = activeDecksByOwner[owner];
  if (!set) return true;
  return set.has(normKey(deckName));
}

function isDeckArchived(archivedDecksByOwner, owner, deckName){
  return !!archivedDecksByOwner[owner]?.has(normKey(deckName));
}

// Toggles a "show inactive" class on the given container and updates the
// triggering button's label. Called from inline onclick handlers.
function toggleInactive(containerId, btn, hiddenCount, showLabel, hideLabel){
  const el = document.getElementById(containerId);
  if (!el) return;
  const showing = el.classList.toggle('show-inactive');
  btn.textContent = showing
    ? (hideLabel || 'Hide inactive decks')
    : (showLabel || ('Show inactive decks (' + hiddenCount + ')'));
}

function mean(arr){ return arr.length ? arr.reduce((a,b)=>a+b,0)/arr.length : null; }
function fmt1(n){ return n === null || n === undefined || isNaN(n) ? '—' : n.toFixed(1); }
function pct(n){ return n === null || isNaN(n) ? '—' : Math.round(n*100) + '%'; }

function turnCompareAsc(a, b){
  const av = (a === null || a === undefined) ? Infinity : a;
  const bv = (b === null || b === undefined) ? Infinity : b;
  return av - bv;
}

// Picks the ArtURL from the most recently-played game among these rows, not
// just the first one found - a deck's art can change (new crop chosen), and
// old logged games keep whatever art was current when they were submitted.
function mostRecentArt(rows, gamesById){
  const withArt = rows.filter(r=>r.ArtURL);
  if (!withArt.length) return '';
  return withArt.reduce((best, r) => {
    const t = new Date(gamesById[r.GameID]?.Timestamp || 0).getTime();
    const bt = new Date(gamesById[best.GameID]?.Timestamp || 0).getTime();
    return t > bt ? r : best;
  }).ArtURL;
}

function pipsHTML(colorId){
  if (!colorId) return `<span class="pips"><span class="pip" style="background:${MANA_COLORS.C}">C</span></span>`;
  const chars = colorId.replace(/[^WUBRG]/gi,'').toUpperCase().split('');
  const uniq = [...new Set(chars)];
  if (!uniq.length) return `<span class="pips"><span class="pip" style="background:${MANA_COLORS.C}">C</span></span>`;
  return `<span class="pips">` + uniq.map(c => `<span class="pip" style="background:${MANA_COLORS[c]}">${c}</span>`).join('') + `</span>`;
}

// Escape both quote styles for a URL dropped into an HTML attribute value:
// the attribute itself is double-quoted, but the value also gets wrapped in
// CSS url('...') using single quotes, so either character breaking loose
// would truncate the attribute early.
function escUrl(u){ return String(u || '').replace(/"/g, '%22').replace(/'/g, '%27'); }

// Dense competition ranking: items tied on the given key all share the same
// rank number, and the next distinct value gets the very next integer
// (1,1,1,1,1,2 - not 1,1,1,1,1,6). Returns an array of rank numbers aligned
// to `items`, which must already be sorted so ties are adjacent.
function rankItems(items, keyFn){
  let rank = 0;
  let prevKey = null;
  return items.map((item, i) => {
    const key = keyFn(item);
    if (i === 0 || key !== prevKey) rank++;
    prevKey = key;
    return rank;
  });
}

// Ascending comparator for "average win turn" tie-breaking where fewer turns
// is better. null (nobody's won yet) sorts last, as if it were +Infinity.
// Links to the per-entity profile pages.
function playerUrl(name){ return `player.html?name=${encodeURIComponent(name)}`; }
function deckUrl(name){ return `deck.html?name=${encodeURIComponent(name)}`; }

function monthLabel(ts){
  const d = new Date(ts.replace(' ','T'));
  if (isNaN(d)) return null;
  return d.toLocaleString('en-US', { month:'short', year:'2-digit' });
}

// Ports the old renderAsync()'s "// ---------- normalize ----------" block
// verbatim, minus the tolerant field()/header-matching that's no longer
// needed now that the API guarantees canonical field names.
function normalizeStatsData(statsData, playersData){
  let games = statsData.games;
  let perf = statsData.performance;

  games = games.filter(g => g.GameID);
  perf = perf.filter(p => p.GameID && p.Player);
  games.forEach(g => { g.End_Turn = parseFloat(g.End_Turn) || null; });
  const gamesById = {};
  games.forEach(g => { gamesById[g.GameID] = g; });

  // Winner detection is NOT derived from Player_Performance's Turn_Died text.
  // That field is inconsistent - sometimes literally "win", sometimes blank
  // for the winner - so no single string match reliably identifies a winning
  // row. The API materializes Winner_Player from games.winner_performance_id,
  // the explicit reference to the canonical performance snapshot. Cross-reference
  // that value so Awards/Reigning Champion use the same reliable winner source.
  const performanceKey = (gameId, performanceId) => String(gameId) + '|||' + String(performanceId);
  const winningPerformanceRows = new Set(
    games.filter(g => g.Winner_Performance_ID != null)
      .map(g => performanceKey(g.GameID, g.Winner_Performance_ID))
  );
  // Older cached payloads don't carry the stable performance IDs yet. Keep a
  // name fallback only for those; the current API always marks the exact row.
  const pairKey = (gameId, player) => normKey(gameId) + '|||' + normKey(player);
  const legacyWinnerPairs = new Set(
    games.filter(g => g.Winner_Performance_ID == null && g.Winner_Player)
      .map(g => pairKey(g.GameID, g.Winner_Player))
  );

  // Needed before the per-row loop below so the DeckId -> canonical-name and
  // Color_ID overrides can happen in one pass over every row (guest-piloted
  // rows included), not just the guest-filtered subset.
  const { map: pfpMap, activeDecksByOwner, archivedDecksByOwner, ownedDecksByOwner, deckColorFromSheet, deckNameById } = buildPlayerDeckMaps(playersData);

  perf.forEach(p => {
    const openingLands = p.Opening_Lands == null || p.Opening_Lands === '' ? null : Number(p.Opening_Lands);
    p.Opening_Lands = Number.isFinite(openingLands) ? openingLands : null;
    const lands = p.End_Lands == null || p.End_Lands === '' ? null : Number(p.End_Lands);
    const otherSources = p.End_Other_Mana_Sources == null || p.End_Other_Mana_Sources === '' ? null : Number(p.End_Other_Mana_Sources);
    p.End_Lands = Number.isFinite(lands) ? lands : null;
    p.End_Other_Mana_Sources = Number.isFinite(otherSources) ? otherSources : null;
    p.landsWentInfinite = !!p.Lands_Infinite;
    p.otherManaSourcesWentInfinite = !!p.Other_Mana_Sources_Infinite;
    const turnDiedRaw = p.Turn_Died;
    p.isWin = p.PerformanceId != null
      ? winningPerformanceRows.has(performanceKey(p.GameID, p.PerformanceId))
      : legacyWinnerPairs.has(pairKey(p.GameID, p.Player));
    p.turnDiedNum = p.isWin ? null : (parseFloat(turnDiedRaw) || null);
    p.SeatNum = parseFloat(p.SeatNum) || null;
    // Only real links count as art - a non-link value (e.g. a deck name typed into the
    // art field) would otherwise render as a broken relative-URL image.
    p.ArtURL = isLink(p.ArtURL) ? p.ArtURL.trim() : '';
    p.gameEndTurn = gamesById[p.GameID]?.End_Turn ?? null;
    p.Owner = p.Owner || '';
    p.Color_ID = p.Color_ID || '';
    // A deck's own text can drift game to game (a stray trailing space, a
    // casing difference) even though deck_id already links every row to the
    // same real deck - without this, two rows that are really the same deck
    // show up as two separate entries in every deck.map(name => ...)
    // aggregation below, since those all group by exact Deck text. Stays as
    // the raw typed text for ad hoc "Other" decks, which have no DeckId.
    if (p.DeckId != null && deckNameById[p.DeckId]) p.Deck = deckNameById[p.DeckId];
    // Prefer the Players table's Color_ID (the authoritative deck registry)
    // over whatever Player_Performance's own Color_ID column has for that
    // deck - the registry is edited once per deck, not re-entered every game.
    const sheetColor = deckColorFromSheet[normKey(p.Deck)];
    if (sheetColor) p.Color_ID = sheetColor;
  });

  const isGuest = name => (name || '').trim().toLowerCase() === 'guest';

  // Deck-level stats (a deck's own win rate/games-played/identity) are NOT
  // person-attributed the way a player's award is, so a guest PILOTING a
  // real person's deck still counts toward that deck's numbers - that's why
  // this doesn't filter on p.Player. It does filter on p.Owner, though: an
  // ad hoc "Other" deck that a guest both typed in and (by default) "owns"
  // isn't a real tracked deck anyone in the group owns, so it shouldn't show
  // up as one just because perf isn't filtered by pilot here. `perf` below
  // still excludes all Guest-piloted rows for every player/leaderboard/
  // award/seat/color computation, which really are person-attributed.
  const perfForDecks = perf.filter(p => !isGuest(p.Owner));

  // Guest players don't count toward any person-attributed stats: excluding
  // their rows here cascades cleanly into every derived stat below
  // (leaderboard, colors, seats, rivalries) since they all build from this
  // `perf` array.
  perf = perf.filter(p => !isGuest(p.Player));

  // Games a guest won are excluded specifically from person-attributed
  // awards (fastest win / longest grind / reigning champion) - crediting
  // "Guest" as a standing record doesn't mean anything. Table-wide facts
  // (total games, avg turn, seat rates, monthly trend)
  // still include every logged game regardless of who won it.
  const gamesNonGuestWin = games.filter(g => !isGuest(g.Winner_Player));

  const totalGames = games.length;
  const players = [...new Set(perf.map(p => p.Player))].filter(Boolean);
  // Deck identity/existence is unrelated to who piloted it, so this list (and
  // anything built from perfForDecks) intentionally includes guest-piloted
  // decks - see perfForDecks above.
  const decks = [...new Set(perfForDecks.map(p => p.Deck))].filter(Boolean);
  const avgTurn = mean(games.map(g=>g.End_Turn).filter(x=>x));
  // Null (not undefined-from-empty-reduce) when every logged game so far was
  // won by Guest - callers must check for this rather than assume
  // longest/shortest are always real game objects, or it throws on .End_Turn.
  const longest = gamesNonGuestWin.length ? gamesNonGuestWin.reduce((a,b)=> (b.End_Turn||0) > (a.End_Turn||0) ? b : a) : null;
  const shortest = gamesNonGuestWin.length ? gamesNonGuestWin.reduce((a,b)=> (b.End_Turn||999) < (a.End_Turn||999) ? b : a) : null;
  const dateSorted = [...games].filter(g=>g.Timestamp).sort((a,b)=> new Date(a.Timestamp) - new Date(b.Timestamp));
  const dateSortedNonGuestWin = dateSorted.filter(g => !isGuest(g.Winner_Player));
  const mostRecent = dateSortedNonGuestWin[dateSortedNonGuestWin.length-1];

  return {
    games, perf, perfForDecks, gamesById, totalGames, players, decks,
    pfpMap, activeDecksByOwner, archivedDecksByOwner, ownedDecksByOwner, deckColorFromSheet,
    avgTurn, longest, shortest, dateSorted, dateSortedNonGuestWin, mostRecent,
    gamesNonGuestWin,
  };
}

// Local cache of the last successfully-fetched stats payload, so a page load
// can render something instantly (stale-while-revalidate) instead of sitting
// on the spinner every time - the backend is Render free tier and can take
// 30-60s to cold-start. This intentionally changes the previously-documented
// "stats data can't be offline-first" behavior in CONTEXT.md: with a cache
// present, an offline/failed refresh now re-shows the last good data instead
// of the error screen.
const STATS_CACHE_KEY = 'edh_stats_cache_v1';
const STATS_RANGE_KEY = 'edh_stats_date_range_v1';
const STATS_RANGE_LABELS = { all: 'All time', past12: 'Past 12 months', year: 'Current year' };
let latestStatsPayload = null;
let latestPlayersPayload = null;
let latestStatsRenderer = null;

function getStatsRange(){
  try {
    const value = localStorage.getItem(STATS_RANGE_KEY);
    return Object.hasOwn(STATS_RANGE_LABELS, value) ? value : 'all';
  } catch(e) { return 'all'; }
}

function dateKey(date){
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
}

function gameDateKey(game){
  const idMatch = String(game.GameID || '').match(/^G-(\d{4})(\d{2})(\d{2})-/);
  if (idMatch) return `${idMatch[1]}-${idMatch[2]}-${idMatch[3]}`;
  const timestamp = new Date(game.Timestamp || '');
  return Number.isNaN(timestamp.getTime()) ? '' : dateKey(timestamp);
}

function statsForDateRange(statsData, range){
  const games = (statsData.games || []).map(game => ({ ...game }));
  const performances = (statsData.performance || []).map(row => ({ ...row }));
  if (range === 'all') return { games, performance: performances };

  const today = new Date();
  let firstDay;
  let lastDay = dateKey(today);
  if (range === 'year') {
    firstDay = `${today.getFullYear()}-01-01`;
  } else {
    const anniversary = new Date(today.getFullYear() - 1, today.getMonth(), today.getDate());
    if (anniversary.getMonth() !== today.getMonth()) anniversary.setDate(0);
    firstDay = dateKey(anniversary);
  }
  const selectedGames = games.filter(game => {
    const day = gameDateKey(game);
    return day && day >= firstDay && day <= lastDay;
  });
  const selectedIds = new Set(selectedGames.map(game => game.GameID));
  return { games: selectedGames, performance: performances.filter(row => selectedIds.has(row.GameID)) };
}

function ensureStatsRangeStyles(){
  if (document.getElementById('statsRangeStyles')) return;
  const style = document.createElement('style');
  style.id = 'statsRangeStyles';
  style.textContent = `
    .stats-range-toggle{display:flex;align-items:center;gap:3px;padding:3px;border:1px solid var(--line);border-radius:999px;background:var(--panel);flex:none}
    .stats-range-button{border:0;border-radius:999px;background:transparent;color:var(--text-dim);padding:7px 10px;font:900 10px/1.2 system-ui,sans-serif;letter-spacing:.02em;white-space:nowrap;cursor:pointer}
    .stats-range-button:hover{color:var(--text);background:var(--panel-hover)}
    .stats-range-button[aria-pressed="true"]{color:var(--ink);background:var(--gold);}
    @media(max-width:640px){.stats-range-toggle{order:3;width:max-content;max-width:100%;margin:0 auto}.stats-range-button{padding:7px 9px;font-size:9px}}
  `;
  document.head.appendChild(style);
}

function installStatsRangeToggle(){
  const nav = document.querySelector('.nav-inner');
  if (!nav) return;
  ensureStatsRangeStyles();
  const toggle = document.createElement('div');
  toggle.className = 'stats-range-toggle';
  toggle.setAttribute('role', 'group');
  toggle.setAttribute('aria-label', 'Stats date range');
  const selected = getStatsRange();
  Object.entries(STATS_RANGE_LABELS).forEach(([value, label]) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'stats-range-button';
    button.textContent = value === 'year' ? String(new Date().getFullYear()) : label;
    button.title = value === 'year' ? label : label;
    button.setAttribute('aria-pressed', String(selected === value));
    button.addEventListener('click', () => {
      try { localStorage.setItem(STATS_RANGE_KEY, value); } catch(e) { /* preference is optional */ }
      if (latestStatsPayload && latestPlayersPayload && latestStatsRenderer) {
        const scrollY = window.scrollY;
        renderStatsRange(latestStatsRenderer, latestStatsPayload, latestPlayersPayload)
          .then(() => window.scrollTo(0, scrollY));
      }
    });
    toggle.appendChild(button);
  });
  nav.appendChild(toggle);
}

function renderEmptyStatsRange(){
  const label = getStatsRange() === 'year' ? `${new Date().getFullYear()}` : STATS_RANGE_LABELS[getStatsRange()];
  document.getElementById('app').innerHTML = `
    <nav class="nav"><div class="nav-inner">
      <a href="/" class="nav-mark" style="text-decoration:none;">‹ Sylvan Library</a>
      <div class="nav-links"><a href="index.html">Overview</a><a href="player.html">Players</a><a href="deck.html">Decks</a></div>
    </div></nav>
    <main style="max-width:900px;margin:0 auto;padding:80px 24px;text-align:center">
      <h1 style="font-size:clamp(24px,5vw,38px);font-weight:900">No games in ${escapeHTML(label)}</h1>
      <p style="color:var(--text-dim);margin-top:12px">Choose another date range to see recorded games.</p>
    </main>`;
}

async function renderStatsRange(renderFn, statsData, playersData){
  latestStatsPayload = statsData;
  latestPlayersPayload = playersData;
  latestStatsRenderer = renderFn;
  const selected = statsForDateRange(statsData, getStatsRange());
  if (!selected.games.length) {
    renderEmptyStatsRange();
  } else {
    await renderFn(normalizeStatsData(selected, playersData));
  }
  installStatsRangeToggle();
}

function loadStatsCache(){
  try {
    const raw = localStorage.getItem(STATS_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || !parsed.statsData || !parsed.playersData || !parsed.fetchedAt) return null;
    return parsed;
  } catch(e) { return null; }
}

// Never lets a write failure (quota exceeded, private browsing) throw and
// blank the page - caching is a nice-to-have, not load-bearing.
function saveStatsCache(statsData, playersData){
  try {
    localStorage.setItem(STATS_CACHE_KEY, JSON.stringify({ statsData, playersData, fetchedAt: Date.now() }));
  } catch(e) { /* ignore - caching is best-effort */ }
}

function formatFetchedAt(ts){
  const d = new Date(ts);
  if (isNaN(d)) return '';
  return d.toLocaleString('en-US', { month:'short', day:'numeric', hour:'numeric', minute:'2-digit' });
}

// Small fixed badge, created once and updated in place - kept out of each
// page's own `html` template string (which gets replaced wholesale on every
// render) so updating it never requires a full re-render.
function ensureFetchedBadge(){
  let el = document.getElementById('lastFetchedBadge');
  if (!el) {
    el = document.createElement('div');
    el.id = 'lastFetchedBadge';
    el.style.cssText = 'position:fixed; bottom:12px; right:14px; z-index:50; ' +
      'font-size:10.5px; font-weight:700; letter-spacing:.04em; ' +
      'color:var(--text-dim,#8a8578); background:var(--panel,#1c1a16); ' +
      'border:1px solid var(--line,#332f28); border-radius:999px; ' +
      'padding:6px 12px; opacity:.9; pointer-events:none; transition:opacity .6s ease;';
    document.body.appendChild(el);
  }
  return el;
}

// `autoHide`: once the data is fresh there's nothing to act on, so the badge fades out
// rather than permanently covering the bottom-right corner of the page. It stays put
// while refreshing or when showing cached data after a failed refresh.
let badgeHideTimer = null;
function setFetchedBadge(fetchedAt, note, autoHide){
  const el = ensureFetchedBadge();
  const when = fetchedAt ? formatFetchedAt(fetchedAt) : null;
  el.textContent = when ? `Last fetched ${when}${note ? ' · ' + note : ''}` : (note || '');
  clearTimeout(badgeHideTimer);
  el.style.opacity = '.9';
  if (autoHide) badgeHideTimer = setTimeout(() => { el.style.opacity = '0'; }, 3500);
}

// Drives the loading-spinner / error-screen swap and hands the normalized
// data to the page's own render function. Renders a cached payload first
// (if one exists) for an instant paint, then always still fetches live data
// and re-renders with it - the cache is purely a "show something while
// waiting" measure, never a substitute for the live fetch.
async function initStatsPage(renderFn){
  const cached = loadStatsCache();
  let renderedFromCache = false;
  // Snapshot BEFORE normalizing - normalizeStatsData rewrites fields on the objects it's
  // given, so cached.statsData no longer matches the raw server shape afterwards.
  const cachedRaw = cached ? JSON.stringify([cached.statsData, cached.playersData]) : null;

  if (cached) {
    try {
      await renderStatsRange(renderFn, cached.statsData, cached.playersData);
      setFetchedBadge(cached.fetchedAt, 'refreshing…');
      renderedFromCache = true;
    } catch(e) { /* corrupted/stale-shape cache - fall through to live fetch */ }
  }

  try{
    const { statsData, playersData } = await fetchStatsJSON();
    // If the live data matches what's already on screen, don't re-render: a re-render
    // replaces the whole page, which would reset sort/"show inactive" toggles and can
    // jump the scroll position - and with Render's cold start it can land 30s+ after
    // the person has started reading the cached version.
    const unchanged = renderedFromCache && JSON.stringify([statsData, playersData]) === cachedRaw;
    if (!unchanged) {
      const scrollY = window.scrollY;
      await renderStatsRange(renderFn, statsData, playersData);
      if (renderedFromCache) window.scrollTo(0, scrollY);
    }
    saveStatsCache(statsData, playersData);
    setFetchedBadge(Date.now(), null, true);
  } catch(e){
    if (renderedFromCache) {
      setFetchedBadge(cached.fetchedAt, "couldn't refresh — showing cached data");
    } else {
      document.getElementById('app').innerHTML = document.getElementById('errorTemplate').innerHTML;
    }
  }
}
