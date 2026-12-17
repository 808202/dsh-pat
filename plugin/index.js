// 陪玩插件的 Host 侧：眼睛 / 脸 / 嘴 + 事件唤醒。
// 判断和措辞都由 agent 自己完成，插件里没有台词模板。

import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';
import https from 'node:https';
import { randomUUID } from 'node:crypto';
import { execFileSync, spawn } from 'node:child_process';

export const name = 'dsh-pat';
export const inject = ['tools'];

const DATA = process.env.PAT_HOME || 'D:\\AI-Backup\\pat';
const BUS = path.join(DATA, 'bus');
const CONFIG = path.join(DATA, 'config.json');
const INTRO_FILE = path.join(DATA, 'game-intro.md');
const MANUAL_FILE = path.join(DATA, 'manual.md');
const LIVE_SHOT = path.join(BUS, 'live.jpg');
const CAPTURE_REQUEST = path.join(BUS, 'capture-request.json');
const CAPTURE_REPLY = path.join(BUS, 'capture-reply.json');

const DEFAULT_CONFIG = {
  // 路径都按 PAT_HOME 拼，换机器只需要设一个环境变量。
  reader: {
    pythonExe: 'python',
    script: path.join(DATA, 'reader_loop.py'),
    // 开关要拉的是完整读屏（快照 + 事件），不是只读回合/血量的 lean_reader。
    fullScript: path.join(DATA, 'ws_pipeline.py'),
    fullIntervalSec: 6,
    intervalSec: 6,
    gameRegion: { width: 2560, height: 1440 },
  },
  pet: {
    pythonExe: 'python',
    script: path.join(DATA, 'pet_app.py'),
  },
  // critical=关键事件 / turn=再加每回合 / swing=再加局面大跳变（作战中屏蔽）
  voice: {
    enabled: false,
    pythonExe: 'python',
    script: path.join(DATA, 'speak.py'),
    minIntervalSec: 5,
    // 可选：把 GPT-SoVITS 的某个音色注册成 dsh-pet 的 TTS。
    // 模型权重不进仓库，这里只留字段结构；不填就不启用。
    ellen: {
      root: '',
      pythonExe: '',
      script: '',
      config: '',
      refAudio: '',
      promptText: '',
      promptLang: 'zh',
      textLang: 'zh',
      sampleSteps: 32,
      host: '127.0.0.1',
      port: 9880,
      startTimeoutMs: 180000,
    },
  },
  wake: { mode: 'turn', tier: 'normal', swingThreshold: 15, minGapSec: 300 },
  assistant: {
    pythonExe: 'python',
    script: path.join(DATA, 'assistant.py'),
    panelScript: path.join(DATA, 'assistant_panel.py'),
    port: 8765,
  },
  brief: {
    pythonExe: 'python',
    // 留空则跟随 PAT_HOME
    script: '',
  },
  audio: {
    script: path.join(DATA, 'audio_player.ps1'),
    powershell: 'powershell.exe',
    volume: 50,
    musicDirs: [path.join(DATA, 'songs')],
  },
};

// ---------------- 通用音频播放器 ----------------
// 用 Windows 自带的 WPF MediaPlayer 放本地音频 / http(s) 音频。
// 独立常驻一个 PowerShell helper，插件通过 stdin 发命令；不依赖 ffplay。
const AUDIO_EXTS = new Set(['.mp3', '.wav', '.flac', '.m4a', '.aac', '.ogg', '.opus', '.wma']);
const AUDIO_CACHE = path.join(DATA, 'audio-cache');
let audioProc = null;
let audioSeq = 0;
let audioBuffer = '';
const audioPending = new Map();

/** 只留最近 12 个远程缓存，避免放歌把磁盘堆满。 */
function pruneAudioCache() {
  try {
    const files = fs
      .readdirSync(AUDIO_CACHE, { withFileTypes: true })
      .filter((entry) => entry.isFile())
      .map((entry) => {
        const full = path.join(AUDIO_CACHE, entry.name);
        let mtime = 0;
        try {
          mtime = fs.statSync(full).mtimeMs;
        } catch {
          /* ignore */
        }
        return { full, mtime };
      })
      .sort((a, b) => b.mtime - a.mtime);
    for (const item of files.slice(12)) {
      try {
        fs.unlinkSync(item.full);
      } catch {
        /* ignore */
      }
    }
  } catch {
    /* 缓存目录还没建 */
  }
}

/** 把 http(s) 音频先拉到本地缓存，再交给 WPF；WPF 直接开 http 在部分机器上会卡在 0 秒。 */
function downloadAudio(url, redirects = 4) {
  return new Promise((resolve, reject) => {
    let parsed;
    try {
      parsed = new URL(url);
    } catch {
      reject(new Error('bad-url'));
      return;
    }
    const lib = parsed.protocol === 'https:' ? https : http;
    const req = lib.get(parsed, { timeout: 30000 }, (res) => {
      const code = Number(res.statusCode) || 0;
      if ([301, 302, 303, 307, 308].includes(code) && res.headers.location && redirects > 0) {
        res.resume();
        resolve(downloadAudio(new URL(res.headers.location, parsed).toString(), redirects - 1));
        return;
      }
      if (code < 200 || code >= 300) {
        res.resume();
        reject(new Error(`http-${code}`));
        return;
      }
      const ext = path.extname(parsed.pathname).toLowerCase();
      const suffix = AUDIO_EXTS.has(ext) ? ext : '.mp3';
      fs.mkdirSync(AUDIO_CACHE, { recursive: true });
      pruneAudioCache();
      const file = path.join(AUDIO_CACHE, `remote-${Date.now()}-${randomUUID().slice(0, 8)}${suffix}`);
      const out = fs.createWriteStream(file);
      res.on('error', reject);
      res.pipe(out);
      out.on('finish', () => resolve(file));
      out.on('error', reject);
    });
    req.on('error', reject);
    req.on('timeout', () => req.destroy(new Error('http-timeout')));
  });
}

function audioCfg(config = DEFAULT_CONFIG) {
  return (config && config.audio) || {};
}

function audioScriptOf(config = DEFAULT_CONFIG) {
  return String(audioCfg(config).script || path.join(DATA, 'audio_player.ps1'));
}

function audioShellOf(config = DEFAULT_CONFIG) {
  return String(audioCfg(config).powershell || 'powershell.exe');
}

function audioEnsure(config = DEFAULT_CONFIG) {
  if (audioProc && audioProc.exitCode === null) return audioProc;
  const script = audioScriptOf(config);
  if (!fs.existsSync(script)) throw new Error(`找不到音频播放器: ${script}`);
  const child = spawn(
    audioShellOf(config),
    ['-NoProfile', '-STA', '-ExecutionPolicy', 'Bypass', '-File', script],
    { windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] },
  );
  audioBuffer = '';
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  child.stdout.on('data', (chunk) => {
    audioBuffer += chunk;
    let at;
    while ((at = audioBuffer.indexOf('\n')) >= 0) {
      const line = audioBuffer.slice(0, at).trim();
      audioBuffer = audioBuffer.slice(at + 1);
      if (!line) continue;
      let msg = null;
      try {
        msg = JSON.parse(line);
      } catch {
        continue;
      }
      const waiter = msg && msg.id ? audioPending.get(String(msg.id)) : null;
      if (waiter) {
        audioPending.delete(String(msg.id));
        waiter.resolve(msg);
      }
    }
  });
  child.stderr.on('data', (chunk) => {
    try {
      fs.appendFileSync(path.join(DATA, 'audio.log'), `${new Date().toISOString()} helper ${String(chunk).trim()}\n`, 'utf8');
    } catch {
      /* ignore */
    }
  });
  const fail = (reason) => {
    if (audioProc === child) audioProc = null;
    for (const [id, waiter] of audioPending) {
      audioPending.delete(id);
      waiter.resolve({ ok: false, error: reason });
    }
  };
  child.on('error', (error) => fail(`player-error: ${String(error?.message || error)}`));
  child.on('exit', (code) => fail(`player-exit: ${code}`));
  audioProc = child;
  return child;
}

function audioCommand(action, payload = {}, config = DEFAULT_CONFIG, timeout = 6000) {
  let child;
  try {
    child = audioEnsure(config);
  } catch (error) {
    return Promise.resolve({ ok: false, error: String(error?.message || error) });
  }
  const id = `${Date.now()}-${++audioSeq}`;
  const cmd = { id, action, ...payload };
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      audioPending.delete(id);
      resolve({ ok: false, error: 'timeout' });
    }, timeout);
    audioPending.set(id, {
      resolve: (value) => {
        clearTimeout(timer);
        resolve(value);
      },
    });
    try {
      child.stdin.write(`${JSON.stringify(cmd)}\n`);
    } catch (error) {
      clearTimeout(timer);
      audioPending.delete(id);
      resolve({ ok: false, error: String(error?.message || error) });
    }
  });
}

function audioShutdown() {
  const child = audioProc;
  audioProc = null;
  for (const [id, waiter] of audioPending) {
    audioPending.delete(id);
    waiter.resolve({ ok: false, error: 'shutdown' });
  }
  if (!child) return;
  try {
    child.stdin.write(`${JSON.stringify({ id: `quit-${Date.now()}`, action: 'quit' })}\n`);
  } catch {
    /* ignore */
  }
  setTimeout(() => {
    try {
      if (child.exitCode === null) child.kill();
    } catch {
      /* ignore */
    }
  }, 600).unref?.();
}

/** 播放本地音频或 http(s) 音频；volume 0~100，seconds>0 时到点自动停。 */
async function playAudio(opts = {}, config = DEFAULT_CONFIG) {
  const source = String(opts.file || '').trim();
  if (!source) return { ok: false, error: 'missing-file' };
  let file = source;
  const remote = /^https?:\/\//i.test(source);
  if (remote) {
    try {
      file = await downloadAudio(source);
    } catch (error) {
      return { ok: false, error: `http-download-failed: ${String(error?.message || error)}` };
    }
  }
  const volume = Math.max(0, Math.min(100, Number(opts.volume ?? audioCfg(config).volume ?? 50) || 0));
  const start = Math.max(0, Number(opts.start) || 0);
  const rawSeconds = Number(opts.seconds);
  const seconds = Number.isFinite(rawSeconds) && rawSeconds > 0 ? Math.min(3600, rawSeconds) : 0;
  const result = await audioCommand('play', { file, volume, start }, config, 8000);
  if (remote) {
    result.source = source;
    result.cached = file;
    if (!result.ok) {
      try {
        fs.unlinkSync(file);
      } catch {
        /* ignore */
      }
    }
  }
  if (result.ok && seconds > 0) {
    const timer = setTimeout(() => {
      void audioCommand('stop', {}, config, 2000);
    }, seconds * 1000);
    timer.unref?.();
    result.stopAt = new Date(Date.now() + seconds * 1000).toISOString();
  }
  return result;
}

/** 列出音乐目录里的音频；query 为空时列前 limit 个。 */
function listAudio(config = DEFAULT_CONFIG, query = '', limit = 40) {
  const dirs = new Set();
  const ac = audioCfg(config);
  for (const dir of ac.musicDirs || []) if (dir) dirs.add(String(dir));
  if (config.songs && config.songs.dir) dirs.add(String(config.songs.dir));
  dirs.add(path.join(DATA, 'songs'));
  const q = String(query || '').trim().toLowerCase();
  const items = [];
  for (const dir of dirs) {
    let entries = [];
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const entry of entries) {
      if (!entry.isFile()) continue;
      const ext = path.extname(entry.name).toLowerCase();
      if (!AUDIO_EXTS.has(ext)) continue;
      if (q && !entry.name.toLowerCase().includes(q)) continue;
      const full = path.join(dir, entry.name);
      let size = 0;
      let mtime = 0;
      try {
        const st = fs.statSync(full);
        size = st.size;
        mtime = st.mtimeMs;
      } catch {
        /* ignore */
      }
      items.push({ name: entry.name, path: full, size, mtime });
    }
  }
  items.sort((a, b) => b.mtime - a.mtime || a.name.localeCompare(b.name));
  return { ok: true, query: q, dirs: [...dirs], total: items.length, items: items.slice(0, Math.max(1, Math.min(100, limit))) };
}

/** 播放配置里指定的成品。start/seconds 都是秒，seconds<=0 表示整首。 */
async function singSong(opts = {}, config = DEFAULT_CONFIG) {
  const songs = config.songs || {};
  const dir = String(songs.dir || path.join(DATA, 'songs'));
  // 具体曲目不随仓库分发：在 config.json 的 songs.withMusic / songs.acapella 里填文件名。
  const withMusic = String(songs.withMusic || '');
  const acapella = String(songs.acapella || '');
  const chosen = opts.vocal === true ? acapella : withMusic;
  if (!chosen) return { ok: false, error: 'songs.withMusic / songs.acapella 还没配置' };
  const file = path.join(dir, chosen);
  if (!fs.existsSync(file)) return { ok: false, error: `找不到音频: ${file}` };
  const start = Math.max(0, Number(opts.start) || 0);
  const rawSeconds = Number(opts.seconds);
  const seconds = Number.isFinite(rawSeconds) && rawSeconds > 0 ? Math.min(600, rawSeconds) : 0;
  // 唱歌当背景音乐：默认是说话音量的一半，可用 songs.gain 单独覆盖
  const voiceGain = Number((config.voice || {}).gain ?? 0.5);
  const songGain = (config.songs || {}).gain;
  const gain = Number.isFinite(Number(songGain)) ? Number(songGain) : voiceGain * 0.5;
  const volume = Math.max(0, Math.min(2, gain));
  const played = await playAudio({ file, volume: Math.round(volume * 100), start, seconds }, config);
  if (!played.ok) return { ok: false, error: played.error || 'play-failed' };
  try {
    fs.appendFileSync(
      path.join(DATA, 'sing.log'),
      `${new Date().toISOString()} ${path.basename(file)} ${start}s ${seconds > 0 ? '+' + seconds + 's' : 'whole'} vol=${volume}\n`,
    );
  } catch {
    /* ignore */
  }
  return { ok: true, file: path.basename(file), start, seconds, volume };
}

function ensureDirs() {
  fs.mkdirSync(BUS, { recursive: true });
}

function loadConfig() {
  ensureDirs();
  try {
    if (fs.existsSync(CONFIG)) {
      const raw = JSON.parse(fs.readFileSync(CONFIG, 'utf8'));
      return {
        ...DEFAULT_CONFIG,
        ...raw,
        reader: { ...DEFAULT_CONFIG.reader, ...(raw.reader || {}) },
        pet: { ...DEFAULT_CONFIG.pet, ...(raw.pet || {}) },
        voice: { ...DEFAULT_CONFIG.voice, ...(raw.voice || {}) },
        wake: { ...DEFAULT_CONFIG.wake, ...(raw.wake || {}) },
        assistant: { ...DEFAULT_CONFIG.assistant, ...(raw.assistant || {}) },
        audio: { ...DEFAULT_CONFIG.audio, ...(raw.audio || {}) },
        songs: { ...(raw.songs || {}) },
      };
    }
  } catch {
    /* 配置坏了用默认 */
  }
  return structuredClone(DEFAULT_CONFIG);
}

function saveConfig(cfg) {
  ensureDirs();
  fs.writeFileSync(CONFIG, JSON.stringify(cfg, null, 2), 'utf8');
}

function readJson(p, fallback = null) {
  for (let i = 0; i < 2; i += 1) {
    try {
      return JSON.parse(fs.readFileSync(p, 'utf8'));
    } catch {
      if (i === 0) {
        const until = Date.now() + 40;
        while (Date.now() < until) {
          /* 等正在写入的文件写完再读 */
        }
      }
    }
  }
  return fallback;
}

function writeJson(p, value) {
  ensureDirs();
  fs.writeFileSync(p, JSON.stringify(value, null, 2), 'utf8');
}

const children = new Map();

function alive(kind) {
  const child = children.get(kind);
  return Boolean(child && child.exitCode === null && !child.killed);
}

/** 起之前先把同脚本的残留进程清掉，避免叠成两三个 */
function killStale(script) {
  try {
    const name = path.basename(script);
    execFileSync(
      'powershell.exe',
      ['-NoProfile', '-Command',
        `Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -like '*${name}*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }`],
      { timeout: 8000, windowsHide: true },
    );
  } catch {
    /* 清不掉就算了，不影响启动 */
  }
}

function startProcess(kind, exe, args, logName, script) {
  if (script) killStale(script);
  if (alive(kind)) return { started: false, reason: 'already-running', pid: children.get(kind).pid };
  ensureDirs();
  const log = fs.openSync(path.join(DATA, `${logName}.log`), 'a');
  const child = spawn(exe, args, { detached: true, stdio: ['ignore', log, log], windowsHide: true });
  child.unref();
  children.set(kind, child);
  return { started: true, pid: child.pid };
}

function stopProcess(kind) {
  const child = children.get(kind);
  if (!child) return { stopped: false, reason: 'not-managed' };
  try {
    child.kill();
  } catch {
    /* ignore */
  }
  children.delete(kind);
  return { stopped: true };
}

