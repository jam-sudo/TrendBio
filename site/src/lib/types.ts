// Mirrors pipeline/models.py. Dates and datetimes are ISO 8601 strings.
export type ItemType = "published" | "preprint" | "code" | "industry";
export type Source = "biorxiv" | "arxiv" | "pubmed" | "github" | "rss" | "crossref" | "drops" | "oai" | "europepmc" | "worldbank" | "thoth" | "openedition";

export interface Item {
  id: string;
  source: Source;
  type: ItemType;
  title: string;
  url: string;
  doi: string | null;
  published_at: string;
  first_seen: string;
  authors: string[];
  org: string | null;
  abstract: string;
  summary: string | null;
  primary_category: string | null;
  secondary_categories: string[];
  relevant?: boolean;
  published_doi: string | null;
  preprint_id: string | null;
  metadata: Record<string, unknown>;
}

export interface Signals {
  published: number;
  preprint: number;
  code: number;
  industry: number;
  rise_ratio: number;
  rise_baseline?: "field_median" | "four_week_mean" | "prior_window_mean" | null;
  star_gain_7d: number;
}

export interface GitHubStarSample {
  date: string;
  stars: number;
}

export interface CodeItem extends Item {
  stars: number | null;
  star_gain_7d: number | null;
}

export interface Scores {
  rise: number;
  diversity: number;
  code_velocity: number;
  volume: number;
  penalty: number;
  total: number;
}

export interface TopicDay {
  date: string;
  category?: string | null;
  secondary_categories?: string[];
  research_question?: string | null;
  result_passages?: Record<string, string>;
  result_review?: string | null;
  rank: number | null;
  item_ids: string[];
  attached_item_ids?: string[];
  count_7d: number;
  signals: Signals;
  scores: Scores;
}

export interface Finding {
  heading: string;
  body: string;
  item_ids: string[];
}

export interface Topic {
  slug: string;
  label: string;
  category: string;
  secondary_categories: string[];
  centroid: number[];
  history: TopicDay[];
  headline: string | null;
  summary: string | null;
  synthesis: string | null;
  findings?: Finding[];
  synthesis_model: string | null;
  synthesized_on: string | null;
  item_one_liners: Record<string, string>;
  related: string[];
}

export interface RankedTopic {
  slug: string;
  rank: number;
  headline: string;
  summary: string;
  synthesis?: string | null;
  findings?: Finding[];
  category: string;
  signals: Signals;
  scores: Scores;
}

export interface RunInfo {
  started: string;
  finished: string;
  status: "ok" | "degraded";
  backfilled: boolean;
  window_days?: number;
  model_cost_usd?: number | null;
  synthesis_model: string;
  source_status: Record<string, "ok" | "partial" | "failed" | "skipped">;
  arxiv_categories?: string[];
  arxiv_mailings?: Record<string, Record<"new" | "cross" | "replacement", number>>;
  notes: string[];
}

export interface Day {
  domain: string;
  date: string;
  ranked: RankedTopic[];
  run: RunInfo;
}

export interface MapData {
  generated_on: string;
  method: "umap";
  points: {
    slug: string;
    label: string;
    headline: string;
    category: string;
    x: number;
    y: number;
    size: number;
    appearances?: number;
    first_ranked: string;
    last_ranked: string;
    months: string[];
    neighbors: string[];
  }[];
}

export interface Attention {
  date: string;
  window_start: string;
  partial: boolean;
  search_calls: number;
  posts_swept: number;
  automated_accounts: number;
  automated_post_share: number;
  hosts: Record<string, { partial: boolean; truncated_days: string[] }>;
  papers: { item_id: string; engagement: number; authors: number }[];
}

export interface SharedItem extends Item {
  engagement: number;
  people: number;
  rankedTopic?: { slug: string; rank: number };
}
