// Service worker : le cerveau de l'extension, sans interface.
// 1. Détecter les médias des pages.
// 2. Prendre le contrôle des téléchargements, au profit du moteur PDM
//    (multi-connexions) s'il est installé, sinon en les rangeant par catégorie.
// 3. Clic droit et bouton « Télécharger cette vidéo ».
//
// Règle MV3 : tous les écouteurs sont enregistrés au premier niveau du
// fichier, de façon synchrone. Quand un événement réveille le service worker,
// Chrome réexécute ce fichier puis livre l'événement : un écouteur ajouté plus
// tard (après un await, par exemple) le manquerait.

import { categoryFor } from './lib/categories.js';
import { findChecksums, rememberChecksums, takeChecksums } from './lib/checksums.js';
import { EngineClient } from './lib/engine.js';
import { basename } from './lib/filename.js';
import { rememberRequest, takeHeaders } from './lib/headers.js';
import { isKnownVariant, masterVariants } from './lib/hls.js';
import { directFilename, httpJob, isStreamUrl, isTorrent, torrentJob, videoJob } from './lib/jobs.js';
import { detectMedia } from './lib/media.js';
import { getSettings } from './lib/settings.js';
import { addMedia, clearMedia, getMedia, pruneMedia, rememberName, takeBypass, takeName } from './lib/store.js';

const MANAGER_URL = chrome.runtime.getURL('manager/manager.html');
const MENU_LINK = 'pdm-download';
const MENU_VIDEO = 'pdm-page-video';
const PROBE_TIMEOUT = 12000;
const PLAYLIST_TIMEOUT = 8000;

// ─── 1. Détection des médias ───────────────────────────────────────────────

chrome.webRequest.onHeadersReceived.addListener(
  (details) => {
    // tabId -1 : requête hors onglet (service worker d'un site, extension…).
    if (details.tabId < 0) return;
    const media = detectMedia(details);
    if (!media) return;
    media.detectedAt = details.timeStamp;
    // Le Referer envoyé par la page : certains serveurs refusent (403) une
    // requête sans lui. Le moteur le renverra.
    media.referer = details.initiator ? `${details.initiator}/` : null;
    remember(details.tabId, media)
      .then((count) => updateBadge(details.tabId, count))
      .catch(console.error);
  },
  { urls: ['<all_urls>'], types: ['media', 'xmlhttprequest', 'object', 'other'] },
  ['responseHeaders'],
);

// Une .m3u8 est relue avant d'être gardée : si c'est un manifeste maître, il
// emporte la liste de ses pistes, qui ne seront pas proposées à part (une
// piste seule, c'est une vidéo sans son ou du son sans image : voir lib/hls.js).
async function remember(tabId, media) {
  if (media.kind === 'hls') {
    const stored = await getMedia(tabId);
    // Déjà vue, ou piste d'un maître connu : inutile de la relire. Un direct
    // redemande ses pistes toutes les quelques secondes.
    if (!stored.some((m) => m.url === media.url) && !isKnownVariant(media.url, stored)) {
      const text = await readPlaylist(media.url);
      const variants = text && masterVariants(text, media.url);
      if (variants) media.variants = variants;
    }
  }
  return addMedia(tabId, media);
}

// Contenu d'une playlist, ou null si on ne peut pas la lire : elle est alors
// gardée telle quelle, comme avant (mieux vaut une piste de trop qu'un flux perdu).
// Cette requête vient de l'extension (tabId -1) : l'écouteur ci-dessus l'ignore.
async function readPlaylist(url) {
  try {
    const response = await fetch(url, { credentials: 'include', signal: AbortSignal.timeout(PLAYLIST_TIMEOUT) });
    return response.ok ? await response.text() : null;
  } catch {
    return null;
  }
}

// La requête exacte de Chrome, que le moteur rejouera s'il prend le
// téléchargement qui la suit (voir lib/headers.js). « extraHeaders » : sans
// lui, Chrome cache Cookie et Referer aux extensions. tabId -1 : requêtes hors
// onglet (les nôtres, celles d'« Avec Chrome »), qu'on ne reprend pas.
const recentRequests = new Map();
chrome.webRequest.onSendHeaders.addListener(
  (details) => {
    if (details.tabId >= 0) rememberRequest(recentRequests, details);
  },
  { urls: ['<all_urls>'], types: ['main_frame', 'sub_frame', 'other'] },
  ['requestHeaders', 'extraHeaders'],
);

