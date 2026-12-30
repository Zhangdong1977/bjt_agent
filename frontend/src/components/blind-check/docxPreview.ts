/**
 * 在页面里渲染 docx（docx-preview）并按纸张估算分页。纯 DOM 逻辑，不依赖 Vue；页面组件在 BlindCheckDocumentPreview.vue。
 *
 * docx-preview 把一份 docx 渲染成一页一页的 `<section class="bc-docx">`（宽高、页边距取自节的页面设置），但**不做分页**：
 * 只有分节符、手动分页符、「段前分页」才会断开，其余内容全堆在同一页里、页面被撑得很高。这里的 :func:`paginate`
 * 按每页可用高度（纸张高度 − 上下页边距 − 页眉页脚）把超高的页在块级元素 / 表格行的边界处切开：
 * - 段落、表格行中间不断（Word 会在段落中间换页），所以页数与 Word 可能差一两行，预览里不显示页码；
 * - 段落的外边距算进它占的高度（挪到新的一页之后，第一段的上边距、最后一段的下边距都留在页里）；
 * - 表格跨页时按行切，新的一页上是同一张表的后半截（列宽照抄）；
 * - 页眉页脚每一页都带上（Word 默认每页都有）；
 * - 分栏的节不切。
 */
import { renderAsync } from "docx-preview";
import type { Options } from "docx-preview";

/** docx-preview 用的类名前缀：渲染出来的元素都带 `bc-docx` */
export const DOCX_CLASS = "bc-docx";

const RENDER_OPTIONS: Partial<Options> = {
  className: DOCX_CLASS,
  inWrapper: true,
  // 纸张宽高要照写：分页要靠每页的可用高度
  ignoreWidth: false,
  ignoreHeight: false,
  ignoreFonts: false,
  breakPages: true,
  // Word 存盘时记下的「上次分页位置」不用：docx-preview 会在那里把一个段落切成两半，带编号的段落会被当成两项重新编号
  ignoreLastRenderedPageBreak: true,
  renderHeaders: true,
  renderFooters: true,
  renderFootnotes: true,
  renderEndnotes: true,
  renderChanges: false,
  // 批注不用 docx-preview 自带的渲染：问题位置靠文档里的定位书签（_bc12a / _bc12b），批注内容在页面右侧自己画
  renderComments: false,
  renderAltChunks: false,
  useBase64URL: true,
  experimental: true,
  debug: false,
  trimXmlDeclaration: true,
  hideWrapperOnPrint: false,
};

/** 把 docx 渲染进 `host`（会清空它），样式写进 `styleHost`。 */
export async function renderDocx(blob: Blob, host: HTMLElement, styleHost: HTMLElement): Promise<void> {
  await renderAsync(blob, host, styleHost, RENDER_OPTIONS);
}

interface Atom {
  /** 这一块内容（普通块级元素，或表格的一行） */
  element: HTMLElement;
  /** 在这一页里占掉的竖向范围（相对页顶，含自己的外边距） */
  start: number;
  end: number;
  /** 来自哪个 `<article>`（一页里可能有几个：连续分节） */
  article: HTMLElement;
  table?: HTMLTableElement;
}

function isNotes(element: Element): boolean {
  // 脚注 / 尾注区（docx-preview 渲染在页尾）：只该出现在最后一页，不跟着每页复制
  return /footnotes|endnotes/i.test(String((element as HTMLElement).className || ""));
}

function outerHeight(element: Element): number {
  const style = getComputedStyle(element);
  return element.getBoundingClientRect().height + (parseFloat(style.marginTop) || 0) + (parseFloat(style.marginBottom) || 0);
}

/**
 * 给超高的页估算分页。返回新切出来的页数。
 * 调用前 `host` 必须已经在页面上排好版（要量高度）。
 */
