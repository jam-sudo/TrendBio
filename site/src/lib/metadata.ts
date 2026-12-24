import { selectToolNames } from "./tool-names";
import type { Item } from "./types";

export function topicTitle(headline: string, papers: Item[]): string {
  const tools = selectToolNames(papers, 1).map(({ name }) => name)
    .filter(name => !headline.toLowerCase().includes(name.toLowerCase()));
  return `${headline}${tools.length ? ` · ${tools.join(", ")}` : ""} — TrendBio`;
}

export function truncateDescription(description: string): string {
  const text = description.trim().replace(/\s+/g, " ");
  if (text.length <= 160) return text;
  const prefix = text.slice(0, 160);
  const boundary = prefix.lastIndexOf(" ");
  return `${prefix.slice(0, boundary > 0 ? boundary : 159)}…`;
}