// Les sommes de contrôle affichées à côté d'un lien cliqué (content/links.js),
// gardées le temps que son téléchargement arrive : le moteur y comparera le fichier.
const recentChecksums = new Map();

// Nouvelle page dans l'onglet : on oublie les médias de l'ancienne.
chrome.webNavigation.onCommitted.addListener(({ tabId, frameId, timeStamp }) => {
  if (frameId !== 0) return; // une iframe qui change ne change pas la page
  // On ne se fie pas à l'ordre d'arrivée des événements : un média de la
  // nouvelle page peut être signalé juste avant celui-ci. On supprime donc
  // seulement ce qui a été détecté avant la navigation.
  pruneMedia(tabId, timeStamp)
    .then((count) => updateBadge(tabId, count))
    .catch(console.error);
});

chrome.tabs.onRemoved.addListener((tabId) => {
  clearMedia(tabId).catch(console.error);
});

function updateBadge(tabId, count) {
  // L'onglet a pu être fermé entre-temps : l'erreur est sans importance.
  chrome.action.setBadgeText({ tabId, text: count ? String(count) : '' }).catch(() => {});
}

// ─── 2. Moteur PDM ─────────────────────────────────────────────────────────

const engine = new EngineClient();
let engineIdleTimer = null;
let engineFailedAt = 0;

// Connexion à la demande. Une connexion native ouverte garde le service
// worker éveillé : on la ferme après une minute sans usage.
async function getEngine() {
  clearTimeout(engineIdleTimer);
  engineIdleTimer = setTimeout(() => engine.close(), 60000);
  if (engine.connected) return engine;
  // Moteur absent il y a peu : inutile de réessayer à chaque téléchargement.
  if (Date.now() - engineFailedAt < 10000) return null;
  try {
    await engine.connect();
    return engine;
  } catch (err) {
    engineFailedAt = Date.now();
    console.info('PDM : moteur indisponible :', err.message);
    return null;
  }
}

// ─── 3. Prise de contrôle des téléchargements ──────────────────────────────

// Chrome demande aux extensions où enregistrer chaque nouveau fichier ; tant
// qu'on n'a pas répondu, il ne peut pas le finaliser. On a donc le temps de
// proposer le téléchargement au moteur.
chrome.downloads.onDeterminingFilename.addListener((item, suggest) => {
  // Règle d'or : suggest() doit être appelé une fois et une seule, sinon le
  // téléchargement reste bloqué. D'où le second argument de then() plutôt
  // qu'un catch() : si suggest() lui-même levait une erreur, un catch()
  // l'appellerait une deuxième fois.
  decide(item).then(suggest, (err) => {
    console.error(err);
    suggest();
  });
  return true; // « je répondrai plus tard »
});

async function decide(item) {
  // item.filename est le nom que Chrome a déduit (URL, Content-Disposition).
  // La popup a pu en choisir un meilleur (titre de la page) : il est prioritaire.
  const requested = await takeName(item.url);
  const { takeOver } = await getSettings();
  if (takeOver && (await handOverToEngine(item, requested))) {
    return undefined; // le téléchargement de Chrome est déjà annulé
  }
  const name = requested ?? basename(item.filename);
  if (!takeOver) {
    return requested ? { filename: requested, conflictAction: 'uniquify' } : undefined;
  }
  // Gardé par Chrome : rangé comme le moteur l'aurait fait, avec ses catégories s'il répond.
  const folder = categoryFor(name, item.mime, engine.info?.config.categories).folder;
  return { filename: `${folder}/${name}`, conflictAction: 'uniquify' };
}