function serviceOf(ctx, serviceName) {
  if (!ctx) return null;
  try {
    if (typeof ctx.get === 'function') {
      const viaGet = ctx.get(serviceName);
      if (viaGet) return viaGet;
    }
  } catch {
    /* 服务没注册 */
  }
  try {
    return ctx[serviceName] ?? null;
  } catch {
    return null;
  }
}

/** 唤醒一条消息（DSH 的 followup 要 user 角色的 MessageBase）。 */
function followupMessage(text) {
  return {
    id: randomUUID(),
    role: 'user',
    content: [{ type: 'text', text: String(text ?? '') }],
    source: { kind: 'dsh-pat' },
  };
}

async function wakeSession(ctx, sessionId, text) {
  const sc = serviceOf(ctx, 'sessionController');
  if (!sc?.resolveAgent) return { ok: false, reason: 'no-session-controller' };
  if (!sessionId) return { ok: false, reason: 'no-session-id' };
  try {
    // 先记下当前游标：回复只取这次唤醒之后新产生的 assistant 消息，不把旧聊天翻出来。
    let cursor = null;
    try {
      if (typeof sc.state === 'function') {
        const st = await sc.state({ sessionId }, new AbortController().signal);
        if (Number.isSafeInteger(st?.cursor)) cursor = st.cursor;
      }
    } catch {
      cursor = null;
    }
    const resolved = await sc.resolveAgent(sessionId);
    if (!resolved || resolved.error || !resolved.agent) {
      return { ok: false, reason: String(resolved?.error?.message ?? resolved?.error ?? 'resolve-failed') };
    }
    resolved.agent.followup(followupMessage(text));
    let flushed = null;
    try {
      const sessions = serviceOf(ctx, 'sessions');
      if (sessions?.flush) flushed = await sessions.flush(resolved.agent.session);
    } catch {
      flushed = false;
    }
    return { ok: true, flushed, cursor };
  } catch (e) {
    return { ok: false, reason: String(e?.message ?? e).slice(0, 160) };
  }
}

/** 从一条 assistant/message 事件里取最终文本，并标记它是否已经走过 pet_say。 */
function assistantTextOfRecord(record) {
  const event = record && record.event;
  if (!event || event.type !== 'assistant/message') return { text: '', usedPetSay: false };
  const content = event?.data?.message?.content;
  if (!Array.isArray(content)) return { text: '', usedPetSay: false };
  let text = '';
  let usedPetSay = false;
  for (const block of content) {
    if (!block || typeof block !== 'object') continue;
    if (block.type === 'tool-call' && /(?:^|_)pet_say$/.test(String(block.name || ''))) usedPetSay = true;
    if (block.type === 'text' && typeof block.text === 'string' && block.text.trim() !== '') text = block.text.trim();
  }
  return { text, usedPetSay };
}

/**
 * 等这次唤醒的回复落地，只取 afterSeq 之后新产生的文本。
 * DSH 的 wait 本身就是「等回合安静/需要输入/超时」，这里再套一层是为了避开
 * 刚 followup 完 agent 还没真正进入 running 的空档。
 */
async function waitForSessionReply(ctx, sessionId, afterSeq, timeoutMs = 90000, signal = null) {
  const sc = serviceOf(ctx, 'sessionController');
  if (!sc || typeof sc.wait !== 'function') return { ok: false, reason: 'no-wait' };
  if (!Number.isSafeInteger(afterSeq) || afterSeq < 0) return { ok: false, reason: 'no-cursor' };
  const deadline = Date.now() + Math.max(5000, timeoutMs);
  let last = 'unknown';
  while (Date.now() < deadline) {
    if (signal?.aborted) return { ok: false, reason: 'aborted' };
    const remain = Math.max(1000, Math.min(20000, deadline - Date.now()));
    try {
      const res = await sc.wait(
        { sessionId, afterSeq, timeoutMs: remain, maxMessages: 12 },
        new AbortController().signal,
      );
      last = String(res?.reason || 'unknown');
      const records = Array.isArray(res?.output?.records) ? res.output.records : [];
      for (const record of records) {
        const picked = assistantTextOfRecord(record);
        if (picked.text) {
          return {
            ok: true,
            text: picked.text,
            usedPetSay: picked.usedPetSay,
            reason: last,
            seq: Number(record?.event?.seq) || null,
          };
        }
      }
      if (res?.reason === 'input-required') return { ok: false, reason: 'input-required' };
    } catch (e) {
      last = String(e?.message || e).slice(0, 160);
    }
    if (signal?.aborted) return { ok: false, reason: 'aborted' };
    await new Promise((resolve) => setTimeout(resolve, 800));
  }
  return { ok: false, reason: `timeout:${last}` };
}

let KEY_CARDS = [];
function loadKeyCards() {
  try {
    const table = JSON.parse(fs.readFileSync(path.join(DATA, 'lineups.json'), 'utf8'));
    const names = new Set();
    for (const [k, v] of Object.entries(table)) {
      if (k.startsWith('_') || !v || typeof v !== 'object') continue;
      for (const c of v.cards || []) {
        const n = String(c).split('：')[0].split(':')[0].trim();
        if (n) names.add(n);
      }
    }
    KEY_CARDS = [...names];
  } catch {
    KEY_CARDS = [];
  }
}
loadKeyCards();

function isKeyCard(text) {
  const t = String(text || '');
  return KEY_CARDS.some((n) => n && (t.includes(n) || n.includes(t)));
}

const EVENT_LABEL = {
  'game-start': '开局',
  boss: 'BOSS 回合',
  turn: '回合推进',
  'level-jump': '层数跳变',
  'shop-new': '商店换牌',
  spectate: '观战切换',
  'enemy-alert': '关注敌人出现',
};

function describeEvent(ev) {
  const d = ev.data || {};
  switch (ev.type) {
    case 'turn':
      return `第 ${d.turn} 回合`;
    case 'level-jump':
      return `${d.name} ${d.from} → ${d.to}`;
    case 'shop-new':
      return `商店新上 ${(d.cards || []).slice(0, 3).join('、')}`;
    case 'spectate':
      return d.on ? '切到观战' : '回到自己的局';
    case 'boss': {
      const d = ev.data || {};
      return `BOSS 了${d.enemyPct !== undefined ? `，对面 ${d.enemyPct}%` : ''}，集火`;
    }
    case 'enemy-alert': {
      const d = ev.data || {};
      const names = Array.isArray(d.names) ? d.names.filter(Boolean) : [];
      const cats = Array.isArray(d.categories) ? d.categories.filter(Boolean) : [];
      const parts = [...names, ...cats];
      return `对面出现：${parts.join('、') || '关注的敌人'}`;
    }
    case 'round': {
      const d = ev.data || {};
      // 新管线的事件自带一句中性描述（text），优先用它；老精简读屏的字段做兜底
      if (typeof d.text === 'string' && d.text.trim() !== '') return d.text.trim();
      const turn = d.turn ?? d.round;
      if (turn === undefined || turn === null) return '回合推进（读不到回合数）';
      if (d.hp !== undefined || d.prevHp !== undefined) {
        const delta = Number(d.delta ?? 0);
        const tail = delta >= 0 ? '血没掉（这波完美）' : `血少了 ${Math.abs(delta)}（${d.prevHp} → ${d.hp}）`;
        return `第 ${turn} 回合：${tail}`;
      }
      return `第 ${turn} 回合`;
    }
    case 'manual':
      return '玩家点了刷新，想让你看一眼';
    case 'game-start':
      return '又开一局';
    case 'game-over': {
      const d = ev.data || {};
      const r = d.passedRound ?? d.round;
      if (d.kind === 'lose') return `这局断了${r ? `，打到 ${r}` : ''}，没事再来`;
      return `这局过了${r ? `，打到 ${r}` : ''}`;
    }
    case 'loss': {
      const d = ev.data || {};
      return `这波掉了 ${d.dropped ?? '?'} 点血`;
    }
    case 'hp-low': {
      const d = ev.data || {};
      const hp = Array.isArray(d.hp) ? d.hp.filter((v) => typeof v === 'number') : [];
      return `血见底了（${hp.join('/') || '读不到'}），别再漏`;
    }
    case 'view-self':
      return '观战切回自己';
    case 'settle': {
      const d = ev.data || {};
      const text = typeof d.text === 'string' ? d.text.trim() : '';
      return text || '这波收尾了';
    }
    case 'covenant': {
      const d = ev.data || {};
      const text = typeof d.text === 'string' ? d.text.trim() : '';
      return text || '盟约动了';
    }
    case 'perfect':
      return '漂亮，这波一个没漏';
    case 'coop':
      return '进协防了，没漏的兜一下';
    case 'dead': {
      const d = ev.data || {};
      return d.seat ? `${d.seat} 号位没了` : '有人倒了';
    }
    case 'turn': {
      const d = ev.data || {};
      return `第 ${d.round ?? '?'} 回合，来了，前排先顶住`;
    }
    default:
      return ev.type;
  }
}

// 插件只提供事实、工具和读屏能力，不定义人格。人格/语气归 dsh-pet。
const COMPANION_ORIENTATION = [
  '陪玩插件只提供局面事实、工具和读屏能力；不定义、不改变桌宠原本的人设和说话方式。',
  '第一次进入陪玩：先读 `pat_manual`；需要背景/规则/当前局面时读 `pat_context`；想亲眼看一帧用 `pat_screen`。',
  '事实和表达分开：只说你看到的；要不要说、怎么说，按桌宠原本的设定来。',
].join('\n');

// 规则速记：优先读 pat\game-rules.md（你自己改这个文件就行），读不到就用这份兜底
const COMPANION_RULES_FALLBACK = [
  '卫戍协议规则速记（骨架，不是数值表）：',
  '- 塔防 + 自走棋 + 肉鸽，最多 4 人 PVE；整备（商店/盟约/摆人）→ 战斗 → 结算 → 下一回合，一局约 15 回合。',
  '- 经济：没有利息；干员卖出一律 1 块；3 名同名初始干员自动合成 1 名精锐（销毁 2 发 1，并临时刷 3 名高一阶、0 元的）。',
  '- 成长：升本（调度中心等级）决定上阵人数和商店档位；干员靠三合一升精锐。',
  '- 盟约（羁绊）：大盟约是阵营骨架（大炎/维多利亚/阿戈尔/远见/精准/坚守/突袭/迅捷/灵巧/协防/叙拉古/卡西米尔/萨尔贡/谢拉格/拉特兰/伊比利亚等），小盟约有绝技/奥术/独行/奇迹/投资人等；靠叠层变强，层数高不等于已经吃到效果。',
  '- 看盘规矩：第 1～3 回合完全不看羁绊；第 4 回合起，只有 羁绊值 > 10 × 当前回合数 才值得看、值得提。',
  '- 独立模拟生命不归零就算过；同盟模拟有人漏怪进「联防」，没漏的可以进去兜底，兜底每杀一只少扣一点血。',
  '- 完整机制查 game-rules.md；没读到的数值不猜。',
].join('\n');

const readCompanionRules = () => {
  try {
    const text = fs.readFileSync(path.join(DATA, 'game-rules.md'), 'utf8').trim();
    if (text) return text;
  } catch {
    /* 读不到就用兜底 */
  }
  return COMPANION_RULES_FALLBACK;
};

const readDoc = (file) => {
  try {
    return fs.readFileSync(file, 'utf8').replace(/\r\n/g, '\n').trim();
  } catch {
    return '';
  }
};

