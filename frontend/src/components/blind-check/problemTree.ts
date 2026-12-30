/**
 * 问题树的数据（按文档位置组织，2026-12-24 起）：把违规记录归到它们在文档里的位置上。纯函数，给
 * BlindCheckProblemTree.vue 用；每处问题带不带定位（锚点表）由调用方给。
 *
 * 位置从上到下：文档属性 → 每一节的「页面设置」→ 页眉 → 正文段落 → 页脚 → 文本框 → 其它。
 * 同一段上的几条问题（字体、字号、行距……）挂在同一个位置下面。位置用锚点表里的信息定，没有锚点的记录
 * （没定位上的）退回用记录自己的 story / 段序号 / 节序号。
 */

import type { BlindCheckItemResult, BlindCheckViolation } from "@/api/blindCheck";
import type { AnnotationAnchor } from "@/api/blindCheckAnnotate";
import { actualText, expectedText } from "@/components/blind-check/reportDisplay";

export interface TreeProblem {
  violation: BlindCheckViolation;
  item: BlindCheckItemResult;
  /** 文档里定位到了哪儿；null = 没定位上（预览里标不出来，只能看文字） */
  anchor: AnnotationAnchor | null;
  label: string;
  expected: string;
  actual: string;
}

export type TreeLocationKind = "document" | "section" | "header" | "footer" | "paragraph" | "textbox" | "other";

export interface TreeLocation {
  key: string;
  kind: TreeLocationKind;
  title: string;
  /** 这一段的原文摘录（只有正文段落有） */
  excerpt: string;
  problems: TreeProblem[];
}

/** 位置在文档里的先后 */
const KIND_RANK: Record<TreeLocationKind, number> = {
  document: 0,
  section: 1,
  header: 2,
  paragraph: 3,
  footer: 4,
  textbox: 5,
  other: 6,
};

const STORY_NAME: Record<string, string> = { header: "页眉", footer: "页脚", textbox: "文本框" };

interface Placement {
  kind: TreeLocationKind;
  key: string;
  rank: number[];
}

function placementOf(problem: TreeProblem): Placement {
  const violation = problem.violation;
  const anchor = problem.anchor;
  const story = String(violation.story || anchor?.story || "main");
  const section = violation.section_index ?? anchor?.section_index ?? 0;
  if (anchor?.kind === "document" || story === "document") {
    return { kind: "document", key: "document", rank: [0, 0, 0] };
  }
  if (anchor?.kind === "section" || (story === "main" && !anchor && violation.paragraph_index === null && violation.section_index !== null)) {
    return { kind: "section", key: `section:${section}`, rank: [KIND_RANK.section, section, 0] };
  }
  const part = /^(header|footer)-(\d+)$/.exec(story);
  if (part) {
    const kind = part[1] as "header" | "footer";
    // 同一个页眉部件可能被好几节共用：按第一个用到它的节排
    return { kind, key: `${kind}:${part[2]}`, rank: [KIND_RANK[kind], section, Number(part[2])] };
  }
  const paragraph = anchor?.paragraph_index ?? violation.paragraph_index;
  if (story === "main" && paragraph !== null && paragraph !== undefined) {
    return { kind: "paragraph", key: `paragraph:${paragraph}`, rank: [KIND_RANK.paragraph, paragraph, 0] };
  }
  if (story.startsWith("textbox")) {
    return { kind: "textbox", key: story, rank: [KIND_RANK.textbox, section, Number(story.split("-")[1] || 0)] };
  }
  return { kind: "other", key: "other", rank: [KIND_RANK.other, 0, 0] };
}

/** 摘录：去掉排版记号、压掉多余空白，最多 `max` 个字 */
export function excerptOf(text: string | null | undefined, max = 56): string {
  const flat = (text || "").replace(/[\u0000-\u001f\u200b\u00a0]+/g, " ").replace(/\s+/g, " ").trim();
  return flat.length > max ? `${flat.slice(0, max)}…` : flat;
}