// Le moteur refait la requête (avec cookies et Referer) et vérifie qu'il
// obtient bien le fichier. S'il accepte, on annule le téléchargement de
// Chrome ; sinon Chrome continue normalement : rien n'est jamais perdu.
async function handOverToEngine(item, requested) {
  const url = item.finalUrl || item.url;
  const filename = requested ?? basename(item.filename);
  const torrent = isTorrent(filename, item.mime);
  // Un .torrent du disque glissé dans un onglet arrive en file:// : le moteur l'ouvre lui-même.
  const local = torrent && /^file:/i.test(url);
  if (item.incognito || item.state !== 'in_progress' || !(local || /^https?:/i.test(url))) return false;
  if (await takeBypass(item.url)) return false;
  const client = await getEngine();
  if (!client) return false;

  // Rejouée par le moteur ; s'il ne l'a pas vue, cookies reconstitués comme avant.
  const headers = takeHeaders(recentRequests, [item.finalUrl, item.url]);
  // Un .torrent : le moteur le lit tout de suite, et télécharge ce qu'il décrit (aria2c).
  // Sans aria2c, il refuse : Chrome garde le fichier .torrent, comme sans PDM.
  const job = torrent
    ? await torrentJob(url, { referer: item.referrer || undefined, source: 'intercept', headers, filename })
    : await httpJob(url, {
        filename,
        referer: item.referrer || undefined,
        source: 'intercept',
        mime: item.mime,
        headers,
        checksums: takeChecksums(recentChecksums, [item.url, item.finalUrl]),
        startUrl: item.url, // avant les redirections : ce qu'elles annonçaient (miroirs, somme) y reste
      });
  try {
    await client.request({ type: 'add', probe: true, job }, PROBE_TIMEOUT);
  } catch (err) {
    console.info(`PDM : Chrome garde ${url} (${err.message})`);
    // La sonde pourrait aboutir après notre abandon : on l'annule d'avance.
    if (err.timeout) client.request({ type: 'cancel', id: job.id }).catch(() => {});
    return false;
  }
  await chrome.downloads.cancel(item.id).catch(() => {});
  await chrome.downloads.erase({ id: item.id }).catch(() => {});
  return true;
}

chrome.downloads.onCreated.addListener(() => {
  onDownloadCreated().catch(console.error);
});

async function onDownloadCreated() {
  const { takeOver } = await getSettings();
  if (takeOver) await openManagerIfWanted();
}

// Avec la prise de contrôle, la bulle de téléchargements de Chrome est
// masquée : c'est notre gestionnaire qui affiche la progression.
async function applyUiOptions() {
  const { takeOver } = await getSettings();
  await chrome.downloads.setUiOptions({ enabled: !takeOver });
}

// ─── 4. Fenêtre du gestionnaire ────────────────────────────────────────────

async function openManagerIfWanted() {
  const { openManager } = await getSettings();
  if (openManager) await ensureManagerOpen();
}

// Plusieurs téléchargements peuvent démarrer au même instant : ils partagent
// la même promesse, pour n'ouvrir qu'une seule fenêtre.
let opening = null;

function ensureManagerOpen() {
  opening ??= openManagerIfClosed().finally(() => {
    opening = null;
  });
  return opening;
}

async function openManagerIfClosed() {
  // Déjà ouvert dans un onglet ?
  const contexts = await chrome.runtime.getContexts({ contextTypes: ['TAB'], documentUrls: [MANAGER_URL] });
  if (contexts.length) return;
  // Ou fenêtre ouverte à l'instant, dont la page n'a pas fini de charger ?
  const { managerWindowId } = await chrome.storage.session.get('managerWindowId');
  if (managerWindowId && (await chrome.windows.get(managerWindowId).catch(() => null))) return;
  const win = await chrome.windows.create({ url: MANAGER_URL, type: 'popup', width: 900, height: 600 });
  await chrome.storage.session.set({ managerWindowId: win.id });
}

// ─── 5. Vidéo d'une page (bouton flottant, clic droit) ─────────────────────

// Un fichier vidéo direct part au moteur HTTP (multi-connexions). Un lecteur
// en streaming (blob:, HLS, DASH, YouTube…) part à yt-dlp : le manifeste
// détecté dans l'onglet s'il y en a un, sinon l'adresse de la page.
// `preset` : qualité choisie dans le menu du bouton ; sans elle, celle des réglages du moteur.
async function grabVideo({ pageUrl, src, title, preset }, tabId) {
  const client = await getEngine();
  if (/^https?:/i.test(src ?? '') && !isStreamUrl(src)) {
    const filename = directFilename(src, title);
    if (client) {
      await client.request({ type: 'add', job: await httpJob(src, { filename, referer: pageUrl, source: 'button' }) });
    } else {
      await rememberName(src, filename);
      await chrome.downloads.download({ url: src });
    }
    await openManagerIfWanted();
    return { ok: true };
  }
  if (!client) throw new Error('installe le moteur PDM pour les flux vidéo et audio');
  if (!client.info.tools.ytdlp) throw new Error('yt-dlp n’est pas installé (voir install.sh)');
  const detected = tabId == null ? [] : await getMedia(tabId);
  const stream = detected.toReversed().find((m) => m.kind === 'hls' || m.kind === 'dash');
  const job = stream
    ? await videoJob(stream.url, { title, referer: stream.referer ?? pageUrl, isStream: true, preset })
    : await videoJob(pageUrl, { preset });
  await client.request({ type: 'add', job });
  await openManagerIfWanted();
  return { ok: true };
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type === 'grab-video') {
    grabVideo(message, sender.tab?.id).then(sendResponse, (err) => sendResponse({ ok: false, error: err.message }));
    return true; // réponse asynchrone
  }
  if (message?.type === 'downloads-started') {
    openManagerIfWanted().catch(console.error);
  }
  if (message?.type === 'magnet' && /^magnet:\?/i.test(message.url ?? '')) {
    addMagnet(message).then(sendResponse, () => sendResponse({ ok: false }));
    return true; // réponse asynchrone
  }
  if (message?.type === 'link-checksums' && /^https?:/i.test(message.url ?? '')) {
    rememberChecksums(recentChecksums, message.url, findChecksums(message));
  }
  return false;
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  onMenuClicked(info, tab).catch((err) => console.error('PDM :', err.message));
});

