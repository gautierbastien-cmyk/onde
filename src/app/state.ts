/**
 * État global et actions d'Onde. Relie la bibliothèque (IndexedDB), le moteur
 * de lecture, les métadonnées, la reconnaissance et l'interface.
 */
import * as db from '../core/db';
import { createStore } from '../core/store';
import { DEFAULT_PREFERENCES, type ImportReport, type Playlist, type Preferences, type RecentPlay, type Station, type Track } from '../core/types';
import { importPlaylist, ImportError } from '../services/m3u/importer';
import { decodePlaylist } from '../services/m3u/parser';
import { probeStream } from '../services/m3u/probe';
import { RadioPlayer, type PlayerState } from '../services/player/RadioPlayer';
import { MetadataService, type MetadataStatus } from '../services/metadata/MetadataService';
import { MusicRecognitionService } from '../services/recognition/MusicRecognitionService';
import { streamMetadataEngine } from '../services/recognition/engines/streamMetadataEngine';
import { shazamEngine } from '../services/recognition/engines/shazamEngine';
import { DEFAULT_PLAYLISTS } from '../config';
import { currentShow, loadGuides, type Show } from '../services/programs/ProgramService';
import { mergeRemote, pullHistory, pushHistory, type RemoteTrack } from '../services/history/HistorySync';
import { stationId } from '../services/m3u/normalize';

export interface ImportProgress {
  label: string;
  done: number;
  total: number;
  cancel: () => void;
}

export interface ImportOutcome {
  name: string;
  report?: ImportReport;
  error?: string;
}

export interface AppState {
  ready: boolean;
  stations: Station[];
  byId: Map<string, Station>;
  playlists: Playlist[];
  favorites: string[];
  hidden: string[];
  recents: RecentPlay[];
  tracks: Track[];
  prefs: Preferences;
  lastStationId: string | null;
  player: PlayerState;
  metaStatus: MetadataStatus;
  nowTrack: Track | null;
  /** Émission en cours sur la station écoutée (guide XMLTV ou API du diffuseur). */
  nowShow: Show | null;
  queue: string[];
  sleepAt: number | null;
  /** Identification Shazam en cours. */
  recognizing: boolean;
  importProgress: ImportProgress | null;
  toast: { id: number; text: string } | null;
}

export const store = createStore<AppState>({
  ready: false,
  stations: [],
  byId: new Map(),
  playlists: [],
  favorites: [],
  hidden: [],
  recents: [],
  tracks: [],
  prefs: DEFAULT_PREFERENCES,
  lastStationId: null,
  player: { status: 'idle', stationId: null, attempt: 0 },
  metaStatus: { state: 'idle' },
  nowTrack: null,
  nowShow: null,
  queue: [],
  sleepAt: null,
  recognizing: false,
  importProgress: null,
  toast: null,
});

let player: RadioPlayer;
let metadata: MetadataService;
let recognition: MusicRecognitionService;

export const getPlayer = () => player;
export const getRecognition = () => recognition;

const kv = {
  get: <T>(k: string) => db.get<T>('kv', k),
  set: (k: string, v: unknown) => db.put('kv', v, k),
};

// ——— Initialisation ———