/** 从 Markdown 里取一段：按 `## ` 标题匹配关键词；没匹配到就返回全文。 */
const docSection = (markdown, keyword) => {
  const md = String(markdown || '');
  const key = String(keyword || '').trim();
  if (!md || !key || key === 'all') return md;
  const lines = md.split('\n');
  const picked = [];
  let on = false;
  for (const line of lines) {
    if (/^##\s+/.test(line)) on = line.includes(key);
    if (on) picked.push(line);
  }
  return picked.join('\n').trim() || md;
};

const gameIntro = () => readDoc(INTRO_FILE) || '（没有 game-intro.md：只知道这是《明日方舟》的卫戍协议，具体背景没读到。）';
const gameManual = () => readDoc(MANUAL_FILE) || '（没有 manual.md：先只用 pat_context / pat_brief / pat_look，别猜工具。）';

export function apply(ctx, config) {
  const cfg = { ...loadConfig(), ...(config || {}) };
  cfg.assistant = { ...DEFAULT_CONFIG.assistant, ...(cfg.assistant || {}) };
  ensureDirs();

  // 只写“插件补什么”，不写“你是谁”。人格/语气由 dsh-pet 负责。
  try {
    const sp = typeof ctx.get === 'function' ? ctx.get('systemPrompt') : null;
    if (sp && typeof sp.section === 'function') {
      sp.section({ id: 'dsh-pat-style', text: COMPANION_ORIENTATION });
      const rules = readCompanionRules();
      if (rules) sp.section({ id: 'dsh-pat-rules', text: rules });
    }
  } catch {
    /* 没有这个服务就算了，不影响陪玩功能 */
  }

  const disposers = [];
  const SESSION_FILE = path.join(BUS, 'dsh-session.txt');
  let sessionId = (() => {
    try {
      return fs.readFileSync(SESSION_FILE, 'utf8').trim() || null;
    } catch {
      return null;
    }
  })(); // 最近一次调用工具的会话，也是点“卫戍协议启动”时叫醒的目标
  const rememberSession = (sid) => {
    if (!sid || /group/i.test(String(sid))) return;
    sessionId = sid;
    try {
      fs.writeFileSync(SESSION_FILE, String(sid), 'utf8');
    } catch {
      /* 记不住也不影响当前进程 */
    }
  };
  const WM_FILE = path.join(BUS, 'plugin-watermark.json');
  const readWm = () => {
    try {
      return Number(JSON.parse(fs.readFileSync(WM_FILE, 'utf8')).at) || 0;
    } catch {
      return 0;
    }
  };
  const writeWm = (at) => {
    try {
      writeJson(WM_FILE, { at });
    } catch {
      /* ignore */
    }
  };
  let watermark = readWm(); // 已处理到的事件时间戳（落盘，防重复唤醒）
  let lastWakeAt = 0;
  let lastVoiceAt = 0;
  const LAST_WAKE = path.join(BUS, 'last-wake.json');
  const readLastWake = () => {
    try {
      return Number(JSON.parse(fs.readFileSync(LAST_WAKE, 'utf8')).at) || 0;
    } catch {
      return 0;
    }
  };

  const register = (toolName, description, properties, required, execute) => {
    disposers.push(
      ctx.tools.register({
        name: toolName,
        description,
        parameters: { type: 'object', properties, required, additionalProperties: false },
        output: {
          schema: { type: 'object', properties: { text: { type: 'string' } }, required: ['text'], additionalProperties: false },
          render: (_, value) => [{ type: 'text', text: String(value?.text ?? '') }],
        },
        async execute(args, exec) {
          exec?.signal?.throwIfAborted?.();
          try {
            const sid = exec?.agent?.session?.id;
            if (sid) rememberSession(sid);
          } catch {
            /* ignore */
          }
          return { text: JSON.stringify(await execute(args || {}, exec), null, 2) };
        },
      }),
    );
  };

  // ---------- 助手模式（A1）：默认关闭的只读面板 ----------
  const ASSISTANT_STATE = path.join(BUS, 'assistant.json');
  const ASSISTANT_CONFIG = path.join(BUS, 'assistant-config.json');
  const ASSISTANT_PID = path.join(BUS, 'assistant.pid');
  const ASSISTANT_PANEL_PID = path.join(BUS, 'assistant-panel.pid');
  const ASSISTANT_DEFAULTS = {
    enabled: false,
    panel: false,
    overlay: { shop: false, routes: false, placement: false, unknown: false, flyMode: 'all' },
    features: { setup: true, covenant: true, economy: true, field: false, enemies: false, placement: false, lineup: true, history: true },
    port: 8765,
    dataPath: 'D:\\高效雅雅·卫戍协议助手 版本 1.3.6\\StrongholdAssistant\\data',
  };

  function assistantPaths() {
    const a = cfg.assistant || {};
    return {
      pythonExe: String(a.pythonExe || cfg.reader?.pythonExe || 'python'),
      script: String(a.script || path.join(DATA, 'assistant.py')),
      panelScript: String(a.panelScript || path.join(DATA, 'assistant_panel.py')),
      port: Math.max(1024, Math.min(65535, Number(a.port) || 8765)),
    };
  }

  function pidAlive(pid) {
    try {
      const n = Number(pid);
      if (!Number.isFinite(n) || n <= 0) return false;
      process.kill(n, 0);
      return true;
    } catch {
      return false;
    }
  }

  function readPidFile(file) {
    try {
      return Number(fs.readFileSync(file, 'utf8').trim()) || null;
    } catch {
      return null;
    }
  }

  function readAssistantConfig() {
    const raw = readJson(ASSISTANT_CONFIG, {}) || {};
    const out = JSON.parse(JSON.stringify(ASSISTANT_DEFAULTS));
    for (const [key, value] of Object.entries(raw)) {
      if (key !== 'overlay' && key !== 'features') out[key] = value;
    }
    for (const key of ['overlay', 'features']) {
      if (raw[key] && typeof raw[key] === 'object') out[key] = { ...out[key], ...raw[key] };
    }
    out.enabled = Boolean(out.enabled);
    out.panel = Boolean(out.panel);
    out.port = Math.max(1024, Math.min(65535, Number(out.port) || 8765));
    return out;
  }

  function writeAssistantConfig(value) {
    writeJson(ASSISTANT_CONFIG, value);
  }

  async function panelHealth(port) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/api/health`, { signal: AbortSignal.timeout(1200) });
      const data = await res.json();
      return { ok: Boolean(res.ok && data?.ok), port, pid: data?.pid ?? null, hasState: Boolean(data?.hasState) };
    } catch (error) {
      return { ok: false, port, error: String(error?.message || error).slice(0, 120) };
    }
  }

  async function waitPanel(port, timeoutMs = 3000) {
    const until = Date.now() + timeoutMs;
    let last = { ok: false, port };
    while (Date.now() < until) {
      last = await panelHealth(port);
      if (last.ok) return last;
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    return last;
  }

  function openLocalUrl(url) {
    try {
      execFileSync('cmd.exe', ['/c', 'start', '', url], { timeout: 5000, windowsHide: true });
      return true;
    } catch {
      return false;
    }
  }

  async function ensurePanel(paths, openBrowser) {
    const health = await panelHealth(paths.port);
    if (health.ok) {
      if (openBrowser) openLocalUrl(`http://127.0.0.1:${paths.port}/`);
      return { started: false, health };
    }
    const args = [paths.panelScript, '--port', String(paths.port)];
    if (openBrowser) args.push('--open');
    const started = startProcess('panel', paths.pythonExe, args, 'assistant-panel', paths.panelScript);
    const ready = await waitPanel(paths.port, 3000);
    return { ...started, health: ready };
  }

  function startAssistantWatcher(paths) {
    if (alive('assistant')) return { started: false, pid: children.get('assistant')?.pid ?? null };
    return startProcess('assistant', paths.pythonExe, [paths.script, '--watch', '--interval', '2'], 'assistant', paths.script);
  }

  async function openAssistantFeatures() {
    const paths = assistantPaths();
    const panel = await ensurePanel(paths, false);
    const url = `http://127.0.0.1:${paths.port}/?view=features`;
    if (panel.health?.ok) openLocalUrl(url);
    await petSay('功能一览已打开：面板左边「功能」页，桌宠、陪玩、助手和工具都在那里', 10);
    return { ok: Boolean(panel.health?.ok), action: 'features', url, panel };
  }

  async function enableAssistant(openBrowser = true) {
    const paths = assistantPaths();
    const next = readAssistantConfig();
    next.enabled = true;
    next.panel = true;
    next.port = paths.port;
    writeAssistantConfig(next);
    const watcher = startAssistantWatcher(paths);
    const panel = await ensurePanel(paths, openBrowser);
    registerAssistantMenu(assistantMenuLabel(next)).catch(() => {});
    return { ok: Boolean(panel.health?.ok), config: next, watcher, panel };
  }

  async function disableAssistant() {
    const paths = assistantPaths();
    const next = readAssistantConfig();
    next.enabled = false;
    next.panel = false;
    writeAssistantConfig(next);
    stopProcess('assistant');
    stopProcess('panel');
    killStale(paths.script);
    killStale(paths.panelScript);
    children.delete('assistant');
    children.delete('panel');
    for (const file of [ASSISTANT_PID, ASSISTANT_PANEL_PID]) {
      try { fs.unlinkSync(file); } catch { /* ignore */ }
    }
    registerAssistantMenu(assistantMenuLabel(next)).catch(() => {});
    return { ok: true, config: next };
  }

  async function closeAssistantPanel() {
    const paths = assistantPaths();
    const next = readAssistantConfig();
    next.panel = false;
    writeAssistantConfig(next);
    stopProcess('panel');
    killStale(paths.panelScript);
    children.delete('panel');
    try { fs.unlinkSync(ASSISTANT_PANEL_PID); } catch { /* ignore */ }
    return { ok: true, config: next };
  }

  async function assistantStatus() {
    const paths = assistantPaths();
    const config = readAssistantConfig();
    const health = await panelHealth(paths.port);
    const state = readJson(ASSISTANT_STATE, null);
    const watcherPid = readPidFile(ASSISTANT_PID);
    const panelPid = readPidFile(ASSISTANT_PANEL_PID);
    return {
      config,
      paths,
      processes: {
        assistant: alive('assistant') || pidAlive(watcherPid),
        panel: alive('panel') || health.ok || pidAlive(panelPid),
        watcherPid,
        panelPid,
      },
      health,
      state: state ? {
        at: state.at,
        status: state.status,
        enabled: state.enabled,
        phase: state.match?.phase,
        round: state.match?.round,
        confidence: state.match?.roundConfidence,
      } : null,
    };
  }

  register(
    'pat_look',
    '读陪玩桌宠当前看到的东西：局面快照 + 最近事件 + 她最近说过的话 + 最近一帧截图路径。插件只给事实，判断由你来做。想看刚抓的一帧用 pat_screen。',
    { events: { type: 'number', description: '最近事件条数，默认 8，最多 40' } },
    [],
    async (args) => {
      const events = readJson(path.join(BUS, 'events.json'), []) || [];
      const n = Math.max(1, Math.min(40, Number(args.events) || 8));
      const shot = [LIVE_SHOT, path.join(BUS, 'latest.jpg'), path.join(BUS, 'latest.png')]
        .find((file) => fs.existsSync(file)) || null;
      const said = readJson(path.join(BUS, 'said.json'), []) || [];
      return {
        snapshot: readJson(path.join(BUS, 'snapshot.json'), {}),
        panel: readJson(path.join(BUS, 'state.json'), {}),
        events: events.slice(-n),
        lastSaid: said.length ? said[said.length - 1] : null,
        screenshot: shot,
        screenshotNote: 'screenshot 是最近一帧游戏窗口截图，可以直接用看图工具看；snapshot 是 OCR 粗读。想看刚抓的一帧用 pat_screen。',
        wake: cfg.wake,
        processes: { reader: alive('reader'), pet: alive('pet') },
      };
    },
  );

  register(
    'pat_manual',
    '读陪玩工具手册：能用什么、什么时候用、权限和边界。section 可选 tools / flow / boundaries / context，默认 all。不定义人格和语气。',
    {
      section: { type: 'string', description: 'tools / flow / boundaries / context；默认 all' },
    },
    [],
    async (args) => {
      const section = String(args.section || 'all');
      const aliases = {
        tools: '工具清单',
        flow: '什么时候可以开口',
        boundaries: '不要做',
        context: '第一次启动',
      };
      const text = section === 'all'
        ? gameManual()
        : docSection(gameManual(), aliases[section] || section);
      return { ok: true, section, text };
    },
  );

  register(
    'pat_context',
    '读陪玩上下文：游戏背景 + 规则 + 当前局面（brief）。part 可选 intro / rules / now / all，默认 all。只读，不改局面。',
    {
      part: { type: 'string', enum: ['all', 'intro', 'rules', 'now'] },
    },
    [],
    async (args) => {
      const part = String(args.part || 'all');
      const brief = buildBrief(8000) || readJson(BRIEF_JSON, null);
      const snapshot = readJson(path.join(BUS, 'snapshot.json'), {}) || {};
      const panel = readJson(path.join(BUS, 'state.json'), {}) || {};
      const events = readJson(path.join(BUS, 'events.json'), []) || [];
      const out = { ok: true, at: new Date().toISOString(), part };
      if (part === 'all' || part === 'intro') out.intro = gameIntro();
      if (part === 'all' || part === 'rules') out.rules = readCompanionRules();
      if (part === 'all' || part === 'now') {
        out.now = {
          brief,
          snapshot,
          panel,
          events: events.slice(-8),
        };
        if (!brief && !Object.keys(snapshot).length) {
          out.note = '还没有局面数据：读屏没在跑，或游戏不在前台。不要猜。';
        }
      }
      return out;
    },
  );

  register(
    'pat_screen',
    '让现有读屏立刻抓一帧：返回刚抓的游戏窗口图片路径 + 最新快照。只在想亲眼看一眼时用；不另起第二套读屏进程。',
    {},
    [],
    async () => {
      const st = readCompanion();
      if (!st.on || !readerAlive(st.readerPid)) {
        return {
          ok: false,
          note: '读屏没在跑：先让玩家点“卫戍协议启动”，或玩家明确同意后用 pat_reader start。',
        };
      }
      const id = `${Date.now()}-${Math.random().toString(16).slice(2)}`;
      try {
        fs.rmSync(CAPTURE_REPLY, { force: true });
      } catch {
        /* ignore */
      }
      writeJson(CAPTURE_REQUEST, { id, at: Date.now() });
      const snapPath = path.join(BUS, 'snapshot.json');
      let snapBefore = 0;
      try {
        snapBefore = fs.statSync(snapPath).mtimeMs;
      } catch {
        /* 还没有 snapshot：等它新写一份 */
      }
      const deadline = Date.now() + 12000;
      while (Date.now() < deadline) {
        const reply = readJson(CAPTURE_REPLY, null);
        if (reply && String(reply.id) === id) {
          if (!reply.ok) {
            return {
              ok: false,
              id,
              reason: reply.reason || 'no-frame',
              note: '读屏回了，但这一帧没抓到：游戏可能不在前台，或窗口没在渲染。',
            };
          }
          // 图片先落盘，OCR 稍后写 snapshot；再等一小会儿，尽量给同一帧的粗读。
          const snapDeadline = Date.now() + 4000;
          let snapAfter = snapBefore;
          while (Date.now() < snapDeadline) {
            try {
              snapAfter = fs.statSync(snapPath).mtimeMs;
              if (snapAfter > snapBefore) break;
            } catch {
              /* ignore */
            }
            await new Promise((resolve) => setTimeout(resolve, 200));
          }
          const snapshot = readJson(snapPath, {}) || {};
          const events = readJson(path.join(BUS, 'events.json'), []) || [];
          return {
            ok: true,
            id,
            at: reply.at,
            image: String(reply.path || LIVE_SHOT),
            width: reply.width,
            height: reply.height,
            source: reply.source,
            snapshot,
            snapshotFresh: snapAfter > snapBefore,
            events: events.slice(-6),
            note: snapAfter > snapBefore
              ? '刚抓的一帧游戏窗口截图；snapshot 是同一帧的 OCR 粗读。'
              : '刚抓的一帧游戏窗口截图；snapshot 可能还是上一帧，以图片为准。',
          };
        }
        await new Promise((resolve) => setTimeout(resolve, 250));
      }
      return {
        ok: false,
        id,
        note: '读屏 12 秒没回帧：可能读屏卡住、游戏不在前台，或这一帧抓不到。',
      };
    },
  );

  register(
    'pat_say',
    '旧名兼容：说一句话到 dsh-pet 气泡，现在也走 broadcast。新代码优先用 pet_say。',
    {
      text: { type: 'string', description: '要说的话，一到两句，不要 Markdown' },
      ttl: { type: 'number', description: '气泡秒数，默认 7' },
      voice: { type: 'boolean', description: '是否用艾莲的声线念出来，默认念（配置里可整体关掉）' },
    },
    ['text'],
    async (args) => {
      const text = String(args.text || '').trim();
      if (!text) throw new Error('text 不能为空');
      const seconds = Number(args.ttl) > 0 ? Number(args.ttl) : 7;
      const petResult = await petSay(text, seconds);
      const historyPath = path.join(BUS, 'said.json');
      const history = readJson(historyPath, []) || [];
      history.push({ at: Date.now(), text });
      writeJson(historyPath, history.slice(-200));

      // 念出来：艾莲声线；太密的连续两次不说话，避免吵
      let spoke = false;
      const vcfg = cfg.voice || {};
      const wantVoice = args.voice === undefined ? true : Boolean(args.voice);
      if (wantVoice && vcfg.enabled && vcfg.script) {
        const gap = Math.max(0, Number(vcfg.minIntervalSec) || 0) * 1000;
        if (Date.now() - lastVoiceAt >= gap) {
          try {
            const voiceLog = fs.openSync(path.join(DATA, 'voice.log'), 'a');
            const child = spawn(String(vcfg.pythonExe || 'python'), [String(vcfg.script), text], {
              detached: true,
              stdio: ['ignore', voiceLog, voiceLog],
              windowsHide: true,
            });
            child.unref();
            lastVoiceAt = Date.now();
            spoke = true;
          } catch {
            spoke = false;
          }
        }
      }
      return { said: text, pet: petResult, voice: spoke };
    },
  );


  register(
    'pat_assistant',
    '助手模式总开关 / 面板控制（A0 只读面板）。默认关闭；打开后只读画面，不点击、不按键、不调模型。',
    {
      action: {
        type: 'string',
        enum: ['status', 'enable', 'disable', 'open', 'close', 'restart'],
        description: 'status 查状态；enable 开总开关+面板；disable 全关；open 开并打开浏览器；close 只关面板；restart 重启',
      },
      openBrowser: { type: 'boolean', description: 'enable / restart 时是否打开浏览器，默认 true' },
    },
    [],
    async (args) => {
      const action = String(args.action || 'status');
      const openBrowser = args.openBrowser === undefined ? true : Boolean(args.openBrowser);
      if (action === 'status') return assistantStatus();
      if (action === 'enable') return enableAssistant(openBrowser);
      if (action === 'open') return enableAssistant(true);
      if (action === 'disable') return disableAssistant();
      if (action === 'close') return closeAssistantPanel();
      if (action === 'restart') {
        await disableAssistant();
        await new Promise((resolve) => setTimeout(resolve, 400));
        return enableAssistant(openBrowser);
      }
      return { ok: false, error: `unknown action: ${action}` };
    },
  );

  register(
    'pat_assistant_panel',
    '按需读取助手面板的一小段（不自动进 brief、不自动唤醒）。面板没开或没有 assistant.json 时返回空。',
    {
      section: {
        type: 'string',
        enum: ['match', 'economy', 'field', 'enemies', 'lineup', 'history', 'events', 'all'],
        description: '要读的面板区块，默认 match',
      },
    },
    [],
    async (args) => {
      const section = String(args.section || 'match');
      const state = readJson(ASSISTANT_STATE, null);
      if (!state) {
        return { ok: false, note: '助手模式未开启，或还没有 assistant.json。先用 pat_assistant({action:"open"}) 打开。' };
      }
      const data = section === 'all' ? state : (state[section] ?? null);
      return { ok: true, section, at: state.at, status: state.status, data };
    },
  );

  register(
    'pat_route',
    '按需读本回合的出怪路线：地图 / 回合 / 几条路 / 地面与飞行数量 / 有没有首领。只给事实，不给站位或打法建议。',
    {},
    [],
    async () => {
      const route = readJson(path.join(BUS, 'routes.json'), null);
      if (!route) {
        return { ok: false, note: '还没有路线数据：先开一局，并让陪玩读屏跑起来（overlay.routes=true）。' };
      }
      if (route.available === false) {
        return { ok: false, note: route.note || '路线没认出来', at: route.at, round: route.round };
      }
      const routes = Array.isArray(route.routes) ? route.routes : [];
      const walk = routes.filter((r) => !r.boss && r.motion === 'walk').reduce((s, r) => s + Number(r.count || 0), 0);
      const fly = routes.filter((r) => !r.boss && r.motion === 'fly').reduce((s, r) => s + Number(r.count || 0), 0);
      const bossRoutes = routes.filter((r) => r.boss).length;
      let staleSec = null;
      const atMs = Date.parse(String(route.at || ''));
      if (Number.isFinite(atMs)) staleSec = Math.max(0, Math.round((Date.now() - atMs) / 1000));
      return {
        ok: true,
        at: route.at,
        staleSec,
        mapId: route.mapId,
        round: route.round,
        level: route.level,
        solo: route.solo,
        boss: Boolean(route.boss),
        walk,
        fly,
        bossRoutes,
        routes: routes.map((r) => ({ motion: r.boss ? 'boss' : r.motion, count: Number(r.count || 0) })),
        note: '事实读数，不含站位建议。',
      };
    },
  );

  register(
    'pat_features',
    '功能一览：桌宠、陪玩、助手面板、工具和入口各有哪些能力。只列事实，不主动执行任何功能。',
    {},
    [],
    async () => {
      const state = readCompanion();
      const cfg = readAssistantConfig();
      return {
        ok: true,
        title: '卫戍助手 · 功能一览',
        companion: { on: Boolean(state.on), replyMode: state.replyMode || 'pet', singleReader: assistantSingleReader() },
        assistant: { enabled: Boolean(cfg.enabled), panel: Boolean(cfg.panel), routesOverlay: Boolean((cfg.overlay || {}).routes) },
        sections: FEATURE_SECTIONS,
      };
    },
  );

  register(
    'pat_brief',
    '现场简报：玩家在干什么 / 刚发生 / 现在当前局面；另附一份可选参考样本（不是台词）。默认现算一份，保证是当前这一拍。',
    {
      refresh: { type: 'boolean', description: '是否现算一份，默认 true；false 读上一次的' },
      format: { type: 'string', enum: ['text', 'json'], description: 'text 返回渲染好的简报，json 返回字段，默认 text' },
    },
    [],
    async (args) => {
      const refresh = args.refresh === undefined ? true : Boolean(args.refresh);
      const brief = refresh ? buildBrief() : readJson(BRIEF_JSON, null);
      if (!brief) return { ok: false, note: '还没有简报：读屏没在跑，或者这局还没到值得记的节点。' };
      const md = readBriefMd();
      if (String(args.format || 'text') === 'json') {
        return { ok: true, at: brief.at, kind: brief.kind, wake: brief.wake, brief };
      }
      return {
        ok: true,
        at: brief.at,
        kind: brief.kind,
        wake: brief.wake,
        text: brief.wake ? md : `${md}\n（这一拍没有值得叫醒的节点；可以就这么安静着。）`,
      };
    },
  );

  register(
    'pat_idle',
    '空档闲聊素材：从素材库里取一条没用过的素材（用过的两周内不再给）。返回素材本身，说法由你自己组织。',
    {
      kind: {
        type: 'string',
        description: 'fact（冷知识）/ chat（方舟闲聊）/ joke（冷笑话）/ meme（梗）/ quote（台词，强关联时用）/ any（不限，默认，不含台词）',
      },
    },
    [],
    async (args) => {
      const wanted = String(args.kind || 'any');
      const allowed = ['fact', 'chat', 'joke', 'meme', 'quote', 'any'];
      if (!allowed.includes(wanted)) {
        return { content: '', note: 'kind 只能是 fact / chat / joke / meme / quote / any' };
      }
      const kit = readJson(path.join(DATA, 'chat-kit.json'), null) || { items: [] };
      const usedPath = path.join(BUS, 'chat-kit-used.json');
      const used = readJson(usedPath, {}) || {};
      const today = new Date().toISOString().slice(0, 10);
      const fresh = (kit.items || []).filter((it) => {
        if (wanted === 'any' && it.kind === 'quote') return false; // 台词要强关联，不混进默认抽取
        if (wanted !== 'any' && it.kind !== wanted) return false;
        const last = used[it.id];
        if (!last) return true;
        const days = (Date.now() - new Date(last).getTime()) / 86400000;
        return days > 14;
      });
      if (!fresh.length) return { content: '', note: '素材库里的都用过了（两周内不重复），这次别硬讲' };
      // 类型加权（any）：闲聊 30% / 冷知识 30% / 冷笑话 20% / 梗 20%
    const bucket = (kind) => fresh.filter((it) => it.kind === kind);
    const roll = Math.random();
    const pools = [
      [bucket('chat'), 0.3],
      [bucket('fact'), 0.3],
      [bucket('joke'), 0.2],
      [bucket('meme'), 0.2],
    ];
    let acc = 0;
    let pool = [];
    for (const [candidates, weight] of pools) {
      acc += weight;
      if (roll <= acc && candidates.length) {
        pool = candidates;
        break;
      }
    }
    if (!pool.length) pool = fresh;
    const pick = pool[Math.floor(Math.random() * pool.length)];
      used[pick.id] = today;
      writeJson(usedPath, used);
      // 只给素材本身（事实/笑点），不给现成台词
      const howto = pick.kind === 'quote'
        ? '台词：有语音就念出来，没语音就照常当文字说；念了也要把文字完整发（台词原文 + 后面那句解释/接话）。强关联优先，别安错人；一次一句。'
        : pick.kind === 'chat' && pick.grade === 'B'
          ? '闲聊素材（B 类）：外号、自嘲、强度梗，得自己包一层或当吐槽用；按自己的话讲，不要念出处，不要连续用。'
          : '按自己的话讲，一条就够；不要念出处，不要连续用。';
      const out = {
        id: pick.id,
        kind: pick.kind,
        tag: pick.tag,
        content: pick.text,
        source: pick.source,
        remaining: fresh.length - 1,
        howto,
      };
      if (pick.grade) out.grade = pick.grade;
      return out;
    },
  );



  register(
    'pet_say',
    '让 dsh-pet 那只桌宠说一句指定的话（走它的 broadcast 接口）。这是默认也是唯一的说话通道；台词由你自己写。',
    {
      text: { type: 'string', description: '要说的话，一到两句' },
      seconds: { type: 'number', description: '气泡停留秒数，默认 8' },
      voice: { type: 'boolean', description: '是否同时用艾莲声线念出来（默认否）' },
    },
    ['text'],
    async (args) => {
      const text = String(args.text || '').trim();
      if (!text) throw new Error('text 不能为空');
      // 端口每次重启都会变：优先读桥接写下的 pet-base.txt，其次环境变量
      let base = process.env.DSH_PET_BASE || '';
      if (!base) {
        try {
          base = fs.readFileSync(path.join(BUS, 'pet-base.txt'), 'utf8').trim();
        } catch {
          base = '';
        }
      }
      if (!base) base = 'http://127.0.0.1:50750';
      const url = new URL('/dsh-pet-7340/broadcast', base);
      url.searchParams.set('pet', process.env.DSH_PET_ID || 'main');
      url.searchParams.set('surface', 'desktop');
      let result;
      try {
        const res = await fetch(url, {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ text, duration: Math.max(2000, (Number(args.seconds) || 8) * 1000) }),
          signal: AbortSignal.timeout(8000),
        });
        result = await res.json();
      } catch (error) {
        result = { ok: false, error: String(error?.message || error) };
      }
      let spoke = false;
      const vcfg = cfg.voice || {};
      if (args.voice === true && vcfg.enabled && vcfg.script) {
        try {
          const child = spawn(String(vcfg.pythonExe || 'python'), [String(vcfg.script), text], {
            detached: true, stdio: 'ignore', windowsHide: true,
          });
          child.unref();
          spoke = true;
        } catch {
          spoke = false;
        }
      }
      return { text: JSON.stringify({ ...result, voice: spoke }) };
    },
  );



  register(
    'pat_sing',
    '让她"唱两句"：播放她自己录好的成品片段（《雨爱》）。不现场合成，直接放。',
    {
      song: { type: 'string', description: '歌名关键词，默认 雨爱' },
      start: { type: 'number', description: '从第几秒开始，默认 55' },
      seconds: { type: 'number', description: '放多少秒，默认 20' },
      vocal: { type: 'boolean', description: 'true = 清唱版，默认带伴奏' },
    },
    [],
    async (args) => {
      const result = await singSong(args, cfg);
      return { text: JSON.stringify(result) };
    },
  );

  register(
    'pat_audio',
    '放音频 / 放歌：播放本地音频文件或 http(s) 音频（远程先缓存到本地再放），支持暂停、继续、停止、音量、从第几秒开始、放多少秒后自动停；list / search 可查本地音乐目录。',
    {
      action: {
        type: 'string',
        enum: ['play', 'stop', 'pause', 'resume', 'status', 'list', 'search'],
        description: '默认 play（有 file/query 时）或 status',
      },
      file: { type: 'string', description: '本地音频绝对路径，或 http(s) 音频 URL；远程会先缓存到 audio-cache' },
      query: { type: 'string', description: '按文件名关键词在音乐目录里找；也可作为 list/search 的过滤词' },
      volume: { type: 'number', description: '播放器音量 0~100，默认跟随 audio.volume' },
      start: { type: 'number', description: '从第几秒开始，默认 0' },
      seconds: { type: 'number', description: '放多少秒后自动停；0 / 不传 = 整首' },
      limit: { type: 'number', description: 'list/search 最多返回几条，默认 40' },
    },
    [],
    async (args) => {
      const action = String(args.action || (args.file || args.query ? 'play' : 'status'));
      const limit = Math.max(1, Math.min(100, Number(args.limit) || 40));

      if (action === 'list' || action === 'search') {
        return {
          text: JSON.stringify(listAudio(cfg, String(args.query || args.file || ''), limit)),
        };
      }

      if (action === 'play') {
        let file = String(args.file || '').trim();
        if (!file && args.query) {
          const found = listAudio(cfg, String(args.query), 10);
          if (found.items.length === 1) {
            file = found.items[0].path;
          } else if (found.items.length > 1) {
            return {
              text: JSON.stringify({
                ok: false,
                error: 'multiple',
                hint: '找到多条，先选一条再用 file 播放',
                candidates: found.items,
              }),
            };
          } else {
            return { text: JSON.stringify({ ok: false, error: `找不到音频: ${args.query}` }) };
          }
        }
        if (file && !/^https?:\/\//i.test(file) && !fs.existsSync(file)) {
          const found = listAudio(cfg, file, 10);
          if (found.items.length === 1) {
            file = found.items[0].path;
          } else if (found.items.length > 1) {
            return {
              text: JSON.stringify({
                ok: false,
                error: 'multiple',
                hint: '找到多条，先选一条再用 file 播放',
                candidates: found.items,
              }),
            };
          } else {
            return { text: JSON.stringify({ ok: false, error: `找不到音频: ${file}` }) };
          }
        }
        if (!file) return { text: JSON.stringify({ ok: false, error: 'missing-file' }) };
        const result = await playAudio(
          { file, volume: args.volume, start: args.start, seconds: args.seconds },
          cfg,
        );
        return { text: JSON.stringify(result) };
      }

      if (!['stop', 'pause', 'resume', 'status'].includes(action)) {
        return { text: JSON.stringify({ ok: false, error: `unknown-action: ${action}` }) };
      }
      const result = await audioCommand(action, { volume: args.volume }, cfg, 5000);
      return { text: JSON.stringify(result) };
    },
  );

  register(
    'pat_voice',
    '用艾莲的声线把她要说的话念出来（本地 TTS）。受 config.json 里 voice.reply 开关控制：关着就只说不动嘴。',
    {
      text: { type: 'string', description: '要念的话，一到两句' },
      force: { type: 'boolean', description: 'true = 无视开关强制念' },
    },
    ['text'],
    async (args) => {
      const text = String(args.text || '').trim();
      if (!text) throw new Error('text 不能为空');
      const v = cfg.voice || {};
      const reply = v.reply || {};
      const on = args.force === true ? true : reply.enabled !== false;
      if (!on) return { text: JSON.stringify({ ok: false, reason: 'voice.reply 关着' }) };
      // 太长的句子只念前一段，避免一口气念半分钟
      const spoken = text.length > 120 ? text.slice(0, 120) : text;
      try {
        const child = spawn(String(v.pythonExe || 'python'), [String(v.script), spoken], {
          detached: true,
          stdio: 'ignore',
          windowsHide: true,
        });
        child.unref();
      } catch (error) {
        return { text: JSON.stringify({ ok: false, error: String(error?.message || error) }) };
      }
      try {
        fs.appendFileSync(path.join(DATA, 'voice-say.log'), `${new Date().toISOString()} ${spoken}\n`);
      } catch {
        /* ignore */
      }
      return { text: JSON.stringify({ ok: true, spoke: spoken }) };
    },
  );

  register(
    'pat_voice_mode',
    '打开/关闭"她回话也用语音"。关掉后她只打字不发声。',
    {
      enabled: { type: 'boolean', description: 'true 开、false 关；不传就是查看当前状态' },
    },
    [],
    async (args) => {
      const file = CONFIG;
      let conf = {};
      try {
        conf = JSON.parse(fs.readFileSync(file, 'utf8'));
      } catch {
        conf = {};
      }
      conf.voice = conf.voice || {};
      conf.voice.reply = conf.voice.reply || {};
      if (typeof args.enabled === 'boolean') {
        conf.voice.reply.enabled = args.enabled;
        try {
          fs.writeFileSync(file, JSON.stringify(conf, null, 1));
        } catch (error) {
          return { text: JSON.stringify({ ok: false, error: String(error?.message || error) }) };
        }
      }
      return { text: JSON.stringify({ ok: true, enabled: conf.voice.reply.enabled !== false }) };
    },
  );

  register(
    'pat_rps',
    '猜拳：她和你石头剪刀布。不给 choice 就是"问你要出什么"，给了就出拳并记战绩。战绩存在 bus\\game.json。',
    {
      choice: { type: 'string', description: '你出的：石头 / 剪刀 / 布（不给就先问）' },
      reset: { type: 'boolean', description: 'true = 清空战绩' },
    },
    [],
    async (args) => {
      const GAME = path.join(BUS, 'game.json');
      const stats = readJson(GAME, null) || { wins: 0, losses: 0, draws: 0, streak: 0, history: [] };
      if (args.reset) {
        writeJson(GAME, { wins: 0, losses: 0, draws: 0, streak: 0, history: [] });
        return { text: JSON.stringify({ reset: true }) };
      }
      const raw = String(args.choice || '').trim();
      const alias = { '石头': '石头', '剪刀': '剪刀', '布': '布', 'rock': '石头', 'scissors': '剪刀', 'paper': '布' };
      const yours = alias[raw] || alias[raw.toLowerCase()];
      if (!yours) {
        return { text: JSON.stringify({ ask: true, prompt: '石头、剪刀、布，你出哪个？', score: { wins: stats.wins, losses: stats.losses, draws: stats.draws } }) };
      }
      const hands = ['石头', '剪刀', '布'];
      const mine = hands[Math.floor(Math.random() * 3)];
      const beats = { '石头': '剪刀', '剪刀': '布', '布': '石头' };
      let result;
      if (mine === yours) result = 'draw';
      else if (beats[yours] === mine) result = 'win';   // 你赢她
      else result = 'lose';                              // 她赢你

      if (result === 'win') { stats.wins += 1; stats.streak = Math.max(0, stats.streak) + 1; }
      else if (result === 'lose') { stats.losses += 1; stats.streak = Math.min(0, stats.streak) - 1; }
      else { stats.draws += 1; stats.streak = 0; }
      stats.history = (stats.history || []).concat([{ at: Date.now(), yours, mine, result }]).slice(-50);
      writeJson(GAME, stats);
      return {
        text: JSON.stringify(
          { yours, mine, result, streak: stats.streak, score: { wins: stats.wins, losses: stats.losses, draws: stats.draws } },
          null,
          1,
        ),
      };
    },
  );

  register(
    'pat_panel',
    '更新桌宠展开面板（点她时显示）。只写「在打什么 / 成型方向 / 关键干员 / 思路」，不写数值。',
    {
      mode: { type: 'string' },
      turn: { type: 'string' },
      main: { type: 'string' },
      subs: { type: 'string' },
      target: { type: 'string' },
      thought: { type: 'string' },
      note: { type: 'string' },
      cards: { type: 'array', items: { type: 'string' } },
      guideFaction: { type: 'string', description: '阵营名（如 卡西米尔）；给了就把该阵营那份攻略原文带上面板' },
      guide: { type: 'string', description: '直接给攻略正文（可选，优先于 guideFaction）' },
    },
    [],
    async (args) => {
      const panel = {
        mode: args.mode || '本人对局',
        turn: args.turn || '',
        main: args.main || '',
        subs: args.subs || '',
        target: args.target || '',
        thought: args.thought || '',
        cards: Array.isArray(args.cards) ? args.cards.slice(0, 4) : [],
      };
      if (args.note) panel.note = String(args.note);

      // 攻略原文：给了 guide 就用它，否则按阵营去 strategy 目录挑字数最多的那篇
      let guideText = '';
      if (args.guide) {
        guideText = String(args.guide);
      } else if (args.guideFaction) {
        try {
          const ST = path.join(DATA, 'strategy');
          const idx = JSON.parse(fs.readFileSync(path.join(ST, '_index.json'), 'utf8'));
          const rows = idx.filter((r) => r.faction === String(args.guideFaction));
          if (rows.length) {
            const best = rows.sort((a, b) => (b.words || 0) - (a.words || 0))[0];
            guideText = fs.readFileSync(path.join(ST, best.file), 'utf8');
          }
        } catch {
          guideText = '';
        }
      }
      if (guideText) panel.guide = guideText.slice(0, 6000);
      panel.guideFaction = args.guideFaction || '';

      writeJson(path.join(BUS, 'state.json'), panel);
      return { panel: { ...panel, guide: panel.guide ? panel.guide.length + ' 字' : undefined } };
    },
  );

  register(
    'pat_pet',
    '启动或停止桌宠窗口。',
    { action: { type: 'string', enum: ['start', 'stop', 'status'] } },
    ['action'],
    async (args) => {
      if (args.action === 'start') return startProcess('pet', cfg.pet.pythonExe, ['-u', cfg.pet.script], 'pet', cfg.pet.script);
      if (args.action === 'stop') return stopProcess('pet');
      return { running: alive('pet') };
    },
  );

  register(
    'pat_reader',
    '启动或停止读屏进程（截屏识别，把事实写进 bus）。',
    { action: { type: 'string', enum: ['start', 'stop', 'status'] } },
    ['action'],
    async (args) => {
      if (args.action === 'start') {
        return startProcess('reader', cfg.reader.pythonExe, ['-u', cfg.reader.script, String(cfg.reader.intervalSec)], 'reader', cfg.reader.script);
      }
      if (args.action === 'stop') return stopProcess('reader');
      return { running: alive('reader') };
    },
  );

  register(
    'pat_wake',
    '查看/设置唤醒：tier=quiet/normal/chatty/max 决定多密（默认 normal≈5 分钟一条）；minGapSec 覆盖档位默认间隔。',
    {
      tier: { type: 'string', enum: ['quiet', 'normal', 'chatty', 'max'] },
      mode: { type: 'string', enum: ['critical', 'turn', 'swing'] },
      swingThreshold: { type: 'number' },
      minGapSec: { type: 'number' },
    },
    [],
    async (args) => {
      const next = loadConfig();
      let touched = false;
      if (args.tier) {
        next.wake.tier = args.tier;
        // 换档位时把间隔也切到该档默认值，用户还能再用 minGapSec 覆盖
        const TIER_GAP = { quiet: 600, normal: 300, chatty: 120, max: 30 };
        next.wake.minGapSec = TIER_GAP[args.tier] || next.wake.minGapSec;
        touched = true;
      }
      if (args.mode) {
        next.wake.mode = args.mode;
        touched = true;
      }
      if (Number(args.swingThreshold) > 0) {
        next.wake.swingThreshold = Number(args.swingThreshold);
        touched = true;
      }
      if (Number(args.minGapSec) > 0) {
        next.wake.minGapSec = Number(args.minGapSec);
        touched = true;
      }
      if (touched) saveConfig(next);
      cfg.wake = next.wake;
      return { wake: next.wake, sessionBound: Boolean(sessionId) };
    },
  );

  // ---- 现场简报（brief）：玩家在干什么 / 刚才 / 一份样本 ----
  const BRIEF_JSON = path.join(BUS, 'brief.json');
  const BRIEF_MD = path.join(BUS, 'brief.md');
  const briefPaths = () => {
    const b = cfg.brief || {};
    return {
      pythonExe: String(b.pythonExe || (cfg.reader || {}).pythonExe || 'python'),
      script: String(b.script || path.join(DATA, 'brief.py')),
    };
  };
  const buildBrief = (timeout = 8000) => {
    const p = briefPaths();
    try {
      execFileSync(p.pythonExe, [p.script, '--once'], { timeout, windowsHide: true, stdio: 'ignore' });
    } catch {
      /* 简报挂了也不能带崩唤醒；读上一次的就好 */
    }
    return readJson(BRIEF_JSON, null);
  };
  const readBriefMd = () => {
    try {
      return fs.readFileSync(BRIEF_MD, 'utf8').replace(/\r\n/g, '\n').trim();
    } catch {
      return '';
    }
  };
  const briefSampleBlock = (brief) => {
    const s = brief && brief.replySample;
    if (!s || !s.text) return [];
    return [
      '',
      '【陪玩参考 · 不是台词】',
      `  “${s.text}”`,
      '',
      '  （只是参考，不是台词；要不要说、怎么说，按你原本的设定。）',
    ];
  };

  // ---- 事件 → 唤醒 ----
  const ticker = setInterval(async () => {
    try {
      const events = readJson(path.join(BUS, 'events.json'), []) || [];
      const alert = readJson(path.join(BUS, 'enemy-alert.json'), null);
      const alertAt = Number(alert && alert.atMs) || 0;
      const alertFresh = alertAt > watermark
        ? { at: alertAt, type: 'enemy-alert', data: { names: alert.names, categories: alert.categories, all: alert.all } }
        : null;
      if (!events.length && !alertFresh) return;
      const comp = readCompanion();
      if (!comp.on) return;
      if (!watermark) {
        watermark = Math.max(Number(events[events.length - 1] && events[events.length - 1].at) || 0, alertAt);
        return;
      }
      const fresh = events.filter((e) => Number(e.at) > watermark);
      if (alertFresh) fresh.push(alertFresh);
      if (!fresh.length) return;
      // 水位要同时盖住事件和提醒：只按 events 推水位时，enemy-alert 会比事件新，
      // 下一 tick 又被当成“新情况”重新处理（靠 wake-keys 才没重复叫）。
      const eventsTailAt = Number(events.length ? events[events.length - 1].at : 0) || 0;
      const tailAt = Math.max(eventsTailAt, alertAt);

      const mode = cfg.wake.mode;
      // 档位决定"哪些事值得叫醒"，节流由 minGapSec 管
      const TIERS = {
        quiet: ['game-over', 'game-start', 'perfect', 'hp-low'],
        normal: ['game-over', 'game-start', 'perfect', 'hp-low', 'loss', 'round', 'settle', 'boss', 'coop', 'dead', 'covenant', 'enemy-alert'],
        chatty: ['game-over', 'game-start', 'perfect', 'hp-low', 'loss', 'round', 'settle', 'boss', 'coop', 'dead', 'covenant', 'turn', 'view-self', 'enemy-alert'],
        max: ['game-over', 'game-start', 'perfect', 'hp-low', 'loss', 'round', 'settle', 'boss', 'coop', 'dead', 'covenant', 'turn', 'view-self', 'enemy-alert'],
      };
      const TIER_GAP = { quiet: 600, normal: 300, chatty: 120, max: 30 };
      const tierName = TIERS[cfg.wake.tier] ? cfg.wake.tier : 'normal';
      const gapBase = Number(cfg.wake.minGapSec) > 0 ? Number(cfg.wake.minGapSec) : (TIER_GAP[tierName] || 300);
      const gap = Math.max(5, gapBase) * 1000;
      watermark = Math.max(watermark, readWm()); // 以磁盘为准，防多实例重复叫
      lastWakeAt = Math.max(lastWakeAt, readLastWake()); // 上次唤醒时间也以磁盘为准
      const now = Date.now();
      lastWakeAt = Math.max(lastWakeAt, readLastWake());
      if (now - lastWakeAt < Math.max(10_000, gap)) {
        // 冷却里只推事件水位，提醒留着——等 gap 过了还能补一句
        watermark = eventsTailAt || watermark;
        writeWm(watermark);
        return;
      }
      // 先抢占：马上把这次唤醒时间写盘，别让另一个 ticker 同时通过检查
      try {
        writeJson(LAST_WAKE, { at: now });
      } catch {
        /* ignore */
      }
      lastWakeAt = now;

      const swingMin = Number(cfg.wake.swingThreshold) || 15;
      const allowed = new Set(TIERS[tierName]);
      const relevant = fresh.filter((e) => {
        if (e.type === 'manual') return true;
        if (allowed.has(e.type)) return true;
        // 兼容老行为：mode=turn/swing 时把 round/turn 也算上
        if (e.type === 'round' || e.type === 'turn') return mode === 'turn' || mode === 'swing';
        return false;
      });
      if (!relevant.length) {
        watermark = tailAt || watermark;
        writeWm(watermark);
        return;
      }

      const key = relevant.map((e) => `${e.type}:${JSON.stringify(e.data || {})}:${e.at}`).join('|');
      const seenKeys = (() => {
        try {
          return JSON.parse(fs.readFileSync(path.join(BUS, 'wake-keys.json'), 'utf8'));
        } catch {
          return [];
        }
      })();
      if (seenKeys.includes(key)) {
        watermark = tailAt || watermark;
        writeWm(watermark);
        return;
      }
      seenKeys.push(key);
      try {
        writeJson(path.join(BUS, 'wake-keys.json'), seenKeys.slice(-50));
      } catch {
        /* ignore */
      }

      // 现场简报：软事件（round / turn / covenant / rest）只在简报认为"值得说"时才叫醒
      const brief = buildBrief();
      const briefAge = brief && brief.at ? (Date.now() - new Date(brief.at).getTime()) / 1000 : 1e9;
      const softTypes = new Set(['round', 'turn', 'covenant', 'rest']);
      const newestType = String(relevant[relevant.length - 1].type || '').replace(/_/g, '-');
      if (brief && brief.wake === false && softTypes.has(newestType)) {
        watermark = tailAt || watermark;
        writeWm(watermark);
        return;
      }

      const snap = readJson(path.join(BUS, 'snapshot.json'), {}) || {};
      const roundNow = Number(snap.turn) || 0;
      // 羁绊口径：前 3 回合不看；第 4 回合起只认 >10×回合数
      const covVisible = (level) => roundNow >= 4 && Number(level) > roundNow * 10;
      const lines = relevant
        .filter((e) => {
          if (e.type !== 'covenant') return true;
          const bonds = Array.isArray((e.data || {}).bonds) ? e.data.bonds : [];
          return bonds.some((p) => covVisible(Array.isArray(p) ? p[1] : 0));
        })
        .map((e) => `- ${describeEvent(e)}`)
        .join('\n');
      // 简报要跟这次的事件对得上（seq 命中），才拿它当正文；否则退回事件列表
      const relevantSeqs = new Set(
        relevant.map((e) => Number((e.data || {}).seq)).filter((n) => Number.isFinite(n) && n > 0),
      );
      const briefMatches = Boolean(brief && brief.seq && relevantSeqs.has(Number(brief.seq)));
      const briefText = brief && brief.wake && briefMatches && briefAge <= 180 ? readBriefMd() : '';
      // 局面背景只留“敌方领袖”这一条硬事实；核心盟约清单与层数不自动塞给陪玩，
      // 否则它会把面板数据逐项播报。需要细节时用 pat_look / pat_assistant_panel 主动查。
      const bg = [];
      const setup = snap.setup;
      if (!briefText && setup && setup.boss) {
        bg.push(`本局敌方领袖：${setup.boss}`);
      }
      const text = [
        '【陪玩】桌宠那边有新情况，先看再决定说不说：',
        briefText || lines,
        ...(bg.length ? ['', '（顺带，现在局面：', ...bg.map((b) => `- ${b}`), '）'] : []),
        ...(briefText ? [] : briefSampleBlock(brief)),
        '',
        briefText
          ? '上面是"看见了什么"的事实，外加一份样本。样本仅供参考、不要原样发出去；要不要说、怎么说，全由你自己决定。'
          : '上面只是"看见了什么"的事实，没有替你写好的台词。要不要说、怎么说，全由你自己决定：',
        '  直接在聊天里回我一句（一到两句，你自己的语气），我会把你的话转到桌宠气泡；不要调用 pet_say，避免重复。不想说就什么都不做。',
        '需要更多局面可以调 pat_look（有 snapshot / 最近事件 / 截图），要现在这一拍的简报可以调 pat_brief。',
        '不要复述事件列表，不要逐项播报数值，不要遥控；要不要接、怎么接，按你原本的方式。',
      ].join('\n');
      const petText = [
        '【陪玩】桌宠这边有新情况，先看再决定说不说：',
        briefText || lines,
        ...(bg.length ? ['', ...bg.map((b) => `- ${b}`)] : []),
        '',
        '按你原本的方式接一句；不想说就什么都不做。',
      ].join('\n');

      let result;
      if (comp.replyMode === 'pet') {
        const r = await petChat(petText);
        result = { ok: r?.ok === true, mode: 'pet', reason: r?.reason || r?.error || null };
      } else {
        const sid = comp.sessionId || (await resolveCompanionSession());
        if (!sid) {
          result = { ok: false, mode: 'dsh', reason: 'no-session' };
        } else {
          result = { ...(await wakeSession(ctx, sid, text)), mode: 'dsh', sid };
          if (result.ok && Number.isSafeInteger(result.cursor)) {
            void forwardCompanionReply(sid, result.cursor, 'event');
          }
        }
      }
      watermark = Number(events[events.length - 1].at) || watermark;
      writeWm(watermark);
      if (result.ok) {
        lastWakeAt = now;
        try {
          writeJson(LAST_WAKE, { at: now });
        } catch {
          /* ignore */
        }
      }
      try {
        fs.appendFileSync(path.join(DATA, 'wake.log'), `${new Date().toISOString()} ${JSON.stringify(result)} ${lines}\n`, 'utf8');
      } catch {
        /* ignore */
      }
    } catch {
      /* 钟自己出错不带崩宿主 */
    }
  }, 3000);
  ticker.unref?.();
  disposers.push(() => clearInterval(ticker));




  const ctxRef = ctx;

  // ---------- 语音输入：把 bus/voice-inbox.jsonl 里的识别结果注入会话 ----------
  const VOICE_INBOX = path.join(BUS, 'voice-inbox.jsonl');
  const VOICE_CURSOR = path.join(BUS, 'voice-cursor.json');
  const VOICE_TARGET = path.join(BUS, 'voice-target.json');

  function readVoiceTarget() {
    return readJson(VOICE_TARGET, null) || {};
  }

  async function voiceTicker(ctx) {
    let text = '';
    try {
      if (!fs.existsSync(VOICE_INBOX)) return;
      // 按"字节"读、按"字节"记光标：中文一行几十字节，
      // 拿字符下标去切字节数会漂，结果永远以为没新内容。
      const buf = fs.readFileSync(VOICE_INBOX);
      const cursor = readJson(VOICE_CURSOR, {}) || {};
      const offset = Math.min(Number(cursor.offset || 0), buf.length);
      if (buf.length <= offset) return;
      const tail = buf.subarray(offset).toString('utf8');
      const lines = tail.split('\n');
      const complete = lines.slice(0, -1);
      const consumed = offset + Buffer.byteLength(complete.join('\n') + (complete.length ? '\n' : ''), 'utf8');
      writeJson(VOICE_CURSOR, { offset: consumed });
      const items = complete
        .map((l) => {
          try {
            return JSON.parse(l);
          } catch {
            return null;
          }
        })
        .filter(Boolean);
      const says = items.map((it) => String(it.text || '').trim()).filter((t2) => t2 !== '');
      if (!says.length) return;
      text = says[says.length - 1];
    } catch (error) {
      fs.appendFileSync(path.join(DATA, 'voice.log'), `${new Date().toISOString()} 读 inbox 失败: ${error}\n`);
      return;
    }

    const target = readVoiceTarget();
    const sessionId = String(target.sessionId || '').trim();
    const notes = [];
    if (!sessionId) notes.push('没配 voice-target');
    try {
      const controller = ctx.get('sessionController');
      if (!controller || typeof controller.resolveAgent !== 'function') notes.push('没有 sessionController');
      const resolved = controller ? await controller.resolveAgent(sessionId) : null;
      const agent = resolved && resolved.agent ? resolved.agent : resolved;
      try {
        fs.appendFileSync(path.join(DATA, 'voice.log'), `${new Date().toISOString()} 调试 resolved=${JSON.stringify({keys: Object.keys(resolved || {}), type: typeof resolved, hasFollowup: typeof (agent && agent.followup), innerType: typeof (resolved && resolved.agent)})}\n`);
      } catch {}
      if (!agent) notes.push('拿不到 agent');
      if (notes.length === 0) {
        agent.followup({
          id: `voice-${Date.now()}`,
          role: 'user',
          content: [{ type: 'text', text }],
          source: { kind: 'dsh-pat-voice' },
        });
        try {
          await ctx.get('sessions')?.flush?.(agent.session);
        } catch {
          /* ignore */
        }
        notes.push('ok');
      }
    } catch (error) {
      notes.push(`异常: ${error && error.message ? error.message : error}`);
    }
    try {
      fs.appendFileSync(path.join(DATA, 'voice.log'), `${new Date().toISOString()} 注入[${notes.join('/')}] ${text}\n`);
    } catch {
      /* ignore */
    }
  }


  // ---------- 血量见底 → 从头放《雨爱》（一局一次） ----------
  const BLOOD_STATE = path.join(BUS, 'blood-watch.json');
  const BLOOD_THRESHOLD = 10;

  async function bloodTicker() {
    const comp = readCompanion();
    if (!comp.on) return;
    const lean = readJson(path.join(BUS, 'lean.json'), null);
    if (!lean) return;
    const lives = (lean.lives || [])
      .map((v) => Number(v))
      .filter((v) => Number.isFinite(v) && v > 0);
    if (!lives.length) return;

    const lowest = Math.min(...lives);
    const watch = readJson(BLOOD_STATE, {}) || {};
    const wasAbove = Number(watch.lowest || 99) > BLOOD_THRESHOLD;

    if (lowest <= BLOOD_THRESHOLD && wasAbove) {
      writeJson(BLOOD_STATE, { lowest, at: Date.now() });
      try {
        fs.appendFileSync(
          path.join(DATA, 'sing.log'),
          `${new Date().toISOString()} blood<=${BLOOD_THRESHOLD} turn=${lean.turn} lowest=${lowest}\n`,
        );
      } catch {
        /* ignore */
      }
      await petSay('血快见底了，那唱一首吧。', 6);
      await singSong({ start: 0, seconds: 0 }, cfg);
      return;
    }

    writeJson(BLOOD_STATE, { lowest, at: Date.now() });
  }

  // ---------- 空档闲聊：休息阶段 + 20 秒没动 → 讲一条素材（零模型成本） ----------
  const REST_TALK = path.join(BUS, 'rest-talk.json');
  const KIT = path.join(DATA, 'chat-kit.json');
  const KIT_USED = path.join(BUS, 'chat-kit-used.json');
  let restPhaseKey = '';
  let restPhaseSpoken = false;

  function pickMaterial() {
    const kit = readJson(KIT, null) || { items: [] };
    const used = readJson(KIT_USED, {}) || {};
    const today = new Date().toISOString().slice(0, 10);
    const fresh = (kit.items || []).filter((it) => {
      if (it.kind === 'quote') return false; // 台词要强关联，不在空档自动乱念
      const last = used[it.id];
      if (!last) return true;
      return (Date.now() - new Date(last).getTime()) / 86400000 > 14;
    });
    if (!fresh.length) return null;
    const pick = fresh[Math.floor(Math.random() * fresh.length)];
    used[pick.id] = today;
    writeJson(KIT_USED, used);
    return pick;
  }

  async function restTicker() {
    const comp = readCompanion();
    if (!comp.on) {
      restPhaseSpoken = false;
      restPhaseKey = '';
      return;
    }
    const lean = readJson(path.join(BUS, 'lean.json'), null);
    if (!lean) return;
    if (!lean.rest) {
      restPhaseSpoken = false;
      restPhaseKey = '';
      return;
    }
    if (!Number(lean.turn)) return;
    // 同一个休息阶段只讲一次：回合号变了才重置。lean.at 每 6 秒刷新一次，
    // 之前用“回合号 + at/60000”会让 key 每分钟变一次，休息久了就会重复讲。
    const key = String(lean.turn || 0);
    if (key !== restPhaseKey) {
      restPhaseKey = key;
      restPhaseSpoken = false;
    }
    if (restPhaseSpoken) return;
    if (Number(lean.idleSec || 0) < 20) return;
    const last = readJson(REST_TALK, {}) || {};
    if (Date.now() - Number(last.at || 0) < 90_000) return; // 两次之间至少 90 秒
    const material = pickMaterial();
    if (!material) return;
    let materialText = material.kind === 'fact'
      ? `冷知识：${material.text}`
      : material.kind === 'chat'
        ? `闲聊素材：${material.text}`
        : material.text;
    if (material.kind === 'chat' && material.grade === 'B') {
      materialText += '\n（用法：外号、自嘲、强度梗，得自己包一层或当吐槽用，别当冷知识念。）';
    }
    // 插件只给素材，不替桌宠说最终台词。
    const prompt = [
      '【陪玩·空档素材】',
      '这是素材，不是台词：',
      materialText,
      '',
      '想接就按你原本的方式接一句；不想说就安静。',
    ].join('\n');
    let result;
    if (comp.replyMode === 'pet') {
      const r = await petChat(prompt);
      result = { ok: r?.ok === true, mode: 'pet', reason: r?.reason || r?.error || null };
    } else {
      const sid = comp.sessionId || (await resolveCompanionSession());
      if (!sid) return;
      result = { ...(await wakeSession(ctx, sid, prompt)), mode: 'dsh', sid };
      if (result.ok && Number.isSafeInteger(result.cursor)) {
        void forwardCompanionReply(sid, result.cursor, 'rest');
      }
    }
    restPhaseSpoken = true;
    writeJson(REST_TALK, { at: Date.now(), id: material.id, text: materialText, ok: result.ok });
    try {
      fs.appendFileSync(
        path.join(DATA, 'rest-talk.log'),
        `${new Date().toISOString()} ${JSON.stringify({ id: material.id, ...result })} ${materialText}\n`,
      );
    } catch {
      /* ignore */
    }
  }

  // ---------- 卫戍协议开关（挂到 dsh-pet 的右键菜单上） ----------
  const MENU_OWNER = 'pat-companion';
  const ASSIST_MENU_OWNER = 'pat-assistant';
  const ASSIST_MENU_LABEL = '🧭 助手面板';
  const CLOSE_NAMES = ['鱼要下班', '收工摸鱼', '协议终止'];
  const OPEN_LABEL = '卫戍协议启动';
  const FEATURE_LABEL = '🧩 功能一览';
  const FEATURE_SECTIONS = [
    {
      name: '桌宠',
      items: ['左键互动 / 摸头', '右键菜单：卫戍协议启动、回复方式、艾莲语音', '艾莲语音（GPT-SoVITS）', '回复模式：桌宠 / DSH 会话', '放音频 / 放歌：pat_audio'],
    },
    {
      name: '陪玩',
      items: ['读屏：回合、阶段、血量、盟约、资金', '事件提醒：开打 / 休整 / 结算 / 掉血', '敌人分类提醒：首领 / 高强报名字，飞行 / 远程报类别', '路线覆盖层：休整 / 机变 / 开局显示，战斗收起；飞行按实际出怪路线分色标注怪种（可配全部 / 主路 / 关闭）', '现场简报：pat_brief'],
    },
    {
      name: '助手面板',
      items: ['本局 / 阵容 / 图鉴 / 历史 / 设置 / 功能', '只读：不截屏、不 OCR、不调模型', '127.0.0.1:8765，默认浏览器打开'],
    },
    {
      name: '工具',
      items: ['pat_manual / pat_context / pat_screen', 'pat_audio / pat_sing / pat_voice', 'pat_assistant / pat_assistant_panel', 'pat_route / pat_brief', 'pat_features'],
    },
    {
      name: '入口',
      items: ['右键「卫戍协议启动」= 读屏 + 路线覆盖层', '右键「🧩 功能一览」= 打开面板「功能」页', '面板「功能」页 = 同一份清单'],
    },
  ];
  const COMPANION_STATE = path.join(BUS, 'companion.json');
  const MODE_DSH_LABEL = '回复：DSH 会话';
  const MODE_DSH_ACTIVE = '✅ 回复：DSH 会话';
  const MODE_PET_LABEL = '回复：桌宠';
  const MODE_PET_ACTIVE = '✅ 回复：桌宠';
  const SESSION_BACK_LABEL = '↩ 返回';
  const SESSION_EMPTY_LABEL = '（没有可用会话）';
  const SESSION_PREFIX = 'DSH：';
  let menuMode = 'main'; // main = 开关 + 回复方式；sessions = DSH 会话选择
  let sessionChoices = []; // { label, sessionId, title }

  let petBaseCache = process.env.DSH_PET_BASE ? String(process.env.DSH_PET_BASE).replace(/\/$/, '') : '';
  let menuLoopAlive = true;

  function hostPetBase() {
    try {
      const web = serviceOf(ctx, 'webServer');
      const port = web && web.port;
      if (!port) return '';
      const origin = typeof web.getOrigin === 'function' ? web.getOrigin() : `http://127.0.0.1:${port}`;
      return String(origin || '').replace(/\/$/, '');
    } catch {
      return '';
    }
  }

  async function petBase() {
    // dsh-pet 和本插件在同一个 DSH 进程里，直接问宿主的 webServer 端口，
    // 不依赖会过期的 pet-base.txt。
    const own = hostPetBase();
    if (own) {
      petBaseCache = own;
      return own;
    }
    if (petBaseCache) return petBaseCache;
    try {
      petBaseCache = fs.readFileSync(path.join(BUS, 'pet-base.txt'), 'utf8').trim().replace(/\/$/, '');
    } catch {
      /* 没有桥接文件 */
    }
    return petBaseCache;
  }

  function readCompanion() {
    let raw = {};
    try {
      raw = JSON.parse(fs.readFileSync(COMPANION_STATE, 'utf8')) || {};
    } catch {
      raw = {};
    }
    const replyMode = raw.replyMode === 'pet' ? 'pet' : 'dsh';
    const sessionId = typeof raw.sessionId === 'string' && raw.sessionId.trim() ? raw.sessionId.trim() : null;
    return {
      on: false,
      closeLabel: null,
      readerPid: null,
      since: 0,
      ...raw,
      on: raw.on === true,
      replyMode,
      sessionId,
    };
  }

  function writeCompanion(value) {
    try {
      fs.writeFileSync(COMPANION_STATE, JSON.stringify(value, null, 1));
    } catch {
      /* ignore */
    }
  }

  async function petPost(pathname, body, timeoutMs = 8000) {
    const base = await petBase();
    if (!base) return { ok: false, error: 'dsh-pet 不在' };
    try {
      const res = await fetch(base + '/dsh-pet-7340' + pathname, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body ?? {}),
        signal: AbortSignal.timeout(Math.max(1000, Number(timeoutMs) || 8000)),
      });
      return await res.json();
    } catch (error) {
      petBaseCache = ''; // 端口变了，下次重新找
      return { ok: false, error: String(error?.message || error) };
    }
  }

  async function petSay(text, seconds = 9) {
    return petPost('/broadcast?pet=main&surface=desktop', { text, duration: seconds * 1000 });
  }

  /**
   * 让桌宠自己的对话 LLM 生成一句（走 dsh-pet 的 POST /chat）。
   * 会用她自己的记忆和人设，也会把这一轮写进桌宠的「对话」窗口。
   */
  async function petChat(text, timeoutMs = 60000) {
    return petPost('/chat?pet=main&surface=desktop', { text }, timeoutMs);
  }

  // ---------- 艾莲 TTS（GPT-SoVITS） ----------
  // dsh-pet 的语音卡只认注册进来的 VoiceProvider；这里把本机 GPT-SoVITS v4
  // 艾莲声线包装成 provider `ellen-gsv`，对外音色就是 `ellen-gsv/default`。
  // 用独立 id 是为了 HMR 重载时不被旧的 `ellen`（RVC）占位卡住；
  // 不修改 dsh-pet 源码，也不修改 GPT-SoVITS 源码；4060 8GB 走 GPU + STFT-CPU 补丁。
  const ELLEN_PROVIDER_ID = 'ellen-gsv';
  let ellenProc = null;
  let ellenStartPromise = null;
  let ellenVoiceReady = false;
  let ellenVoiceWarming = false;
  let ellenWarm = false;
  let ellenProviderInstalled = false;
  let ellenProviderDisposer = null;
  // HMR 会在同进程里重新执行本模块；把 provider 定义挂在 process 上，
  // 新实例直接改旧对象，不再重复 register（register 对同一个 id 是拒绝覆盖的）。
  const ellenSharedKey = Symbol.for('dsh-pat.ellen-voice-provider');
  const ellenShared = globalThis[ellenSharedKey] || { provider: null, dispose: null };
  globalThis[ellenSharedKey] = ellenShared;

  function ellenConfig() {
    return { ...DEFAULT_CONFIG.voice.ellen, ...(cfg.voice?.ellen || {}) };
  }

  function ellenLog(message) {
    try {
      fs.appendFileSync(path.join(DATA, 'voice.log'), `${new Date().toISOString()} ellen ${message}\n`, 'utf8');
    } catch {
      /* ignore */
    }
  }

  function ellenBase() {
    const ec = ellenConfig();
    return `http://${ec.host}:${ec.port}`;
  }

  /** GPT-SoVITS 的 uvicorn 在模型加载完后才开始监听；/docs 能开就说明模型已就绪。 */
  async function ellenPortOpen(timeoutMs = 1200) {
    try {
      const res = await fetch(`${ellenBase()}/docs`, { signal: AbortSignal.timeout(timeoutMs) });
      return res.ok;
    } catch {
      return false;
    }
  }

  function startEllenServer() {
    if (ellenProc && ellenProc.exitCode === null && !ellenProc.killed) return;
    // HMR 换实例后本模块的 ellenProc 会丢；靠 process 上记的 pid 复用老服务，
    // 否则每次重载都会再起一个 12 线程的语音服务，两个抢核会把合成拖到超时。
    const prior = Number(ellenShared.serverPid) || 0;
    if (prior) {
      try {
        process.kill(prior, 0);
        ellenLog(`gpt-sovits server reuse pid=${prior}`);
        return;
      } catch {
        ellenShared.serverPid = 0;
      }
    }
    const ec = ellenConfig();
    if (!fs.existsSync(ec.pythonExe)) throw new Error(`找不到 GPT-SoVITS Python: ${ec.pythonExe}`);
    if (!fs.existsSync(ec.script)) throw new Error(`找不到艾莲语音服务: ${ec.script}`);
    if (!fs.existsSync(ec.config)) throw new Error(`找不到 GPT-SoVITS 配置: ${ec.config}`);
    if (!fs.existsSync(ec.refAudio)) throw new Error(`找不到艾莲参考音频: ${ec.refAudio}`);
    const outFd = fs.openSync(path.join(DATA, 'ellen-gsv.out.log'), 'a');
    const errFd = fs.openSync(path.join(DATA, 'ellen-gsv.err.log'), 'a');
    try {
      const child = spawn(ec.pythonExe, ['-u', ec.script], {
        cwd: ec.root,
        windowsHide: true,
        stdio: ['ignore', outFd, errFd],
        env: {
          ...process.env,
          // 4060 8GB 跑 v4 会在 GPU 的 torch.stft 处硬崩；启动器把 STFT 挪到 CPU 后稳定。
          CUDA_VISIBLE_DEVICES: '-1',
          OMP_NUM_THREADS: '12',
          MKL_NUM_THREADS: '12',
          PYTHONIOENCODING: 'utf-8',
        },
      });
      ellenProc = child;
      ellenShared.serverPid = child.pid;
      ellenLog(`gpt-sovits server spawn pid=${child.pid} port=${ec.port}`);
      child.on('error', (error) => {
        ellenLog(`gpt-sovits server error ${String(error?.message || error)}`);
        if (ellenProc === child) ellenProc = null;
        if (ellenShared.serverPid === child.pid) ellenShared.serverPid = 0;
        ellenVoiceReady = false;
        ellenWarm = false;
      });
      child.on('exit', (code, signal) => {
        ellenLog(`gpt-sovits server exit code=${code} signal=${signal || ''}`);
        if (ellenProc === child) ellenProc = null;
        if (ellenShared.serverPid === child.pid) ellenShared.serverPid = 0;
        ellenVoiceReady = false;
        ellenWarm = false;
      });
      child.unref?.();
    } finally {
      fs.closeSync(outFd);
      fs.closeSync(errFd);
    }
  }

  async function waitEllenReady(timeoutMs) {
    const deadline = Date.now() + Math.max(10000, Number(timeoutMs) || 180000);
    while (Date.now() < deadline) {
      if (await ellenPortOpen(1500)) return true;
      if (!ellenProc) throw new Error('艾莲 GPT-SoVITS 进程已退出，查看 ellen-gsv.err.log');
      await new Promise((resolve) => setTimeout(resolve, 2000));
    }
    throw new Error('艾莲 GPT-SoVITS 启动超时');
  }

  /** 冷启动一次，后续复用同一个 9880 服务。 */
  function kickEllenStart() {
    if (ellenStartPromise) return ellenStartPromise;
    ellenVoiceWarming = true;
    ellenStartPromise = (async () => {
      if (await ellenPortOpen(1500)) {
        ellenVoiceReady = true;
        return true;
      }
      startEllenServer();
      await waitEllenReady(ellenConfig().startTimeoutMs);
      ellenVoiceReady = true;
      ellenLog('gpt-sovits server ready');
      return true;
    })()
      .catch((error) => {
        ellenLog(`gpt-sovits start failed ${String(error?.message || error)}`);
        throw error;
      })
      .finally(() => {
        ellenVoiceWarming = false;
        ellenStartPromise = null;
        registerCurrentMenu().catch(() => {});
      });
    registerCurrentMenu().catch(() => {});
    return ellenStartPromise;
  }

  async function ensureEllenServer() {
    if (await ellenPortOpen(1000)) {
      ellenVoiceReady = true;
      return true;
    }
    await kickEllenStart();
    return true;
  }

  /** dsh-pet 传的是 `+10%` / `-10%`；GPT-SoVITS 用 speed_factor。 */
  function ellenRateToSpeed(rate) {
    const match = /^([+-]?\d+(?:\.\d+)?)%$/.exec(String(rate || '').trim());
    if (!match) return 1;
    const percent = Number(match[1]);
    if (!Number.isFinite(percent)) return 1;
    return Math.max(0.7, Math.min(1.3, 1 + percent / 100));
  }

  /**
   * dsh-pet 客户端 30 秒就放弃，所以只念第一句、且不超过 18 字：
   * 宁可少念半句，也不能整条没声音。GPU 下 15 字 32 步约 6~10 秒。
   */
  function ellenClip(text) {
    const raw = String(text || '').replace(/\s+/g, ' ').trim();
    if (raw.length <= 12) return raw;
    const head = raw.slice(0, 15);
    const cut = head.search(/[。！？!?；;，,、…]/);
    if (cut >= 3) return head.slice(0, cut + 1);
    return `${raw.slice(0, 11)}…`;
  }

  /** 32 步是教学文档的默认值；GPU 下 15 字约 9 秒，仍在 28 秒预算内。 */
  function ellenSampleSteps(text) {
    return 32;
  }

  async function ellenSynthesize(input) {
    const ec = ellenConfig();
    const original = String(input?.text || '').trim();
    if (!original) throw new Error('艾莲 TTS 收到空文本');
    const text = ellenClip(original);
    const t0 = Date.now();
    await ensureEllenServer();
    if (input?.signal?.aborted) throw new Error('艾莲 TTS 已取消');
    const steps = ellenSampleSteps(text);
    const res = await fetch(`${ellenBase()}/tts`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        text,
        text_lang: ec.textLang || 'zh',
        ref_audio_path: ec.refAudio,
        prompt_text: ec.promptText || '',
        prompt_lang: ec.promptLang || 'zh',
        text_split_method: 'cut5',
        media_type: 'wav',
        speed_factor: ellenRateToSpeed(input?.rate),
        batch_size: 1,
        parallel_infer: false,
        split_bucket: false,
        sample_steps: steps,
      }),
      signal: input?.signal,
    });
    if (!res.ok) {
      const detail = await res.text().catch(() => '');
      throw new Error(`艾莲 TTS HTTP ${res.status} ${detail.slice(0, 200)}`);
    }
    const bytes = new Uint8Array(await res.arrayBuffer());
    if (!bytes.length) throw new Error('艾莲 TTS 返回空音频');
    ellenWarm = true;
    ellenLog(`gpt-sovits speak ok chars=${text.length}/${original.length} steps=${steps} ms=${Date.now() - t0}`);
    return bytes;
  }

  function installEllenVoiceProvider() {
    if (ellenProviderInstalled) return true;
    const api = serviceOf(ctx, 'petApi7340');
    const voice = api && api.voice;
    if (!voice || typeof voice.register !== 'function') return false;
    // HMR 之后上一个实例可能还活着；复用同一个 provider 对象并换掉合成实现。
    if (ellenShared.provider && ellenShared.provider.id === ELLEN_PROVIDER_ID) {
      ellenShared.provider.voices = [{ id: 'default', name: '艾莲', tag: 'GPT-SoVITS · 原声' }];
      ellenShared.provider.timeoutMs = 28000;
      ellenShared.provider.synthesize = ellenSynthesize;
      ellenProviderInstalled = true;
      ellenLog('voice provider reused after hmr');
      return true;
    }
    try {
      const def = {
        id: ELLEN_PROVIDER_ID,
        name: '艾莲',
        voices: [{ id: 'default', name: '艾莲', tag: 'GPT-SoVITS · 原声' }],
        format: 'wav',
        // 客户端 30s 就放弃；GPU 32 步 15 字约 8~10s，留 28s 让失败先由宿主收敛成结构化错误。
        timeoutMs: 28000,
        synthesize: ellenSynthesize,
      };
      const dispose = voice.register(def);
      ellenShared.provider = def;
      ellenShared.dispose = typeof dispose === 'function' ? dispose : null;
      ellenProviderDisposer = ellenShared.dispose;
      ellenProviderInstalled = true;
      disposers.push(() => {
        if (ellenProviderDisposer) {
          try {
            ellenProviderDisposer();
          } catch {
            /* ignore */
          }
          if (ellenShared.provider === def) {
            ellenShared.provider = null;
            ellenShared.dispose = null;
          }
          ellenProviderDisposer = null;
        }
      });
      ellenLog('voice provider registered');
      return true;
    } catch (error) {
      ellenLog(`voice provider register failed ${String(error?.message || error)}`);
      return false;
    }
  }

  /** dsh-pet 可能比本插件晚激活：服务没就绪时短轮询，不阻塞 apply。 */
  function installEllenVoiceProviderLater() {
    if (installEllenVoiceProvider()) {
      prewarmEllenVoice();
      return;
    }
    let tries = 0;
    const timer = setInterval(() => {
      tries += 1;
      if (installEllenVoiceProvider()) {
        clearInterval(timer);
        prewarmEllenVoice();
      } else if (tries >= 30) {
        clearInterval(timer);
      }
    }, 1500);
    timer.unref?.();
    disposers.push(() => clearInterval(timer));
  }

  /** 插件的语音卡一旦加载，就先把模型温起来；GPU 冷启动 9~12 秒左右。 */
  function prewarmEllenVoice() {
    const timer = setTimeout(() => {
      void kickEllenStart().catch((error) => ellenLog(`prewarm failed ${String(error?.message || error)}`));
    }, 2500);
    timer.unref?.();
    disposers.push(() => clearTimeout(timer));
  }

  async function updateEllenVoiceState() {
    const was = ellenVoiceReady;
    ellenVoiceReady = await ellenPortOpen(1000);
    if (was !== ellenVoiceReady) await registerCurrentMenu().catch(() => {});
  }

  function ellenVoiceLabel() {
    if (ellenVoiceReady) return '⏹ 艾莲语音：关闭';
    if (ellenVoiceWarming || ellenStartPromise) return '⏳ 艾莲语音：启动中';
    return '🎙 艾莲语音：启动';
  }

  async function startEllenVoiceFromMenu() {
    if (ellenVoiceReady) return { ok: true, action: 'already-on' };
    void kickEllenStart().catch(() => {});
    return { ok: true, action: 'warming' };
  }

  async function stopEllenVoiceFromMenu() {
    if (ellenProc) {
      try {
        ellenProc.kill();
      } catch {
        /* ignore */
      }
      ellenProc = null;
    } else if (await ellenPortOpen(800).catch(() => false)) {
      // 服务是插件重启前留下的，没有子进程句柄；走 GPT-SoVITS 自带 /control。
      try {
        await fetch(`${ellenBase()}/control?command=exit`, { signal: AbortSignal.timeout(1500) });
      } catch {
        /* ignore */
      }
    }
    ellenVoiceReady = false;
    ellenVoiceWarming = false;
    ellenWarm = false;
    ellenLog('gpt-sovits server stopped from menu');
    await registerCurrentMenu().catch(() => {});
    return { ok: true, action: 'stop' };
  }

  // ---------- 桌宠「对话」输入桥 ----------
  // dsh-pet 的 /chat 最终会调 ctx.llm.stream。回复方式选 DSH 时，在这里把这次
  // 桌宠对话的 LLM 请求改投到选定的 DSH 会话；dsh-pet 仍负责把回复写进自己的
  // 对话记忆和气泡，所以玩家看到的就是桌宠的「对话」窗口。
  const PET_CALL_IDENTITY = 'dsh-pet';
  const WHISPER_PREFIXES = ['随便说一句', '你正在睡觉'];
  let petChatBridgeInstalled = false;

  function textOfMessage(message) {
    if (!message || !Array.isArray(message.content)) return '';
    return message.content
      .filter((block) => block && block.type === 'text' && typeof block.text === 'string')
      .map((block) => block.text)
      .join('');
  }

  /** 只拦 dsh-pet 的对话调用；碎碎念/梦话也是 dsh-pet 身份，靠固定指令排除。 */
  function petChatInputOf(options) {
    if (!options || options.sessionId !== PET_CALL_IDENTITY) return null;
    const state = readCompanion();
    if (!state.on || state.replyMode !== 'dsh') return null;
    const messages = Array.isArray(options.messages) ? options.messages : [];
    if (!messages.length) return null;
    const last = messages[messages.length - 1];
    if (!last || last.role !== 'user') return null;
    const text = textOfMessage(last).trim();
    if (!text) return null;
    if (messages.length === 1 && WHISPER_PREFIXES.some((prefix) => text.startsWith(prefix))) return null;
    return text;
  }

  let petBridgeCache = { text: '', at: 0, promise: null };

  async function runBridgePetChat(options, userText) {
    const state = readCompanion();
    if (!state.on || state.replyMode !== 'dsh') {
      return { ok: false, reason: '回复方式不是 DSH' };
    }
    const sid = state.sessionId || (await resolveCompanionSession());
    if (!sid) return { ok: false, reason: '没有可用的 DSH 会话' };
    const prompt = [
      '【桌宠对话】玩家在桌宠的“对话”窗口里说：',
      userText,
      '',
      '按你原本的方式回一句；不要调用 pet_say，避免重复气泡。',
    ].join('\n');
    const sent = await wakeSession(ctx, sid, prompt);
    if (!sent.ok || !Number.isSafeInteger(sent.cursor)) {
      const message = String(sent.reason || 'DSH 没接住');
      try {
        fs.appendFileSync(path.join(DATA, 'wake.log'), `${new Date().toISOString()} companion-bridge ${JSON.stringify({ sid, ok: false, reason: message })}\n`, 'utf8');
      } catch {
        /* ignore */
      }
      return { ok: false, reason: message };
    }
    const reply = await waitForSessionReply(ctx, sid, sent.cursor, 50000, options.signal);
    if (!reply.ok || !reply.text) {
      const message = String(reply.reason || 'DSH 没有回复');
      try {
        fs.appendFileSync(path.join(DATA, 'wake.log'), `${new Date().toISOString()} companion-bridge ${JSON.stringify({ sid, ok: false, reason: message })}\n`, 'utf8');
      } catch {
        /* ignore */
      }
      return { ok: false, reason: message };
    }
    try {
      fs.appendFileSync(path.join(DATA, 'wake.log'), `${new Date().toISOString()} companion-bridge ${JSON.stringify({ sid, ok: true, seq: reply.seq ?? null, chars: reply.text.length })}\n`, 'utf8');
    } catch {
      /* ignore */
    }
    return { ok: true, text: reply.text, seq: reply.seq ?? null };
  }

  async function* replayBridgePetChat(promise) {
    const result = await promise;
    if (!result.ok) {
      yield { type: 'finish', reason: { kind: 'error', failure: { message: result.reason } } };
      return;
    }
    yield { type: 'text-delta', index: 0, text: result.text };
    yield { type: 'finish', reason: { kind: 'stop' } };
  }

  /**
   * dsh-pet 配了两个候选模型时，第一个失败会立刻拿同一个输入再调一次。
   * 这里按输入短时复用同一个桥接结果，避免同一句话在 DSH 里开两个回合。
   */
  function bridgePetChat(options, userText) {
    const now = Date.now();
    if (petBridgeCache.text === userText && now - petBridgeCache.at < 120000 && petBridgeCache.promise) {
      return replayBridgePetChat(petBridgeCache.promise);
    }
    const promise = runBridgePetChat(options, userText);
    petBridgeCache = { text: userText, at: now, promise };
    return replayBridgePetChat(promise);
  }

  function installPetChatBridge() {
    if (petChatBridgeInstalled) return true;
    const llm = serviceOf(ctx, 'llm');
    if (!llm || typeof llm.stream !== 'function') {
      try {
        fs.appendFileSync(path.join(DATA, 'wake.log'), `${new Date().toISOString()} pet-chat-bridge skipped no-llm\n`, 'utf8');
      } catch {
        /* ignore */
      }
      return false;
    }
    const original = llm.stream;
    const wrapped = function patChatBridge(options) {
      const input = petChatInputOf(options);
      if (input === null) return original.call(this, options);
      return bridgePetChat(options, input);
    };
    try {
      llm.stream = wrapped;
    } catch (error) {
      try {
        fs.appendFileSync(path.join(DATA, 'wake.log'), `${new Date().toISOString()} pet-chat-bridge skipped assign-failed ${String(error?.message || error)}\n`, 'utf8');
      } catch {
        /* ignore */
      }
      return false;
    }
    petChatBridgeInstalled = true;
    disposers.push(() => {
      if (llm.stream === wrapped) llm.stream = original;
    });
    try {
      fs.appendFileSync(path.join(DATA, 'wake.log'), `${new Date().toISOString()} pet-chat-bridge installed\n`, 'utf8');
    } catch {
      /* ignore */
    }
    return true;
  }

  /**
   * 把 DSH 这一轮的回复转成桌宠气泡。
   * DSH 的聊天窗仍然保留同一句话；这里只负责让桌宠也开口。
   * 如果 agent 自己已经调了 pet_say，就不再重复说一遍。
   */
  async function forwardCompanionReply(sessionId, afterSeq, tag) {
    const reply = await waitForSessionReply(ctx, sessionId, afterSeq);
    try {
      fs.appendFileSync(
        path.join(DATA, 'wake.log'),
        `${new Date().toISOString()} companion-reply ${JSON.stringify({
          tag,
          sid: sessionId,
          ok: reply.ok,
          reason: reply.reason,
          usedPetSay: reply.usedPetSay === true,
          seq: reply.seq ?? null,
        })}\n`,
        'utf8',
      );
    } catch {
      /* ignore */
    }
    if (!reply.ok || reply.usedPetSay) return reply;
    const text = String(reply.text || '')
      .replace(/\s+/g, ' ')
      .trim()
      .slice(0, 240);
    if (!text) return reply;
    await petSay(text, 12);
    return { ...reply, spoken: true };
  }

  function assistantMenuLabel(configValue) {
    return configValue && configValue.enabled ? '⏹ 收起助手面板' : ASSIST_MENU_LABEL;
  }

  async function registerAssistantMenu(label) {
    return petPost('/menu/item', { owner: ASSIST_MENU_OWNER, labels: [label], target: 'desktop' });
  }

  async function assistantMenuLoop() {
    let registered = false;
    while (menuLoopAlive) {
      try {
        if (!registered) {
          const label = assistantMenuLabel(readAssistantConfig());
          const r = await registerAssistantMenu(label);
          registered = r && r.ok === true;
          if (!registered) {
            await new Promise((resolve) => setTimeout(resolve, 5000));
            continue;
          }
        }
        const base = await petBase();
        if (!base) {
          registered = false;
          await new Promise((resolve) => setTimeout(resolve, 5000));
          continue;
        }
        const res = await fetch(
          `${base}/dsh-pet-7340/menu/events?owner=${encodeURIComponent(ASSIST_MENU_OWNER)}&wait=25000`,
          { signal: AbortSignal.timeout(30000) },
        );
        const payload = await res.json();
        if (!payload || payload.ok !== true) {
          registered = false;
          continue;
        }
        const clicked = Object.values(payload.events || {}).some((v) => v !== null && v !== undefined);
        if (clicked) {
          const now = readAssistantConfig();
          if (now.enabled) await disableAssistant();
          else await enableAssistant(true);
          registered = false;
        }
      } catch {
        registered = false;
        await new Promise((resolve) => setTimeout(resolve, 5000));
      }
    }
  }

  async function registerMenu(labels) {
    return petPost('/menu/item', { owner: MENU_OWNER, labels, target: 'desktop' });
  }

  function companionLabel(state) {
    return state.on ? `⏹ ${state.closeLabel || CLOSE_NAMES[0]}` : OPEN_LABEL;
  }

  function modeDshLabel(state) {
    return state.replyMode === 'dsh' ? MODE_DSH_ACTIVE : MODE_DSH_LABEL;
  }

  function modePetLabel(state) {
    return state.replyMode === 'pet' ? MODE_PET_ACTIVE : MODE_PET_LABEL;
  }

  /** 会话标题压成菜单能放下的短标签；重名时加序号，点击仍按 label 映射回 sessionId。 */
  function sessionLabelOf(title, index, used, active) {
    const mark = active ? '✅ ' : '';
    const head = mark + SESSION_PREFIX;
    const limit = Math.max(4, 32 - head.length);
    let body = String(title || '未命名').replace(/\s+/g, ' ').trim().slice(0, limit) || '未命名';
    let label = head + body;
    let n = 2;
    while (used.has(label)) {
      const suffix = `·${n}`;
      label = head + body.slice(0, Math.max(1, limit - suffix.length)) + suffix;
      n += 1;
    }
    used.add(label);
    return label.slice(0, 32);
  }

  function mainMenuLabels() {
    const state = readCompanion();
    return [companionLabel(state), FEATURE_LABEL, modeDshLabel(state), modePetLabel(state), ellenVoiceLabel()];
  }

  function sessionMenuLabels() {
    const labels = [SESSION_BACK_LABEL];
    for (const choice of sessionChoices) labels.push(choice.label);
    if (!sessionChoices.length) labels.push(SESSION_EMPTY_LABEL);
    return labels;
  }

  function currentMenuLabels() {
    return menuMode === 'sessions' ? sessionMenuLabels() : mainMenuLabels();
  }

  async function registerCurrentMenu() {
    return registerMenu(currentMenuLabels());
  }

  async function openSessionPicker() {
    const state = readCompanion();
    const list = await listCompanionSessions(8, true);
    const used = new Set([SESSION_BACK_LABEL, SESSION_EMPTY_LABEL]);
    sessionChoices = list.map((item, index) => ({
      label: sessionLabelOf(item.title, index, used, item.sessionId === state.sessionId),
      sessionId: item.sessionId,
      title: item.title,
    }));
    menuMode = 'sessions';
    await registerCurrentMenu();
    return { ok: true, action: 'sessions', count: sessionChoices.length };
  }

  async function selectReplyMode(mode) {
    const state = readCompanion();
    state.replyMode = mode === 'pet' ? 'pet' : 'dsh';
    writeCompanion(state);
    menuMode = 'main';
    await registerCurrentMenu();
    return { ok: true, action: 'mode', mode: state.replyMode };
  }

  async function selectCompanionSession(choice) {
    if (!choice || !choice.sessionId) return { ok: false, reason: 'no-session' };
    const state = readCompanion();
    state.replyMode = 'dsh';
    state.sessionId = choice.sessionId;
    writeCompanion(state);
    rememberSession(choice.sessionId);
    menuMode = 'main';
    await registerCurrentMenu();
    return { ok: true, action: 'session', sessionId: choice.sessionId, title: choice.title };
  }

  async function handleMenuClick(label) {
    const text = String(label || '').trim();
    if (!text) return { ok: false, reason: 'empty-label' };
    const state = readCompanion();

    // 菜单可能是在状态变化前打开的：旧标签不能直接判 unknown，按“开/关”的意图处理。
    const closeLabels = CLOSE_NAMES.map((name) => `⏹ ${name}`);
    const isOpenLabel = text === OPEN_LABEL;
    const isCloseLabel = closeLabels.includes(text) || CLOSE_NAMES.includes(text) || text === companionLabel(state);
    if (isOpenLabel || isCloseLabel) {
      if (isOpenLabel) {
        if (state.on && readerAlive(state.readerPid)) {
          menuMode = 'main';
          await registerCurrentMenu();
          return { ok: true, action: 'toggle', on: true, already: true };
        }
        await companionOn();
      } else if (state.on) {
        await companionOff();
      } else {
        menuMode = 'main';
        await registerCurrentMenu();
        return { ok: true, action: 'toggle', on: false, already: true };
      }
      menuMode = 'main';
      await registerCurrentMenu();
      return { ok: true, action: 'toggle', on: readCompanion().on };
    }
    if (text === '🎙 艾莲语音：启动') return startEllenVoiceFromMenu();
    if (text === '⏹ 艾莲语音：关闭') return stopEllenVoiceFromMenu();
    if (text === '⏳ 艾莲语音：启动中') return { ok: true, action: 'warming' };
    if (text === FEATURE_LABEL) return openAssistantFeatures();
    if (text === MODE_PET_LABEL || text === MODE_PET_ACTIVE) return selectReplyMode('pet');
    if (text === MODE_DSH_LABEL || text === MODE_DSH_ACTIVE) return openSessionPicker();
    if (text === SESSION_BACK_LABEL) {
      menuMode = 'main';
      await registerCurrentMenu();
      return { ok: true, action: 'back' };
    }
    if (text === SESSION_EMPTY_LABEL) return { ok: false, reason: 'no-session' };
    const choice = sessionChoices.find((item) => item.label === text);
    if (choice) return selectCompanionSession(choice);
    return { ok: false, reason: 'unknown-label', label: text };
  }

  /**
   * 列出可选的 DSH 会话：过滤群聊，优先当前选中的、活着的、私聊、桌面会话。
   * 只返回摘要，不在这里唤醒；真正用哪个由菜单或 companion.json 决定。
   */
  async function listCompanionSessions(limit = 8, preferCurrent = true) {
    const sc = serviceOf(ctx, 'sessionController');
    if (!sc || typeof sc.list !== 'function') return [];
    try {
      const result = await sc.list({}, new AbortController().signal);
      const items = Array.isArray(result?.items) ? result.items : [];
      const clean = items.filter((x) => x && x.sessionId && !/group/i.test(String(x.sessionId)));
      const recent = (list) => list.slice().sort((a, b) => Number(b.updatedAt || 0) - Number(a.updatedAt || 0));
      const priv = recent(clean.filter((x) => /private/i.test(String(x.sessionId))));
      const desktop = recent(clean.filter((x) => /^session-/i.test(String(x.sessionId))));
      const live = recent(clean.filter((x) => x.agentAvailable || x.running));
      const ordered = [];
      const add = (x) => {
        if (!x || !x.sessionId) return;
        if (ordered.some((y) => String(y.sessionId) === String(x.sessionId))) return;
        ordered.push(x);
      };
      const st = readCompanion();
      if (preferCurrent && st.sessionId) add(clean.find((x) => String(x.sessionId) === st.sessionId));
      for (const x of [...live, ...priv, ...desktop, ...recent(clean)]) add(x);
      return ordered.slice(0, Math.max(1, Math.min(20, Number(limit) || 8))).map((x) => ({
        sessionId: String(x.sessionId),
        title: String(x.title || x.sessionId || '').replace(/\s+/g, ' ').trim(),
        live: Boolean(x.agentAvailable || x.running),
        updatedAt: Number(x.updatedAt || 0),
      }));
    } catch {
      return [];
    }
  }

  async function pickCompanionSession(excludeCurrent = false) {
    const st = readCompanion();
    let candidates = await listCompanionSessions(20, true);
    if (excludeCurrent && st.sessionId) {
      candidates = candidates.filter((x) => x.sessionId !== st.sessionId);
    }
    const chosen = candidates[0]?.sessionId || null;
    try {
      fs.appendFileSync(
        path.join(DATA, 'companion-pick.log'),
        `${new Date().toISOString()} ${JSON.stringify({
          chosen: chosen || null,
          current: st.sessionId || null,
          candidates: candidates.map((x) => ({ id: x.sessionId, title: x.title, live: x.live, at: x.updatedAt })),
        })}\n`,
        'utf8',
      );
    } catch {
      /* ignore */
    }
    if (chosen) rememberSession(String(chosen));
    return chosen ? String(chosen) : null;
  }

  /** 陪玩要叫醒哪条 DSH 会话：菜单里选定的优先；选定的坏了再自动挑一条。 */
  async function resolveCompanionSession() {
    const st = readCompanion();
    if (st.sessionId) {
      const sc = serviceOf(ctx, 'sessionController');
      try {
        const resolved = sc && typeof sc.resolveAgent === 'function' ? await sc.resolveAgent(st.sessionId) : null;
        if (resolved?.agent) return st.sessionId;
      } catch {
        /* 选定的会话可能已关掉，往下自动挑 */
      }
    }
    return await pickCompanionSession(true);
  }

  async function wakeCompanionStart() {
    const st = readCompanion();
    if (st.replyMode === 'pet') {
      const text = [
        '【陪玩】他刚点了“卫戍协议启动”，读屏已经在跑了。',
        '按你原本的方式接一句；不用播报，没情况就安静。',
      ].join('\n');
      void petChat(text)
        .then((res) => {
          const result = { ok: res?.ok === true, mode: 'pet', reason: res?.reason || res?.error || null };
          try {
            fs.appendFileSync(
              path.join(DATA, 'wake.log'),
              `${new Date().toISOString()} companion-start ${JSON.stringify(result)}\n`,
              'utf8',
            );
          } catch {
            /* ignore */
          }
        })
        .catch(() => {});
      return { ok: true, mode: 'pet', queued: true };
    }

    const sid = await resolveCompanionSession();
    if (!sid) return { ok: false, mode: 'dsh', reason: 'no-session' };
    const text = [
      '【陪玩】我刚点了“卫戍协议启动”，读屏已经在跑了。',
      '先读 `pat_manual` 和 `pat_context`，知道现在是什么局面；需要更细用 `pat_look`，想亲眼看一帧用 `pat_screen`。',
      '有值得接的事，按你原本的方式接一句；没情况就安静。',
      '直接在聊天里回我一句，我会把你的话转到桌宠气泡；不要调用 pet_say，避免重复。',
    ].join('\n');
    const result = await wakeSession(ctx, sid, text);
    if (result.ok && Number.isSafeInteger(result.cursor)) {
      void forwardCompanionReply(sid, result.cursor, 'start');
    }
    try {
      fs.appendFileSync(
        path.join(DATA, 'wake.log'),
        `${new Date().toISOString()} companion-start ${JSON.stringify({ sid, mode: 'dsh', ...result })}\n`,
        'utf8',
      );
    } catch {
      /* ignore */
    }
    return { ...result, mode: 'dsh', sid };
  }

  function killPid(pid) {
    try {
      spawn('taskkill', ['/PID', String(pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true });
    } catch {
      /* ignore */
    }
  }

  /** 读屏进程还活着吗； state 里的 pid 可能是上次会话留下的死 pid。 */
  function readerAlive(pid) {
    const n = Number(pid);
    if (!Number.isSafeInteger(n) || n <= 0) return false;
    try {
      process.kill(n, 0);
      return true;
    } catch (error) {
      // Windows 上对活着的进程也可能报 EPERM；只有 ESRCH 才是明确死了。
      return error?.code === 'EPERM';
    }
  }

  /** 路线覆盖层总闸：bus/assistant-config.json 的 overlay.routes。 */
  function routeOverlayEnabled() {
    const cfgFile = readJson(path.join(BUS, 'assistant-config.json'), {}) || {};
    return Boolean((cfgFile.overlay || {}).routes);
  }

  /** 单读屏开关：默认 true——陪玩在跑时不再让 shop_live 另起一套全量读屏。 */
  function assistantSingleReader() {
    const cfgFile = readJson(path.join(BUS, 'assistant-config.json'), {}) || {};
    return cfgFile.singleReader !== false;
  }

  function startRouteOverlay() {
    if (!routeOverlayEnabled()) return null;
    const readerCfg = cfg.reader || {};
    const script = path.join(DATA, 'assistant', 'route_overlay.py');
    try {
      const child = spawn(
        String(readerCfg.pythonExe || 'python'),
        ['-u', script, '--watch'],
        { detached: true, stdio: 'ignore', windowsHide: true },
      );
      child.unref();
      return child.pid;
    } catch {
      return null;
    }
  }

  /** 覆盖层自己写的 pid 文件；ps1 先拉起时也能接上。 */
  function routeOverlayPidFromFile() {
    try {
      const n = Number(fs.readFileSync(path.join(BUS, 'route-overlay.pid'), 'utf8').trim());
      return Number.isSafeInteger(n) && n > 0 ? n : null;
    } catch {
      return null;
    }
  }

  /** 确保覆盖层在跑：优先复用 pid 文件里活着的实例，没有再拉起。 */
  async function ensureRouteOverlay() {
    if (!routeOverlayEnabled()) return null;
    const existing = routeOverlayPidFromFile();
    if (readerAlive(existing)) return existing;
    const pid = startRouteOverlay();
    if (!pid) return null;
    // 单实例锁会让新进程在已有实例时立刻退出；稍等再认一次。
    await new Promise((resolve) => setTimeout(resolve, 350));
    if (readerAlive(pid)) return pid;
    return readerAlive(routeOverlayPidFromFile()) ? routeOverlayPidFromFile() : null;
  }

  async function companionOn() {
    // 单读屏：陪玩主循环接管后，shop_live 的全量读屏就不再并行跑，避免两套 OCR 把内存打满。
    if (assistantSingleReader()) killStale('shop_live.py');
    let state = readCompanion();
    // 已经是完整读屏就直接复用；旧的 lean_reader 只写 lean.json，
    // 不写 snapshot/events，面板会一直显示“读屏没在跑”，所以必须升级重开。
    if (state.on && state.readerKind === 'full' && readerAlive(state.readerPid)) {
      // 覆盖层可能被手动关掉或异常退出，这里补一次。
      if (routeOverlayEnabled()) {
        let running = readerAlive(state.overlayPid) ? state.overlayPid : null;
        if (!running) running = await ensureRouteOverlay();
        if (running && running !== state.overlayPid) {
          state = { ...state, overlayPid: running };
          writeCompanion(state);
        }
      } else if (state.overlayPid && readerAlive(state.overlayPid)) {
        killPid(state.overlayPid);
        state = { ...state, overlayPid: null };
        writeCompanion(state);
      }
      return state;
    }
    if (state.readerPid && readerAlive(state.readerPid)) {
      killPid(state.readerPid);
      // 给 taskkill 一点时间把旧 python 父子进程收掉，避免两个 OCR 抢画面。
      await new Promise((resolve) => setTimeout(resolve, 800));
    }
    if (state.on) {
      state = { ...state, on: false, closeLabel: null, readerPid: null, readerKind: null, since: Date.now() };
      writeCompanion(state);
    }
    const readerCfg = cfg.reader || {};
    const fullScript = String(readerCfg.fullScript || path.join(DATA, 'ws_pipeline.py'));
    const intervalSec = Number(readerCfg.fullIntervalSec) || 6;
    const child = spawn(
      String(readerCfg.pythonExe || 'python'),
      ['-u', fullScript, '--live', '--interval', String(intervalSec)],
      { detached: true, stdio: 'ignore', windowsHide: true },
    );
    child.unref();
    const closeLabel = CLOSE_NAMES[Math.floor(Math.random() * CLOSE_NAMES.length)];
    const overlayPid = await ensureRouteOverlay();
    state = {
      ...state,
      on: true,
      closeLabel,
      readerPid: child.pid,
      readerKind: 'full',
      overlayPid: overlayPid || null,
      since: Date.now(),
    };
    writeCompanion(state);
    await registerCurrentMenu();
    const woken = await wakeCompanionStart();
    if (!woken.ok && state.replyMode !== 'pet') {
      // 叫不醒时给一次明确提示，别让人对着“已启动”的菜单干等
      await petSay('没找到 DSH 会话，先在聊天窗跟我说句话', 8);
    }
    return state;
  }

  async function companionOff() {
    let state = readCompanion();
    if (!state.on) return state;
    if (state.readerPid) killPid(state.readerPid);
    const overlayPid = state.overlayPid && readerAlive(state.overlayPid)
      ? state.overlayPid
      : (readerAlive(routeOverlayPidFromFile()) ? routeOverlayPidFromFile() : null);
    if (overlayPid) killPid(overlayPid);
    const name = state.closeLabel || CLOSE_NAMES[0];
    state = { ...state, on: false, closeLabel: null, readerPid: null, readerKind: null, overlayPid: null, since: Date.now() };
    writeCompanion(state);
    // 关掉时把事件水位推到最新，避免下次开时把停读屏期间的旧事件再叫一遍
    try {
      const events = readJson(path.join(BUS, 'events.json'), []) || [];
      if (events.length) writeWm(Number(events[events.length - 1].at) || 0);
    } catch {
      /* ignore */
    }
    await registerCurrentMenu();
    await petSay(`${name}，收工`, 6);
    return state;
  }

  async function menuLoop() {
    let registered = false;
    while (menuLoopAlive) {
      try {
        if (!registered) {
          const r = await registerCurrentMenu();
          registered = r && r.ok === true;
          if (!registered) {
            await new Promise((r2) => setTimeout(r2, 5000));
            continue;
          }
        }
        const base = await petBase();
        let payload = null;
        if (base) {
          try {
            const res = await fetch(
              `${base}/dsh-pet-7340/menu/events?owner=${encodeURIComponent(MENU_OWNER)}&wait=25000`,
              { signal: AbortSignal.timeout(30000) },
            );
            payload = await res.json();
          } catch {
            petBaseCache = '';
            registered = false;
            continue;
          }
        }
        if (!payload || payload.ok !== true) {
          registered = false; // owner 丢了（重启/升级），重新注册
          continue;
        }
        const events = payload.events || {};
        const clickedLabels = Object.entries(events)
          .filter(([, pet]) => pet !== null && pet !== undefined)
          .map(([label]) => label);
        if (clickedLabels.length) {
          for (const label of clickedLabels) {
            // eslint-disable-next-line no-await-in-loop
            const handled = await handleMenuClick(label);
            try {
              fs.appendFileSync(
                path.join(DATA, 'wake.log'),
                `${new Date().toISOString()} companion-menu ${JSON.stringify({ label, handled })}\n`,
                'utf8',
              );
            } catch {
              /* ignore */
            }
          }
          registered = false;
          // handleMenuClick 里可能已经重注册过；这里再确认一次，保证列表与当前模式一致
          // eslint-disable-next-line no-await-in-loop
          const r = await registerCurrentMenu();
          registered = r && r.ok === true;
        }
      } catch {
        registered = false;
        await new Promise((r) => setTimeout(r, 5000));
      }
    }
  }

  try {
    installPetChatBridge();
    installEllenVoiceProviderLater();
    registerCurrentMenu().catch(() => {});
  } catch {
    /* ignore */
  }
  menuLoop();
  assistantMenuLoop();

  // 上一次插件版本可能只拉了 lean_reader（只写 lean.json），
  // 重启后如果开关还是 on，就自动升级成完整读屏，别让用户再点一次才生效。
  const readerUpgradeTimer = setTimeout(() => {
    const state = readCompanion();
    if (state.on && state.readerKind !== 'full') {
      companionOn().catch(() => {});
    }
  }, 3000);
  readerUpgradeTimer.unref?.();
  disposers.push(() => clearTimeout(readerUpgradeTimer));

  const bloodTimer = setInterval(() => {
    bloodTicker().catch(() => {});
  }, 6000);
  bloodTimer.unref?.();
  disposers.push(() => clearInterval(bloodTimer));


  const voiceTimer = setInterval(() => {
    voiceTicker(ctxRef).catch(() => {});
  }, 3000);
  voiceTimer.unref?.();
  disposers.push(() => clearInterval(voiceTimer));

  const ellenVoiceTimer = setInterval(() => {
    updateEllenVoiceState().catch(() => {});
  }, 5000);
  ellenVoiceTimer.unref?.();
  disposers.push(() => clearInterval(ellenVoiceTimer));


  const restTimer = setInterval(() => {
    restTicker().catch(() => {});
  }, 5000);
  restTimer.unref?.();
  disposers.push(() => clearInterval(restTimer));

  disposers.push(() => {
    menuLoopAlive = false;
  });
  disposers.push(() => audioShutdown());

  return () => {
    for (const dispose of disposers.splice(0)) {
      try {
        dispose?.();
      } catch {
        /* ignore */
      }
    }
  };
}
