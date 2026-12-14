import { isPaper } from "./citations";
import { loadCorrection, loadItems, loadTopic } from "./data";
import { selectToolNames, type ToolName } from "./tool-names";
import type { Day, RankedTopic, Signals } from "./types";
import { periodHeadline, type PeriodRanked } from "./periods";
import { growthContext } from "./scoring";
import type { Field } from "./editions";

export interface Stat { label: string; value: string | number; spoken?: string; context?: string }
export interface LeaderboardTopic {
  rank: number;
  tie?: string;
  slug: string;
  headline: string;
  evidenceDate?: string;
  url?: string;
  correction?: boolean;
  summary?: string;
  category: string;
  categoryLabel?: string;
  secondary_categories: string[];
  stats: Stat[];
  autoLabel?: boolean;
  fallbackSummary?: boolean;
  toolNames: ToolName[];
}

export function signalStats(signals: Signals, context: string): Stat[] {
  const counts: Stat[] = [
    { label: "preprints", value: signals.preprint, spoken: `${signals.preprint} preprint${signals.preprint === 1 ? "" : "s"}` },
    { label: "published", value: signals.published, spoken: `${signals.published} published` },
    { label: "code", value: signals.code, spoken: `${signals.code} tool${signals.code === 1 ? "" : "s"}` },
    { label: "industry", value: signals.industry, spoken: `${signals.industry} industry` },
  ].filter(({ value }) => value > 0);
  if (signals.rise_ratio >= 1.5) counts.push({ label: "Rise", value: `↑ ${signals.rise_ratio.toFixed(1)}×`, context, spoken: `↑ ${signals.rise_ratio.toFixed(1)}× ${context}` });
  return counts;
}

export function tiedScore(day: Day, row: RankedTopic) {
  const ranks = day.ranked.filter(other => other.scores.total === row.scores.total).map(other => other.rank);
  if (ranks.length > 1) return `Tied score · ranks ${Math.min(...ranks)}–${Math.max(...ranks)}`;
}

export function dailyRows(day: Day | null, dated = false): LeaderboardTopic[] {
  if (!day) return [];
  return day.ranked.map(row => {
    const topic = loadTopic(day.domain, row.slug);
    const history = topic?.history ?? [];
    const entry = history.find(entry => entry.date === day.date);
    const ids = entry?.item_ids ?? [];
    const items = day.domain === "computational" ? loadItems(day.domain, ids) : [];
    const secondary = new Set(entry?.secondary_categories);
    for (const item of items) {
      if (!isPaper(item)) continue;
      if (item.primary_category) secondary.add(item.primary_category);
      for (const category of item.secondary_categories ?? []) secondary.add(category);
    }
    secondary.delete(row.category);
    const synthesis = row.synthesis ?? (topic?.synthesized_on === day.date ? topic.synthesis : "");
    return { ...row, tie: tiedScore(day, row), evidenceDate: dated ? day.date : undefined,
      correction: day.domain !== "computational" && !!loadCorrection(day.domain, day.date, row.slug, [row.headline, row.summary, synthesis ?? ""], ids),
      fallbackSummary: day.run.notes.includes(`synthesis-fallback:${row.slug}`),
      toolNames: selectToolNames(row.rank <= 20 ? items : [], row.rank),
      secondary_categories: [...secondary],
      stats: signalStats(row.signals, growthContext(row.signals, day.date, history, day.run.window_days)),
    };
  });
}

export function periodRows(topics: PeriodRanked[], field: Field = "computational"): LeaderboardTopic[] {
  return topics.map(topic => {
    const history = loadTopic(field, topic.slug)?.history ?? [];
    const peak = history.find(entry => entry.date === topic.rise_date);
    return { ...topic,
      categoryLabel: topic.category === "uncategorized" ? "Category unrecorded" : undefined,
      headline: periodHeadline(topic),
      autoLabel: !topic.headline,
      toolNames: selectToolNames(field === "computational" && topic.rank <= 20 ? loadItems(field, topic.latest_item_ids) : [], topic.rank),
      stats: [
        { label: "days ranked", value: topic.days_ranked },
        { label: "best rank", value: topic.best_rank === null ? "—" : `#${topic.best_rank}` },
        { label: "items", value: topic.items },
        { label: "Peak rise", value: `${topic.rise.toFixed(1)}×`, context: peak && growthContext(peak.signals, peak.date, history) },
      ],
    };
  });
}