export async function init() {
  player = new RadioPlayer();
  metadata = new MetadataService(player.audio);
  recognition = new MusicRecognitionService(
    {
      add: async (t) => {
        store.set((s) => ({ tracks: [t, ...s.tracks] }));
        await db.put('tracks', t);
        scheduleSync(1500);
      },
      last: () => store.get().tracks[0],
    },
    { artworkLookup: () => store.get().prefs.artworkLookup, relayUrl: () => store.get().prefs.relayUrl },
  );
  recognition.registerEngine(streamMetadataEngine(metadata, () => store.get().prefs.relayUrl));
  recognition.registerEngine(shazamEngine({ relayUrl: () => store.get().prefs.relayUrl, streamUrl }));

  player.setUrlResolver((s) => streamUrl(s.url));
  player.subscribe((p) => {
    const prev = store.get().player;
    store.set({ player: p });
    const st = p.stationId ? store.get().byId.get(p.stationId) : undefined;
    // Les métadonnées ne tournent que pendant l'écoute.
    if (p.stationId !== prev.stationId) recognition.detach();
    if (p.status === 'playing' && st && (prev.status !== 'playing' || prev.stationId !== p.stationId) && prev.status !== 'buffering') {
      recognition.attach({ station: st, streamUrl: streamUrl(st.url), audio: player.audio });
    }
    if (p.status === 'paused' || p.status === 'error' || p.status === 'idle') recognition.detach();
    if (p.stationId !== prev.stationId) {
      refreshShow();
      // Nouvelle station : l'identification automatique repart de zéro.
      lastAttempt = 0;
      nextDelay = 0;
      misses = 0;
    }
    updateMediaSession();
  });
  metadata.onStatus((m) => store.set({ metaStatus: m }));
  recognition.onCurrent((t) => {
    store.set({ nowTrack: t });
    updateMediaSession();
  });
  setupMediaSession();
  setInterval(checkSleep, 1000);
  setInterval(refreshShow, 60_000);
  setInterval(autoIdentify, 1_000);
  player.audio.addEventListener('timeupdate', checkSleep);

  const [stations, playlists, tracks, prefs, favorites, hidden, recents, last] = await Promise.all([
    db.getAll<Station>('stations'),
    db.getAll<Playlist>('playlists'),
    db.getAll<Track>('tracks'),
    kv.get<Preferences>('prefs'),
    kv.get<string[]>('favorites'),
    kv.get<string[]>('hidden'),
    kv.get<RecentPlay[]>('recents'),
    kv.get<string>('lastStation'),
  ]);
  tracks.sort((a, b) => b.identifiedAt - a.identifiedAt);
  playlists.sort((a, b) => a.importedAt - b.importedAt);
  setStations(stations);
  store.set({
    ready: true,
    playlists,
    tracks,
    prefs: { ...DEFAULT_PREFERENCES, ...prefs },
    favorites: favorites ?? [],
    hidden: hidden ?? [],
    recents: recents ?? [],
    lastStationId: last ?? null,
  });
  applyTheme();
  db.requestPersistence();

  loadGuides(playlists).then(refreshShow);
  syncHistory();
  setInterval(syncHistory, 30_000);
  document.addEventListener('visibilitychange', () => document.visibilityState === 'visible' && syncHistory());

  // Playlists importées par adresse : actualisation automatique une fois par jour, ou tout
  // de suite quand l'analyse des playlists a évolué (DATA_VERSION).
  const DATA_VERSION = 4; // 2 : pays d'origine (tvg-country) ; 3 : radios déclarées radio="true" ; 4 : flux morts retirés, nouveau flux The Lot Radio
  const outdated = ((await kv.get<number>('dataVersion')) ?? 1) < DATA_VERSION;
  for (const p of playlists) {
    if (p.source.type === 'url' && (outdated || Date.now() - p.updatedAt > 24 * 3600_000) && navigator.onLine) {
      await importFromUrl(p.source.ref, p);
    }
  }
  if (navigator.onLine) await kv.set('dataVersion', DATA_VERSION);

  // Premier lancement : import automatique des playlists personnelles (config.ts).
  if (!playlists.length && !(await kv.get<boolean>('autoImported'))) {
    await kv.set('autoImported', true);
    for (const p of DEFAULT_PLAYLISTS) {
      const outcome = await importFromUrl(p.url, undefined, p.name);
      if (outcome.report) toast(`${outcome.report.kept} radios importées`);
      else if (outcome.error) toast('Import automatique impossible : vérifiez la connexion');
    }
  }
}

function setStations(stations: Station[]) {
  const sorted = [...stations].sort((a, b) => a.name.localeCompare(b.name, 'fr', { sensitivity: 'base' }));
  store.set({ stations: sorted, byId: new Map(sorted.map((s) => [s.id, s])) });
}

/**
 * URL réellement lue. Safari refuse les flux HTTP depuis une app HTTPS :
 * on passe par le relais s'il est configuré, sinon on tente la version HTTPS
 * du même serveur (la plupart des serveurs radio la proposent).
 */
function streamUrl(url: string): string {
  if (!url.startsWith('http:') || location.protocol !== 'https:') return url;
  const { relayUrl, relayStreams } = store.get().prefs;
  if (relayUrl && relayStreams) return `${relayUrl.replace(/\/+$/, '')}/stream?url=${encodeURIComponent(url)}`;
  return 'https:' + url.slice(5);
}

export function toast(text: string) {
  const id = Date.now();
  store.set({ toast: { id, text } });
  setTimeout(() => store.get().toast?.id === id && store.set({ toast: null }), 2600);
}