/** 报告没带上的检查项：只填问题树用得到的几个字段（名称、要求、排序） */
function makeFallbackItem(violation: BlindCheckViolation): BlindCheckItemResult {
  return {
    id: violation.item_result_id,
    group_key: violation.group_key,
    item_key: violation.item_key,
    group_label: violation.group_key,
    label: violation.item_key,
    raw: null,
    expected_value: null,
    expected_display: "",
    level: "fatal",
    level_source: "scheme",
    enabled: true,
    status: "failed",
    task_id: "",
    violation_count: 0,
    actual_summary: null,
    coverage_note: null,
    truncated: false,
    sort_order: Number.MAX_SAFE_INTEGER,
    violations: [],
  };
}

function locationTitle(kind: TreeLocationKind, first: BlindCheckViolation): string {
  const label = first.location_label || "";
  switch (kind) {
    case "document":
      return "文档属性";
    case "section":
      return label ? `${label} · 页面设置` : "页面设置";
    case "header":
    case "footer":
      return label || STORY_NAME[kind];
    case "textbox":
      return label || "文本框";
    case "paragraph":
      return label || `第 ${first.paragraph_index ?? "?"} 段`;
    default:
      return "其它位置";
  }
}

/**
 * 把全部违规记录组织成位置列表（文档顺序）。
 * `anchors` 是批注文档的锚点表（按 violation_id 对上记录）；`items` 给检查项的名称与要求值。
 */
export function buildProblemTree(
  items: BlindCheckItemResult[],
  violations: BlindCheckViolation[],
  anchors: AnnotationAnchor[],
): TreeLocation[] {
  const itemById = new Map(items.map((item) => [item.id, item]));
  const anchorById = new Map(anchors.map((anchor) => [anchor.violation_id, anchor]));
  const fallbackItems = new Map<string, BlindCheckItemResult>();
  const placements = new Map<string, { location: TreeLocation; rank: number[]; order: number }>();
  violations.forEach((violation, order) => {
    const item = itemById.get(violation.item_result_id);
    // 检查项不在列表里（报告没带上）：名称退回记录里的 key，要求值写不出来
    const itemLike = item ?? fallbackItems.get(violation.item_result_id) ?? makeFallbackItem(violation);
    if (!item && !fallbackItems.has(violation.item_result_id)) fallbackItems.set(violation.item_result_id, itemLike);
    const problem: TreeProblem = {
      violation,
      item: itemLike,
      anchor: anchorById.get(violation.id) ?? null,
      label: itemLike.label,
      expected: expectedText(itemLike),
      actual: actualText(violation, itemLike),
    };
    const placement = placementOf(problem);
    let placed = placements.get(placement.key);
    if (!placed) {
      placed = {
        location: {
          key: placement.key,
          kind: placement.kind,
          title: "",
          excerpt: placement.kind === "paragraph"
            ? excerptOf(problem.anchor?.spans.map((span) => span.text || "").join("") || violation.excerpt)
            : "",
          problems: [],
        },
        rank: placement.rank,
        order,
      };
      placements.set(placement.key, placed);
    }
    placed.location.problems.push(problem);
  });
  const compareRank = (a: number[], b: number[]): number => {
    for (let index = 0; index < Math.max(a.length, b.length); index += 1) {
      const difference = (a[index] ?? 0) - (b[index] ?? 0);
      if (difference) return difference;
    }
    return 0;
  };
  const locations = Array.from(placements.values())
    .sort((a, b) => compareRank(a.rank, b.rank) || a.order - b.order)
    .map((placed) => placed.location);
  for (const location of locations) {
    // 同一位置上的几条问题：按检查项在报告里的先后，再按文字位置
    location.problems.sort(
      (a, b) => a.item.sort_order - b.item.sort_order || (a.violation.char_start ?? -1) - (b.violation.char_start ?? -1),
    );
    location.title = locationTitle(location.kind, location.problems[0].violation);
  }
  return locations;
}
