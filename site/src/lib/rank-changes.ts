import { allTopics, loadDays, loadItems } from "./data";
import { isPaper } from "./citations";
import { paperIdentity } from "./shared-papers";
import type { Day, Topic } from "./types";

export interface RankChange { label: string; description: string }
export interface TopicMovement {
  rank?: RankChange;
  entered: boolean;
  addedPaperIds: Set<string>;
  newPaperIds: Set<string>;
  since: string;
}

function paperHistory(days: Day[], topics: Topic[]) {
  const ranked = new Map(days.map(day => [day.date, new Set(day.ranked.map(row => row.slug))]));
  const first = new Map<string, string>();
  for (const topic of topics) {
    for (const entry of topic.history) {
      if (!ranked.get(entry.date)?.has(topic.slug)) continue;
      for (const id of entry.item_ids) {
        if (!first.has(id) || first.get(id)! > entry.date) first.set(id, entry.date);
      }
    }
  }
  const papers = loadItems(days[0].domain, [...first.keys()]).filter(isPaper);
  const identity = paperIdentity(papers);
  const firstRanked = new Map<string, string>();
  for (const paper of papers) {
    const work = identity(paper.id);
    const date = first.get(paper.id)!;
    if (!firstRanked.has(work) || firstRanked.get(work)! > date) firstRanked.set(work, date);
  }
  return { identity, firstRanked };
}

const coverage = new WeakMap<Day[], ReturnType<typeof paperHistory>>();

function compareEditions(day: Day, days: Day[], topics: Topic[], cache: boolean) {
  const older = days.filter(entry => entry.date < day.date).sort((a, b) => b.date.localeCompare(a.date));
  const previous = older[0];
  if (!previous) return null;
  const papers = (cache && coverage.get(days)) || paperHistory(days, topics);
  if (cache) coverage.set(days, papers);
  const { identity, firstRanked } = papers;
  const top40 = (rank: number | null) => rank !== null && rank >= 1 && rank <= 40;
  const previousRanks = new Map(previous.ranked.filter(row => top40(row.rank)).map(row => [row.slug, row.rank]));
  const seen = new Set(older.flatMap(entry => entry.ranked.filter(row => top40(row.rank)).map(row => row.slug)));
  const histories = new Map(topics.map(topic => [topic.slug, topic.history]));
  const rows = new Map<string, TopicMovement>();
  let entered = 0;
  for (const row of day.ranked.filter(row => top40(row.rank))) {
    const prior = previousRanks.get(row.slug);
    const history = histories.get(row.slug) ?? [];
    let rank: RankChange | undefined;
    if (prior === undefined) {
      rank = seen.has(row.slug) || history.some(entry => entry.date < day.date && top40(entry.rank))
        ? { label: "Back", description: "Back in the Top 40 after a previous appearance" }
        : { label: "New", description: "First recorded appearance in the Top 40" };
    } else if (prior !== row.rank) {
      const distance = Math.abs(prior - row.rank);
      rank = { label: `${prior > row.rank ? "▲" : "▼"}${distance}`,
        description: `${prior > row.rank ? "Up" : "Down"} ${distance} ${distance === 1 ? "place" : "places"} since the previous edition` };
    }
    const joined = row.rank <= 10 && (prior === undefined || prior > 10);
    if (joined) entered++;
    const before = history.filter(entry => entry.date < day.date && top40(entry.rank))
      .sort((a, b) => b.date.localeCompare(a.date))[0];
    const after = history.find(entry => entry.date === day.date);
    const known = new Set(before?.item_ids.map(identity));
    const addedPaperIds = new Set<string>();
    const newPaperIds = new Set<string>();
    const current = loadItems(day.domain, after?.item_ids ?? []).filter(isPaper);
    const linked = new Set(current.map(item => item.preprint_id));
    for (const item of current) {
      const work = identity(item.id);
      if (known.has(work) || linked.has(item.id)) continue;
      known.add(work);
      addedPaperIds.add(item.id);
      if (firstRanked.get(work) === day.date) newPaperIds.add(item.id);
    }
    rows.set(row.slug, { rank, entered: joined, addedPaperIds, newPaperIds, since: before?.date ?? previous.date });
  }
  return { previousDate: previous.date, entered, rows };
}

const comparisons = new WeakMap<Day, ReturnType<typeof compareEditions>>();
export function editionChanges(day: Day, days?: Day[], topics?: Topic[]) {
  if (days || topics) return compareEditions(day, days ?? loadDays(day.domain), topics ?? allTopics(day.domain), false);
  if (!comparisons.has(day)) comparisons.set(day, compareEditions(day, loadDays(day.domain), allTopics(day.domain), true));
  return comparisons.get(day) ?? null;
}