// ——— Lecture ———

/** À appeler directement depuis un toucher (iOS exige un geste pour démarrer l'audio). */
export function playStation(id: string, queue?: string[]) {
  const s = store.get().byId.get(id);
  if (!s) return;
  if (store.get().player.stationId === id && store.get().player.status !== 'error') {
    player.toggle();
    return;
  }
  player.play({ id: s.id, url: s.url });
  const recents = [{ stationId: id, playedAt: Date.now() }, ...store.get().recents.filter((r) => r.stationId !== id)].slice(0, 60);
  store.set({ recents, lastStationId: id, nowTrack: null, ...(queue ? { queue } : {}) });
  kv.set('recents', recents);
  queueRecent({ stationUrl: s.url, stationName: s.name, playedAt: recents[0].playedAt });
  kv.set('lastStation', id);
}

export function togglePlay() {
  const { player: p, lastStationId } = store.get();
  if (p.stationId) {
    if (p.status === 'error') return playStation(p.stationId);
    return player.toggle();
  }
  if (lastStationId) playStation(lastStationId);
}

function visibleQueue(): string[] {
  const { queue, favorites, stations, hidden } = store.get();
  const base = queue.length ? queue : favorites.length ? favorites : stations.map((s) => s.id);
  return base.filter((id) => !hidden.includes(id) && store.get().byId.has(id));
}

export function skip(delta: 1 | -1) {
  const q = visibleQueue();
  if (!q.length) return;
  const cur = store.get().player.stationId ?? store.get().lastStationId;
  const i = cur ? q.indexOf(cur) : -1;
  const next = q[(i + delta + q.length) % q.length];
  playStation(next);
}

/** Station favorite suivante/précédente (hors masquées) ; sans favoris, comportement normal. */
export function skipFavorite(delta: 1 | -1) {
  const { favorites, hidden, byId } = store.get();
  const favs = favorites.filter((id) => !hidden.includes(id) && byId.has(id));
  if (!favs.length) return skip(delta);
  const cur = store.get().player.stationId ?? store.get().lastStationId;
  const i = cur ? favs.indexOf(cur) : -1;
  // Hors favoris : « suivant » démarre au premier favori, « précédent » au dernier.
  const next = i === -1 ? favs[delta === 1 ? 0 : favs.length - 1] : favs[(i + delta + favs.length) % favs.length];
  playStation(next, favs);
}

// ——— Identification Shazam ———

let lastAttempt = 0;
let nextDelay = 0;
let misses = 0;

/** Lance une identification Shazam sur la station en cours. */
export async function identifyNow(silent = false): Promise<void> {
  if (store.get().recognizing || store.get().player.status !== 'playing') return;
  store.set({ recognizing: true });
  lastAttempt = Date.now();
  try {
    const track = await recognition.identify('shazam');
    // Morceau reconnu : la relance suit sa fin (voir autoIdentify). Sinon (pub, jingle,
    // animateur), nouvel essai rapide pour attraper le début du morceau suivant.
    // Échecs répétés (mix de DJ, inédits, émission parlée) : on espace, jusqu'à 3 min.
    misses = track ? 0 : misses + 1;
    nextDelay = track ? 45_000 : Math.min(180_000, 25_000 * 2 ** (misses - 1));
    if (!silent) toast(track ? `${track.title}${track.artist ? ' · ' + track.artist : ''}` : 'Morceau non reconnu par Shazam (mix, inédit ou passage parlé)');
  } catch {
    nextDelay = 120_000;
    if (!silent) toast('Identification impossible pour cette station');
  } finally {
    store.set({ recognizing: false });
  }
}

/**
 * Identification automatique, sur les stations qui n'annoncent pas leurs titres :
 * - au démarrage de la station (après quelques secondes) ;
 * - puis dès que le morceau reconnu se termine (position Shazam + durée du morceau) ;
 * - sans durée connue, toutes les minutes ; après un échec, toutes les 25 s.
 */