export function paginate(host: HTMLElement): number {
  let made = 0;
  const pages = Array.from(host.querySelectorAll<HTMLElement>(`section.${DOCX_CLASS}`));
  for (const page of pages) {
    const articles = Array.from(page.querySelectorAll<HTMLElement>(":scope > article"));
    if (articles.length === 0) continue;
    const style = getComputedStyle(page);
    // 页眉、页脚占掉的高度（它们和 article 一样是页面的直接子元素；flex 布局里外边距不折叠）
    const fixed = Array.from(page.children)
      .filter((child) => !articles.includes(child as HTMLElement) && !isNotes(child))
      .reduce((sum, child) => sum + outerHeight(child), 0);
    const available =
      (parseFloat(style.minHeight) || 0) - (parseFloat(style.paddingTop) || 0) - (parseFloat(style.paddingBottom) || 0) - fixed;
    if (available <= 0) continue;
    const contentHeight = articles.reduce((sum, article) => sum + article.getBoundingClientRect().height, 0);
    if (contentHeight <= available + 1) continue;
    // 分栏的节：块的高矮不按文档顺序排，这里切不了
    if (articles.some((article) => (parseFloat(getComputedStyle(article).columnCount) || 1) > 1)) continue;

    const pageTop = page.getBoundingClientRect().top;
    const atoms: Atom[] = [];
    for (const article of articles) {
      for (const child of Array.from(article.children) as HTMLElement[]) {
        const rect = child.getBoundingClientRect();
        const table = child.tagName === "TABLE" ? (child as HTMLTableElement) : null;
        if (table && table.rows.length > 2) {
          // 表格按行切（行没有外边距）。表头 / 表尾 / 标题跟着每一页复制，所以只切表体的行，
          // 每一行都按「自己 + 复制过去的那些」算高度
          const skeleton = Array.from(table.children)
            .filter((child) => /^(COL|CAPTION|THEAD|TFOOT)$/i.test(child.tagName))
            .reduce((sum, child) => sum + child.getBoundingClientRect().height, 0);
          for (const row of Array.from(table.rows)) {
            if (/^(THEAD|TFOOT)$/i.test(row.parentElement?.tagName ?? "")) continue;
            const rowRect = row.getBoundingClientRect();
            atoms.push({ element: row, start: rowRect.top - pageTop, end: rowRect.bottom - pageTop + skeleton, article, table });
          }
        } else {
          const childStyle = getComputedStyle(child);
          atoms.push({
            element: child,
            start: rect.top - pageTop - (parseFloat(childStyle.marginTop) || 0),
            end: rect.bottom - pageTop + (parseFloat(childStyle.marginBottom) || 0),
            article,
          });
        }
      }
    }
    // 贪心分组：从一块的顶上算起，下一块伸出了可用高度就另起一页（自己就比一页高的块独占一页，让它溢出）
    const groups: Atom[][] = [];
    let base = Number.NaN;
    for (const atom of atoms) {
      if (groups.length === 0 || (!Number.isNaN(base) && atom.end - base > available)) {
        groups.push([]);
        base = atom.start;
      }
      groups[groups.length - 1].push(atom);
    }

    // 页眉在第一个 article 之前、页脚在最后：新页照原页的次序复制它们
    const children = Array.from(page.children);
    const firstArticle = children.indexOf(articles[0]);
    const before = children.slice(0, firstArticle).filter((child) => !isNotes(child));
    const after = children.slice(firstArticle + 1).filter((child) => !articles.includes(child as HTMLElement) && !isNotes(child));
    let anchor: HTMLElement = page;
    groups.forEach((group, number) => {
      if (number === 0) return; // 第一组留在原来的页里，后面几组的块挪走即可
      const copy = page.cloneNode(false) as HTMLElement;
      for (const child of before) copy.appendChild(child.cloneNode(true));
      const articlesInCopy = new Map<HTMLElement, HTMLElement>();
      const tablesInCopy = new Map<HTMLTableElement, HTMLTableElement>();
      const bodyFor = new Map<HTMLTableElement, HTMLElement>();
      for (const atom of group) {
        let container = articlesInCopy.get(atom.article);
        if (!container) {
          container = document.createElement("article");
          for (const attribute of atom.article.attributes) container.setAttribute(attribute.name, attribute.value);
          copy.appendChild(container);
          articlesInCopy.set(atom.article, container);
        }
        if (atom.table) {
          let table = tablesInCopy.get(atom.table);
          if (!table) {
            table = atom.table.cloneNode(false) as HTMLTableElement;
            for (const child of Array.from(atom.table.children)) {
              if (/^(COLGROUP|COL|CAPTION|THEAD|TFOOT)$/i.test(child.tagName)) table.appendChild(child.cloneNode(true));
            }
            container.appendChild(table);
            tablesInCopy.set(atom.table, table);
          }
          // 挪过来的行放进一个新的表体里（排在复制过来的表尾之前），不和复制过来的表头行混在一起
          if (!bodyFor.has(table)) {
            const body = document.createElement("tbody");
            const foot = table.querySelector(":scope > tfoot");
            if (foot) foot.before(body);
            else table.appendChild(body);
            bodyFor.set(table, body);
          }
          bodyFor.get(table)!.appendChild(atom.element);
        } else {
          container.appendChild(atom.element);
        }
      }
      for (const child of after) copy.appendChild(child.cloneNode(true));
      anchor.after(copy);
      anchor = copy;
      made += 1;
    });
  }
  return made;
}
