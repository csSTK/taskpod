#!/usr/bin/env node
// Syncs this clone's beads database with the shared one, without losing beads.
//
//   beads-sync.mjs pull    merge what other clones pushed
//   beads-sync.mjs push    publish; when another clone pushed first, merge that and push again
//
// `bd` numbers children per clone (<epic>.1, <epic>.2, ...), so two clones can give one ID to two different beads.
// `bd dolt pull` then stops with a merge conflict, and `--strategy theirs` would drop this clone's bead. Such a
// bead (other creation time and other title) gets a new ID here: `bd rename` also moves its labels, dependencies
// and mentions. The published bead keeps the ID.
//
// When both sides changed the SAME bead, the merge is rehearsed on a temporary copy, once for each side; where the
// two results differ is what is in conflict. Usually that is bookkeeping (in progress here, closed there): the
// published version is taken, and a close made here is applied again. When this clone's text, labels or links
// would be lost, exit 3 without merging. With --published-wins (for throwaway clones, such as a sandbox run) the
// published version is taken then too, and note lines written here since --since <ISO time> are added to it.
//
// Exit codes: 0 done, 1 bd failed, 2 usage, 3 conflict a person has to resolve, 4 bd is older than the database.
import { spawnSync } from 'node:child_process';
import { randomInt } from 'node:crypto';
import { cpSync, mkdtempSync, readFileSync, realpathSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const say = (line) => process.stdout.write(`beads-sync: ${line}\n`);

class Stop extends Error {
  constructor(code, message) { super(message); this.code = code; }
}

const bd = (...args) => bdIn(process.env, ...args);

function bdIn(env, ...args) {
  const r = spawnSync('bd', args, { env, encoding: 'utf8', timeout: 300_000, maxBuffer: 256 * 1024 * 1024 });
  if (r.error) throw new Stop(1, `bd ${args[0]}: ${r.error.code === 'ETIMEDOUT' ? 'timed out' : r.error.message}`);
  const all = `${r.stdout}\n${r.stderr}`;
  if (r.status !== 0 && /schema version mismatch/i.test(all)) {
    throw new Stop(4, `${/schema version mismatch[^\n]*/i.exec(all)[0]}. Upgrade bd on this machine.`);
  }
  return { ok: r.status === 0, out: r.stdout, all };
}

/** The last lines worth showing: no progress bars, no warnings. */
const tail = (text) => text.split(/[\r\n]+/).filter((l) => l.trim() && !/^\s*warning/i.test(l) && !l.includes('\x1b')).slice(-3).join(' | ');

function json(...args) {
  const r = bd(...args, '--json');
  if (!r.ok) throw new Stop(1, `bd ${args[0]} failed: ${tail(r.all)}`);
  try { return JSON.parse(r.out) ?? []; } catch { throw new Stop(1, `bd ${args[0]} printed no JSON`); }
}

function show(ids, ...flags) {
  const found = new Map();
  for (let i = 0; i < ids.length; i += 50) {
    for (const bead of [json('show', ...ids.slice(i, i + 50), ...flags)].flat()) found.set(bead.id, bead);
  }
  return found;
}

/** Beads that differ from the published ones, as { ours, published }. Needs the fetch a failed pull has done. */
function differing(ref) {
  const ids = json('diff', ref, 'HEAD').filter((d) => d.DiffType === 'modified').map((d) => d.IssueID);
  if (ids.length === 0) return [];
  const ours = show(ids);
  const published = show(ids, '--as-of', ref);
  return ids.filter((id) => ours.has(id) && published.has(id)).map((id) => ({ ours: ours.get(id), published: published.get(id) }));
}

/** The same title means one bead that was created again under its old ID (a recovered database), not two beads. */
export const isCollision = ({ ours, published }) => ours.created_at !== published.created_at && ours.title !== published.title;

/** Lines of `ours` that `published` does not have. */
export function missingLines(ours, published) {
  const have = new Set((published ?? '').split('\n').map((l) => l.trim()));
  return (ours ?? '').split('\n').filter((l) => l.trim() && !have.has(l.trim())).join('\n');
}

function renameToFreeId(id) {
  const prefix = id.slice(0, id.lastIndexOf('-'));
  for (let attempt = 0; attempt < 5; attempt++) {
    const next = `${prefix}-${randomInt(36 ** 5).toString(36).padStart(5, '0')}`;
    const r = bd('rename', id, next);
    if (r.ok) return next;
    if (!/already exists/i.test(r.all)) throw new Stop(1, `bd rename ${id} failed: ${tail(r.all)}`);
  }
  throw new Stop(1, `no free ID found for ${id}`);
}

const links = (bead) => (bead.dependencies ?? []).map((d) => `${d.type} ${d.depends_on_id}`);
const without = (list, other) => (list ?? []).filter((x) => !(other ?? []).includes(x));

/** What this clone's version of a bead has and the published one lacks, by field name; bookkeeping does not count. */
export function lostFields(ours, published) {
  if (!published) return ['the whole bead'];
  const lost = ['title', 'description', 'design', 'acceptance_criteria', 'priority', 'issue_type']
    .filter((f) => (ours[f] ?? '') !== (published[f] ?? ''));
  if (missingLines(ours.notes, published.notes)) lost.push('notes');
  if (without(ours.labels, published.labels).length) lost.push('labels');
  if (without(links(ours), links(published)).length) lost.push('dependencies');
  // Closed here, then changed there: a later note, or was it reopened? Only a person can tell.
  if (closedHere(ours, published) && Date.parse(ours.closed_at) < Date.parse(published.updated_at)) lost.push('status');
  return lost;
}
const closedHere = (ours, published) => ours.status === 'closed' && published.status !== 'closed';

/** The beads after merging `ref` with this strategy, by ID. Works on a copy; the real database is not touched. */
function rehearse(ref, strategy) {
  const source = json('where').path;
  const copy = realpathSync(mkdtempSync(path.join(tmpdir(), 'beads-sync-')));
  try {
    const dir = path.join(copy, '.beads');
    cpSync(source, dir, { recursive: true, filter: (f) => f !== path.join(source, 'backup') });
    const env = { ...process.env, BEADS_DIR: dir };
    const where = JSON.parse(bdIn(env, 'where', '--json').out).path;
    if (where !== dir) throw new Stop(1, `bd uses ${where} instead of the copy ${dir}`); // never merge for real here
    const merged = bdIn(env, 'vc', 'merge', ref, '--strategy', strategy);
    if (!merged.ok) throw new Stop(1, `bd vc merge failed: ${tail(merged.all)}`);
    const file = path.join(copy, 'beads.jsonl');
    const exported = bdIn(env, 'export', '--all', '-o', file);
    if (!exported.ok) throw new Stop(1, `bd export failed: ${tail(exported.all)}`);
    const beads = readFileSync(file, 'utf8').split('\n').filter(Boolean).map((l) => JSON.parse(l)).filter((b) => b.id);
    return new Map(beads.map((b) => [b.id, b]));
  } finally {
    rmSync(copy, { recursive: true, force: true });
  }
}

function mergeSameBeads(ref, { publishedWins, since }) {
  const published = rehearse(ref, 'theirs');
  const conflicts = [...rehearse(ref, 'ours').values()]
    .map((ours) => ({ ours, theirs: published.get(ours.id) }))
    .filter(({ ours, theirs }) => JSON.stringify(ours) !== JSON.stringify(theirs))
    .map((c) => ({ ...c, lost: lostFields(c.ours, c.theirs) }));
  const real = conflicts.filter((c) => c.lost.length > 0).map((c) => `${c.ours.id} (${c.lost.join(', ')})`).join('; ');
  if (real && !publishedWins) {
    throw new Stop(3, `changed here and in the shared database, and this clone's version would be lost: ${real}. Nothing was merged.`);
  }
  if (real) say(`changed here and in the shared database, took the published version: ${real}`);
  const merged = bd('vc', 'merge', ref, '--strategy', 'theirs');
  if (!merged.ok) throw new Stop(1, `bd vc merge failed: ${tail(merged.all)}`);
  for (const { ours, theirs } of conflicts) {
    if (!theirs) continue;
    const notes = publishedWins && Date.parse(ours.updated_at) >= since ? missingLines(ours.notes, theirs.notes) : '';
    if (notes && !bd('update', ours.id, '--append-notes', notes).ok) say(`warning: could not add this clone's notes to ${ours.id}`);
    if (closedHere(ours, theirs) && (!publishedWins || Date.parse(ours.closed_at) >= since)) {
      if (!bd('close', ours.id, '--reason', ours.close_reason || 'Closed in another clone').ok) say(`warning: could not close ${ours.id} again`);
    }
  }
  say(`merged ${conflicts.length} bead(s) changed on both sides: ${conflicts.map((c) => c.ours.id).join(', ')}`);
}

function pull(options) {
  let r = bd('dolt', 'pull');
  if (r.ok) return;
  if (!/conflict/i.test(r.all)) throw new Stop(1, `bd dolt pull failed: ${tail(r.all)}`);
  const ref = /merge (\S+\/\S+?):/.exec(r.all)?.[1] ?? 'origin/main';
  for (const { ours } of differing(ref).filter(isCollision)) {
    say(`${ours.id} is another bead in the shared database; this clone's "${ours.title}" is now ${renameToFreeId(ours.id)}`);
  }
  r = bd('dolt', 'pull');
  if (r.ok) return;
  if (!/conflict/i.test(r.all)) throw new Stop(1, `bd dolt pull failed: ${tail(r.all)}`);
  mergeSameBeads(ref, options);
  r = bd('dolt', 'pull'); // whatever was published in the meantime
  if (!r.ok) throw new Stop(1, `bd dolt pull failed: ${tail(r.all)}`);
}

function push(options) {
  let last;
  for (let attempt = 0; attempt < 3; attempt++) {
    last = bd('dolt', 'push');
    if (last.ok) return;
    pull(options); // refused because another clone pushed first; any other reason fails here or on the next push
  }
  throw new Stop(1, `bd dolt push failed: ${tail(last.all)}`);
}

function main(argv) {
  const [command, ...rest] = argv;
  const options = { publishedWins: false, since: NaN };
  for (let i = 0; i < rest.length; i++) {
    if (rest[i] === '--published-wins') options.publishedWins = true;
    else if (rest[i] === '--since') options.since = Date.parse(rest[++i]);
    else throw new Stop(2, `unknown option ${rest[i]}`);
  }
  if (command !== 'pull' && command !== 'push') throw new Stop(2, 'usage: beads-sync.mjs pull|push [--published-wins --since <ISO time>]');
  if (options.publishedWins && Number.isNaN(options.since)) throw new Stop(2, '--published-wins needs --since <ISO time>');
  if (command === 'pull') pull(options); else push(options);
  say(`${command} done`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try { main(process.argv.slice(2)); } catch (e) {
    if (!(e instanceof Stop)) throw e;
    process.stderr.write(`beads-sync: ${e.message}\n`);
    process.exitCode = e.code;
  }
}