function autoIdentify() {
  const s = store.get();
  if (!s.prefs.autoShazam || !s.prefs.relayUrl || s.player.status !== 'playing' || s.recognizing) return;
  const now = Date.now();
  const playingFor = now - (s.player.since ?? now);
  const t = s.nowTrack;
  if (!t) {
    if (playingFor >= 0 && now - lastAttempt >= nextDelay) identifyNow(true);
    return;
  }
  let due: boolean;
  if (t.endsAt && now < t.endsAt + 180_000) {
    // Fin du morceau + 3 s, puis toutes les 12 s jusqu'à reconnaître le suivant
    // (à la jonction, les deux extraits peuvent tomber sur deux morceaux différents).
    due = now >= t.endsAt + 3_000 && now - lastAttempt >= 12_000;
  } else if (!t.source.startsWith('recognition:')) {
    // Titre annoncé par la station : un Shazam une fois le morceau lancé (confirmation
    // et minutage), puis on attend le titre suivant ; en cas d'échec, essais espacés.
    const settled = now - t.identifiedAt >= 20_000;
    due = settled && !t.confirmedAt && (lastAttempt < t.identifiedAt || now - lastAttempt >= nextDelay);
  } else {
    // Fin inconnue : nouvel essai toutes les 45 s (ou plus espacé après plusieurs échecs).
    due = now - lastAttempt >= Math.max(45_000, misses ? nextDelay : 0);
  }
  // Écran verrouillé, iOS ralentit l'app : on espace un peu sans dépendre des minuteries.
  if (due && now - lastAttempt >= (document.visibilityState === 'hidden' ? 20_000 : 12_000)) identifyNow(true);
}

// ——— Émission en cours ———

let showSeq = 0;
async function refreshShow() {
  const { player: p, lastStationId, byId } = store.get();
  const st = byId.get(p.stationId ?? lastStationId ?? '');
  const seq = ++showSeq;
  const show = st ? await currentShow(st) : null;
  if (seq !== showSeq) return;
  const prev = store.get().nowShow;
  if (prev?.title !== show?.title || prev?.end !== show?.end) {
    store.set({ nowShow: show });
    updateMediaSession();
  }
}

// ——— Minuteur de mise en veille ———

export function setSleepTimer(minutes: number | null) {
  store.set({ sleepAt: minutes ? Date.now() + minutes * 60_000 : null });
  if (minutes) toast(`Arrêt de la lecture dans ${minutes} min`);
}

function checkSleep() {
  const { sleepAt } = store.get();
  if (sleepAt && Date.now() >= sleepAt) {
    store.set({ sleepAt: null });
    player.pause();
  }
}

// ——— Media Session (écran verrouillé, Centre de contrôle, AirPods) ———

function setupMediaSession() {
  const ms = navigator.mediaSession;
  if (!ms) return;
  const set = (a: MediaSessionAction, h: MediaSessionActionHandler | null) => {
    try {
      ms.setActionHandler(a, h);
    } catch {
      /* action non prise en charge */
    }
  };
  set('play', () => togglePlay());
  set('pause', () => player.pause());
  set('stop', () => player.pause());
  // CarPlay, volant, AirPods, écran verrouillé : suivant/précédent parcourent les favoris.
  set('previoustrack', () => skipFavorite(-1));
  set('nexttrack', () => skipFavorite(1));
  // Direct : pas d'avance/retour rapide.
  set('seekbackward', null);
  set('seekforward', null);
  set('seekto', null);
}

function updateMediaSession() {
  const ms = navigator.mediaSession;
  if (!ms || typeof MediaMetadata === 'undefined') return;
  const { player: p, nowTrack, nowShow, byId } = store.get();
  const st = p.stationId ? byId.get(p.stationId) : undefined;
  if (!st) return;
  const art = nowTrack?.artworkUrl ?? st.logo;
  ms.metadata = new MediaMetadata({
    title: nowTrack?.title ?? st.name,
    artist: nowTrack ? (nowTrack.artist ?? st.name) : (nowShow?.title ?? 'En direct'),
    album: nowTrack?.album ?? st.name,
    // Plusieurs tailles déclarées : CarPlay et l'écran verrouillé choisissent la mieux adaptée.
    artwork: art
      ? ['96x96', '256x256', '512x512'].map((sizes) => ({ src: art, sizes }))
      : [
          { src: new URL('icons/icon-192.png', location.href).href, sizes: '192x192', type: 'image/png' },
          { src: new URL('icons/icon-512.png', location.href).href, sizes: '512x512', type: 'image/png' },
        ],
  });
  ms.playbackState = p.status === 'paused' || p.status === 'idle' || p.status === 'error' ? 'paused' : 'playing';
}