// Un lien magnet cliqué (content/magnet.js). { ok: false } : le système s'en charge,
// comme sans PDM (prise de contrôle coupée, moteur ou aria2c absents).
async function addMagnet({ url, pageUrl }) {
  const { takeOver } = await getSettings();
  const client = takeOver ? await getEngine() : null;
  if (!client) return { ok: false };
  try {
    await client.request({ type: 'add', job: await torrentJob(url, { referer: pageUrl, source: 'magnet' }) });
  } catch (err) {
    console.info(`PDM : le système garde ce lien magnet (${err.message})`);
    return { ok: false };
  }
  await openManagerIfWanted();
  return { ok: true };
}

async function onMenuClicked(info, tab) {
  if (info.menuItemId === MENU_VIDEO) {
    const src = info.mediaType === 'video' ? info.srcUrl : undefined;
    await grabVideo({ pageUrl: info.frameUrl ?? info.pageUrl, src, title: tab?.title }, tab?.id);
    return;
  }
  if (info.menuItemId !== MENU_LINK) return;
  const isMedia = info.mediaType === 'video' || info.mediaType === 'audio';
  // Une image dans un lien : c'est le lien qu'on veut, pas la miniature.
  const url = isMedia ? info.srcUrl : (info.linkUrl ?? info.srcUrl);
  const client = await getEngine();
  if (client) {
    const checksums = takeChecksums(recentChecksums, [url]); // relevées au clic droit sur le lien
    await client.request({ type: 'add', job: await httpJob(url, { referer: info.pageUrl, source: 'menu', checksums }) });
    await openManagerIfWanted();
  } else {
    await chrome.downloads.download({ url });
  }
}

// ─── Installation et démarrage ─────────────────────────────────────────────

chrome.runtime.onInstalled.addListener(async () => {
  // Les menus survivent aux arrêts du service worker : on les (re)crée
  // seulement à l'installation ou à la mise à jour de l'extension.
  await chrome.contextMenus.removeAll();
  chrome.contextMenus.create({
    id: MENU_LINK,
    title: 'Télécharger avec PDM',
    contexts: ['link', 'video', 'audio', 'image'],
    // Une URL blob: n'existe qu'à l'intérieur de sa page : impossible à télécharger d'ici.
    targetUrlPatterns: ['http://*/*', 'https://*/*'],
  });
  chrome.contextMenus.create({
    id: MENU_VIDEO,
    title: 'Télécharger la vidéo ou l’audio de cette page (PDM)',
    contexts: ['page', 'video', 'frame'],
    documentUrlPatterns: ['http://*/*', 'https://*/*'],
  });
  await applyUiOptions();
  await injectIntoOpenTabs();
});

// Les onglets ouverts avant l'installation (ou la mise à jour) n'ont pas les
// scripts de contenu (bouton vidéo, sommes des liens), ou une copie orpheline :
// on les y injecte, pour ne pas obliger à recharger chaque page.
async function injectIntoOpenTabs() {
  const tabs = await chrome.tabs.query({ url: ['http://*/*', 'https://*/*'] });
  await Promise.all(
    tabs.map((tab) =>
      chrome.scripting
        .executeScript({
          target: { tabId: tab.id, allFrames: true },
          files: ['content/grab.js', 'content/links.js', 'content/magnet.js'],
        })
        .catch(() => {}), // onglet en veille, page interdite (Web Store)… : sans importance
    ),
  );
}

// Le masquage de la bulle ne survit pas à un redémarrage du navigateur.
chrome.runtime.onStartup.addListener(() => {
  applyUiOptions().catch(console.error);
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === 'local' && changes.takeOver) applyUiOptions().catch(console.error);
});

chrome.action.setBadgeBackgroundColor({ color: '#2563eb' });