// ——— Bibliothèque ———

async function persistImport(playlist: Playlist, stations: Station[], replaced?: Playlist) {
  const existing = new Map(store.get().byId);
  for (const s of stations) existing.set(s.id, s);
  const toDelete: string[] = [];
  const toUpdate: Station[] = [...stations];
  if (replaced) {
    const keep = new Set(playlist.stationIds);
    for (const id of replaced.stationIds) {
      if (keep.has(id)) continue;
      const s = existing.get(id);
      if (!s) continue;
      const ids = s.playlistIds.filter((p) => p !== replaced.id);
      if (ids.length) {
        const u = { ...s, playlistIds: ids };
        existing.set(id, u);
        toUpdate.push(u);
      } else {
        existing.delete(id);
        toDelete.push(id);
      }
    }
  }
  await db.putMany('stations', toUpdate);
  if (toDelete.length) await db.remove('stations', toDelete);
  await db.put('playlists', playlist);
  setStations([...existing.values()]);
  store.set((s) => ({ playlists: [...s.playlists.filter((p) => p.id !== playlist.id), playlist] }));
}

async function runImport(raw: string, name: string, source: Playlist['source'], replace?: Playlist): Promise<ImportOutcome> {
  const ctrl = new AbortController();
  try {
    const res = await importPlaylist({
      name,
      source,
      raw,
      existing: store.get().byId,
      replaceId: replace?.id,
      probe: (url) => probeStream(url),
      signal: ctrl.signal,
      onProgress: (done, total) => store.set({ importProgress: { label: name, done, total, cancel: () => ctrl.abort() } }),
    });
    if (replace) res.playlist.importedAt = replace.importedAt;
    await persistImport(res.playlist, res.stations, replace);
    loadGuides(store.get().playlists).then(refreshShow);
    return { name, report: res.report };
  } catch (e) {
    return { name, error: e instanceof ImportError ? e.message : 'Lecture du fichier impossible : ' + (e as Error).message };
  } finally {
    store.set({ importProgress: null });
  }
}

const baseName = (f: string) => f.replace(/\.(m3u8?|txt)$/i, '').replace(/[_-]+/g, ' ').trim() || f;

export async function importFiles(files: File[], replace?: Playlist): Promise<ImportOutcome[]> {
  const out: ImportOutcome[] = [];
  for (const f of files) {
    store.set({ importProgress: { label: f.name, done: 0, total: 0, cancel: () => {} } });
    const raw = decodePlaylist(await f.arrayBuffer());
    out.push(await runImport(raw, replace?.name ?? baseName(f.name), { type: 'file', ref: f.name }, replace));
  }
  return out;
}

export async function importFromUrl(url: string, replace?: Playlist, name?: string): Promise<ImportOutcome> {
  store.set({ importProgress: { label: url, done: 0, total: 0, cancel: () => {} } });
  let raw: string;
  try {
    const res = await fetch(url, { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    raw = decodePlaylist(await res.arrayBuffer());
  } catch (e) {
    store.set({ importProgress: null });
    return { name: url, error: 'Téléchargement impossible (serveur injoignable ou CORS refusé). Enregistrez le fichier puis importez-le depuis Fichiers.' };
  }
  const label = replace?.name ?? name ?? baseName(decodeURIComponent(new URL(url).pathname.split('/').pop() || new URL(url).hostname));
  return runImport(raw, label, { type: 'url', ref: url }, replace);
}

export async function deletePlaylist(p: Playlist) {
  await persistImport({ ...p, stationIds: [] }, [], p);
  await db.remove('playlists', p.id);
  store.set((s) => ({ playlists: s.playlists.filter((x) => x.id !== p.id) }));
  toast(`« ${p.name} » supprimée`);
}

export async function renamePlaylist(p: Playlist, name: string) {
  const u = { ...p, name };
  await db.put('playlists', u);
  store.set((s) => ({ playlists: s.playlists.map((x) => (x.id === p.id ? u : x)) }));
}

export function toggleFavorite(id: string) {
  const favs = store.get().favorites;
  const next = favs.includes(id) ? favs.filter((f) => f !== id) : [...favs, id];
  store.set({ favorites: next });
  kv.set('favorites', next);
  toast(next.length > favs.length ? 'Ajoutée aux favoris' : 'Retirée des favoris');
}

export function reorderFavorites(ids: string[]) {
  store.set({ favorites: ids });
  kv.set('favorites', ids);
}

export function toggleHidden(id: string) {
  const h = store.get().hidden;
  const next = h.includes(id) ? h.filter((x) => x !== id) : [...h, id];
  store.set({ hidden: next });
  kv.set('hidden', next);
  toast(next.length > h.length ? 'Station masquée' : 'Station réaffichée');
}

export async function renameStation(id: string, name: string) {
  const s = store.get().byId.get(id);
  if (!s || !name.trim()) return;
  const u = { ...s, name: name.trim() };
  await db.put('stations', u);
  setStations(store.get().stations.map((x) => (x.id === id ? u : x)));
}

// ——— Historique ———

export async function deleteTracks(ids: string[]) {
  const set = new Set(ids);
  store.set((s) => ({ tracks: s.tracks.filter((t) => !set.has(t.id)) }));
  await db.remove('tracks', ids);
  await queueDeletions(ids);
}

export async function clearHistory() {
  const ids = store.get().tracks.map((t) => t.id);
  store.set({ tracks: [] });
  await db.clear('tracks');
  await queueDeletions(ids);
}

// ——— Historique partagé entre appareils (via le relais) ———

async function queueDeletions(ids: string[]) {
  const pending = (await kv.get<string[]>('historyDeleted')) ?? [];
  await kv.set('historyDeleted', [...new Set([...pending, ...ids])]);
  scheduleSync(500);
}

let syncTimer: ReturnType<typeof setTimeout> | undefined;
function scheduleSync(ms: number) {
  clearTimeout(syncTimer);
  syncTimer = setTimeout(syncHistory, ms);
}

let syncing = false;
export async function syncHistory() {
  const relay = store.get().prefs.relayUrl;
  if (!relay || syncing || !navigator.onLine) return;
  syncing = true;
  try {
    const { tracks, byId } = store.get();
    // 1. Envoi des nouveaux titres et des suppressions faites ici
    const unsynced = tracks.filter((t) => !t.synced);
    const deleted = (await kv.get<string[]>('historyDeleted')) ?? [];
    const payload: RemoteTrack[] = unsynced.map((t) => ({
      id: t.id, title: t.title, artist: t.artist, album: t.album, artworkUrl: t.artworkUrl, stationName: t.stationName,
      stationUrl: t.stationUrl ?? byId.get(t.stationId)?.url, source: t.source, identifiedAt: t.identifiedAt, timeZone: t.timeZone, spotifyUrl: t.spotifyUrl,
    }));
    if (await pushHistory(relay, payload, deleted)) {
      if (unsynced.length) {
        const done = new Set(unsynced.map((t) => t.id));
        const marked = store.get().tracks.map((t) => (done.has(t.id) ? { ...t, synced: true } : t));
        store.set({ tracks: marked });
        await db.putMany('tracks', marked.filter((t) => done.has(t.id)));
      }
      if (deleted.length) await kv.set('historyDeleted', []);
    }
    // 2. Réception de ce qui a changé sur les autres appareils
    const since = (await kv.get<number>('historySince')) ?? 0;
    const remote = await pullHistory(relay, since);
    if (!remote) return;
    const { add, remove } = mergeRemote(store.get().tracks, remote.tracks, (r) => {
      const sid = r.stationUrl ? stationId(r.stationUrl) : '';
      return {
        id: r.id, title: r.title, artist: r.artist, album: r.album, artworkUrl: r.artworkUrl, spotifyUrl: r.spotifyUrl,
        stationId: sid, stationName: r.stationName ?? store.get().byId.get(sid)?.name ?? '', stationUrl: r.stationUrl,
        source: (r.source as Track['source']) ?? 'recognition:shazam', identifiedAt: r.identifiedAt,
        timeZone: r.timeZone ?? Intl.DateTimeFormat().resolvedOptions().timeZone, synced: true,
      };
    });
    if (add.length || remove.length) {
      const gone = new Set(remove);
      const next = [...add, ...store.get().tracks.filter((t) => !gone.has(t.id))].sort((a, b) => b.identifiedAt - a.identifiedAt);
      store.set({ tracks: next });
      if (add.length) await db.putMany('tracks', add);
      if (remove.length) await db.remove('tracks', remove);
    }
    await kv.set('historySince', remote.now - 5_000);
    await syncRecents(relay);
  } catch {
    /* relais injoignable : nouvel essai au prochain cycle */
  } finally {
    syncing = false;
  }
}

export async function clearRecents() {
  store.set({ recents: [] });
  await kv.set('recents', []);
  await kv.set('recentsCleared', Date.now());
  scheduleSync(500);
}

// ——— Radios écoutées, partagées entre appareils ———

interface Play {
  stationUrl: string;
  stationName?: string;
  playedAt: number;
}

async function queueRecent(p: Play) {
  const pending = (await kv.get<Play[]>('recentsPending')) ?? [];
  await kv.set('recentsPending', [...pending.filter((x) => x.stationUrl !== p.stationUrl), p]);
  scheduleSync(1500);
}

/** Retire une station de « Récemment écoutées », sur tous les appareils. */
export async function removeRecent(id: string) {
  const s = store.get().byId.get(id);
  const recents = store.get().recents.filter((r) => r.stationId !== id);
  store.set({ recents });
  await kv.set('recents', recents);
  if (s) {
    const removed = (await kv.get<string[]>('recentsRemoved')) ?? [];
    await kv.set('recentsRemoved', [...new Set([...removed, s.url])]);
    await kv.set('recentsPending', ((await kv.get<Play[]>('recentsPending')) ?? []).filter((p) => p.stationUrl !== s.url));
  }
  toast('Retirée des radios récemment écoutées');
  scheduleSync(300);
}

/**
 * La liste du relais fait foi : chaque appareil affiche exactement la même. Seules
 * les écoutes pas encore envoyées (hors ligne) s'y ajoutent en attendant.
 */
async function syncRecents(relay: string) {
  const url = relay.replace(/\/+$/, '') + '/recents';
  const { byId } = store.get();
  // Première synchronisation de cet appareil : on envoie ses écoutes déjà connues.
  if (!(await kv.get<boolean>('recentsUploaded'))) {
    const known = store.get().recents.map((r) => byId.get(r.stationId)).filter(Boolean) as Station[];
    const initial = store.get().recents.map((r, i) => ({ stationUrl: known[i]?.url, stationName: known[i]?.name, playedAt: r.playedAt })).filter((p) => p.stationUrl) as Play[];
    await kv.set('recentsPending', [...initial, ...((await kv.get<Play[]>('recentsPending')) ?? [])]);
  }
  const pending = (await kv.get<Play[]>('recentsPending')) ?? [];
  const removed = (await kv.get<string[]>('recentsRemoved')) ?? [];
  const cleared = (await kv.get<number>('recentsCleared')) ?? 0;
  if (pending.length || removed.length || cleared) {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ plays: pending, removed, cleared: cleared || undefined }),
      credentials: 'omit',
    });
    if (!res.ok) return;
    await kv.set('recentsPending', []);
    await kv.set('recentsRemoved', []);
    await kv.set('recentsCleared', 0);
    await kv.set('recentsUploaded', true);
  }
  const res = await fetch(url, { cache: 'no-store', credentials: 'omit' });
  if (!res.ok) return;
  const remote = (await res.json()) as { plays: Play[] };
  const recents = remote.plays
    .map((p) => ({ stationId: stationId(p.stationUrl), playedAt: p.playedAt }))
    .filter((r) => byId.has(r.stationId))
    .slice(0, 60);
  const before = store.get().recents;
  if (recents.length !== before.length || recents.some((r, i) => r.stationId !== before[i]?.stationId || r.playedAt !== before[i]?.playedAt)) {
    store.set({ recents });
    await kv.set('recents', recents);
  }
  await kv.set('recentsUploaded', true);
}

// ——— Préférences ———

export function setPrefs(patch: Partial<Preferences>) {
  const prefs = { ...store.get().prefs, ...patch };
  store.set({ prefs });
  kv.set('prefs', prefs);
  if ('theme' in patch) applyTheme();
}

function applyTheme() {
  const t = store.get().prefs.theme;
  document.documentElement.dataset.theme = t;
  const dark = t === 'dark' || (t === 'auto' && !matchMedia('(prefers-color-scheme: light)').matches);
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', dark ? '#050506' : '#f4f4f6');
}

export async function resetAll() {
  player.stop();
  await Promise.all((['stations', 'playlists', 'tracks', 'kv'] as const).map((s) => db.clear(s)));
  location.reload();
}
