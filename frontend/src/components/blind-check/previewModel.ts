/**
 * 批注文档预览的模型：渲染 docx → 估算分页 → 按文档里的定位书签建索引 → 高亮 / 选中 / 命中测试。
 * 纯 DOM，不依赖 Vue；页面组件在 BlindCheckDocumentPreview.vue，跟文档内容有关的高亮样式（::highlight）在这里注入。
 *
 * 位置从哪来：批注文档里每处问题两头各有一个隐藏书签（`_bc12a` 在违规文字前、`_bc12b` 在它后，见后端
 * services/blind_check_anchors.py），docx-preview 把书签起点渲染成 `<span id="_bc12a">`——两个 span 之间的内容
 * 就是要高亮的文字。页眉页脚每页渲染一遍，里面的书签同名出现多次，每一处都算。
 *
 * 高亮用 CSS Custom Highlight API（Chrome / Edge 105+、Safari 17.2+、Firefox 140+）：不改渲染出来的 DOM，
 * 滚动时只量位置。不支持的浏览器只保留「选中处描框 + 跳转」，不画全部问题的高亮。
 *
 * 缩放用 transform: scale（不用 CSS zoom：老版本 Chrome 的 getBoundingClientRect 不算 zoom，滚动位置会对不上）。
 * 变换不影响布局，所以外面垫一个定高的元素撑出滚动条。
 */
import type { AnnotationAnchor } from "@/api/blindCheckAnnotate";
import { DOCX_CLASS, paginate, renderDocx } from "@/components/blind-check/docxPreview";

export interface PreviewSpan {
  range: Range;
  /** 没有文字的定位点放进去的标记元素；有文字的区间没有 */
  marker: HTMLElement | null;
  /** 所在页的序号 */
  page: number;
  /** 以下都是内容坐标（相对滚动内容左上角的 px，跟着缩放）；量高度（:func:`AnnotatedPreview.measure`）时更新 */
  top: number;
  bottom: number;
  left: number;
  right: number;
}

export interface PreviewEntry {
  anchor: AnnotationAnchor;
  /** 有文字的区间（一处问题可能有好几处） */
  spans: PreviewSpan[];
  /** 没有文字的定位点（空段落等）：只有位置，圈不出东西 */
  points: PreviewSpan[];
  /** 这处问题落在哪些页；节级 / 文档级问题是要加框的那些页 */
  pages: Set<number>;
  /** 在文档顺序里的位置：第一处的顶 */
  top: number;
  /** 最后一处的底 */
  bottom: number;
}

/** 高亮组的名字（样式表里 `::highlight(bc-text)`），后注册的画在上面 */
export const HL_PARAGRAPH = "bc-paragraph";
export const HL_TEXT = "bc-text";
export const HL_HOVER = "bc-hover";
export const HL_SELECTED = "bc-selected";
/** 加了框的页 / 闪一下的框 / 没有文字的定位点 的类名（样式在 BlindCheckDocumentPreview.vue 的全局样式里） */
export const FLAG_CLASS = "bc-flagged";
export const FLASH_CLASS = "bc-flash";
export const POINT_CLASS = "bc-point";
export const POINT_SELECTED_CLASS = "bc-point-selected";

const STYLE_ID = "bc-preview-styles";
/** docx-preview 给页面外层留的左右留白（它的 .docx-wrapper padding: 30px） */
const WRAPPER_PADDING = 30;
/** 「跳到这里」之后目标离滚动区顶部的距离（占可视高度的比例） */
const REVEAL_OFFSET = 0.28;
/** 判定「在视野里」时上下各放宽多少（占可视高度的比例） */
const VISIBLE_MARGIN = 0.5;

function ensureStyles(): void {
  if (document.getElementById(STYLE_ID)) return;
  const style = document.createElement("style");
  style.id = STYLE_ID;
  style.textContent = `
::highlight(${HL_PARAGRAPH}) { background-color: rgba(255, 186, 8, 0.24); }
::highlight(${HL_TEXT}) { background-color: rgba(255, 170, 0, 0.48); }
::highlight(${HL_HOVER}) { background-color: rgba(255, 111, 0, 0.62); }
::highlight(${HL_SELECTED}) { background-color: rgba(213, 48, 48, 0.58); }
`;
  document.head.appendChild(style);
}

function pageOf(node: Node): HTMLElement | null {
  const element = node.nodeType === Node.ELEMENT_NODE ? (node as Element) : node.parentElement;
  return element ? element.closest(`section.${DOCX_CLASS}`) : null;
}

export class AnnotatedPreview {
  /** 每处能定位的问题一条，键是 violation_id */
  readonly entries = new Map<string, PreviewEntry>();
  /** 问题在文档里的先后（量高度后排好） */
  sequence: string[] = [];
  selectedId: string | null = null;
  zoom = 1;
  /** 用户选了「适合宽度」：容器变宽变窄时自动重新缩放 */
  autoFit = true;

  /** 滚动时「当前对准的问题」变了 */
  onActiveChange: ((id: string | null) => void) | null = null;
  /** 滚动 / 缩放后视野里的问题变了 */
  onVisibleChange: ((ids: string[]) => void) | null = null;

  private readonly body: HTMLElement;
  private readonly sizer: HTMLElement;
  private readonly pages: HTMLElement[] = [];
  /** 每一页属于第几节（docx 的节序号，0 起） */
  private readonly pageSection: number[] = [];
  private readonly supportsHighlight = typeof Highlight !== "undefined" && typeof CSS !== "undefined" && !!CSS.highlights;
  private spans: PreviewSpan[] = [];
  private readonly order = new Map<string, number>();
  private observer: ResizeObserver | null = null;
  private frame = 0;
  private hoverFrame = 0;
  private disposed = false;
  private hoverId: string | null = null;
  private activeId: string | null = null;

  private constructor(body: HTMLElement, sizer: HTMLElement) {
    this.body = body;
    this.sizer = sizer;
  }

  /** 渲染一份批注文档。`host` 是滚动容器（必须已经挂在页面上：分页要量高度），调用方负责先把之前的实例 :func:`dispose` 掉。 */
  static async open(host: HTMLElement, blob: Blob, anchors: AnnotationAnchor[]): Promise<AnnotatedPreview> {
    ensureStyles();
    host.textContent = "";
    // docx-preview 的样式表单独放：它会清空「样式容器」，不能和内容用同一个元素
    const styleHost = document.createElement("div");
    styleHost.className = "bc-preview-styles";
    const sizer = document.createElement("div");
    sizer.className = "bc-preview-sizer";
    const body = document.createElement("div");
    body.className = "bc-preview-body";
    sizer.appendChild(body);
    host.append(styleHost, sizer);
    const preview = new AnnotatedPreview(body, sizer);
    await renderDocx(blob, body, styleHost);
    // 渲染期间容器被换掉了（调用方又渲染了一份、或者已经销毁）：这一份作废，别往已经摘下来的元素上挂监听
    if (preview.disposed || !sizer.isConnected) return preview;
    paginate(body);
    preview.pages.push(...Array.from(body.querySelectorAll<HTMLElement>(`section.${DOCX_CLASS}`)));
    preview.tagPages();
    preview.index(anchors);
    preview.listen();
    preview.fitWidth();
    return preview;
  }

  get pageCount(): number {
    return this.pages.length;
  }

  private tagPages(): void {
    let section = 0;
    this.pages.forEach((page, number) => {
      page.dataset.bcPage = String(number);
      this.pageSection[number] = section;
      // docx-preview 把每一节放进单独的一页；保险起见按页里的 article 数累加
      section += page.querySelectorAll(":scope > article").length || 1;
    });
  }

  private index(anchors: AnnotationAnchor[]): void {
    const byId = new Map<string, HTMLElement[]>();
    for (const element of this.body.querySelectorAll<HTMLElement>("[id^='_bc']")) {
      const list = byId.get(element.id);
      if (list) list.push(element);
      else byId.set(element.id, [element]);
    }
    const allRanges: Record<string, Range[]> = { [HL_PARAGRAPH]: [], [HL_TEXT]: [] };
    anchors.forEach((anchor, number) => {
      const entry: PreviewEntry = { anchor, spans: [], points: [], pages: new Set(), top: 0, bottom: 0 };
      this.entries.set(anchor.violation_id, entry);
      this.order.set(anchor.violation_id, number);
      for (const span of anchor.spans) {
        const starts = byId.get(span.start);
        const ends = byId.get(span.end);
        if (!starts || !ends) continue;
        for (const start of starts) {
          const page = pageOf(start);
          // 页眉页脚同名书签每页一份：终点要在同一页里找
          const end =
            (page ? page.querySelector(`[id='${span.end}']`) : null) ??
            ends.find((one) => start.compareDocumentPosition(one) & Node.DOCUMENT_POSITION_FOLLOWING);
          if (!end) continue;
          const range = document.createRange();
          range.setStartBefore(start);
          range.setEndBefore(end);
          const pageNumber = page?.dataset.bcPage === undefined ? -1 : Number(page.dataset.bcPage);
          if (pageNumber >= 0) entry.pages.add(pageNumber);
          const placed: PreviewSpan = { range, marker: null, page: pageNumber, top: 0, bottom: 0, left: 0, right: 0 };
          if (start.nextElementSibling === end) {
            // 没有文字：放一个看得见的点，点得到、也量得出位置
            const point = document.createElement("span");
            point.className = POINT_CLASS;
            range.insertNode(point);
            placed.marker = point;
            entry.points.push(placed);
          } else {
            entry.spans.push(placed);
            allRanges[anchor.kind === "paragraph" ? HL_PARAGRAPH : HL_TEXT].push(range);
          }
          this.spans.push(placed);
        }
      }
      if (anchor.kind === "section") {
        this.pageSection.forEach((section, number) => {
          if (section === anchor.section_index) entry.pages.add(number);
        });
      }
      if (anchor.kind === "document" && this.pages.length) entry.pages.add(0);
    });
    this.highlight(HL_PARAGRAPH, allRanges[HL_PARAGRAPH]);
    this.highlight(HL_TEXT, allRanges[HL_TEXT]);
  }

  // ---- 高亮 ----

  private highlight(name: string, ranges: Range[]): void {
    if (!this.supportsHighlight) return;
    const set = new Highlight();
    for (const range of ranges) set.add(range);
    CSS.highlights.set(name, set);
  }

  private rangesOf(id: string | null): Range[] {
    const entry = id ? this.entries.get(id) : undefined;
    return entry ? entry.spans.map((span) => span.range) : [];
  }

  private refreshHighlights(): void {
    this.highlight(HL_SELECTED, this.rangesOf(this.selectedId));
    this.highlight(HL_HOVER, this.rangesOf(this.hoverId === this.selectedId ? null : this.hoverId));
  }

  // ---- 量位置 ----

  /** 重新量每处问题在滚动内容里的位置，并按新高度撑开滚动区（缩放、容器尺寸、字体和图片加载之后都要量）。 */
  measure(): void {
    if (this.disposed) return;
    const bodyRect = this.body.getBoundingClientRect();
    this.sizer.style.height = `${Math.ceil(this.body.offsetHeight * this.zoom)}px`;
    const pageTops = this.pages.map((page) => page.getBoundingClientRect().top - bodyRect.top);
    for (const span of this.spans) {
      const rect = (span.marker ?? span.range).getBoundingClientRect();
      span.top = rect.top - bodyRect.top;
      span.bottom = rect.bottom - bodyRect.top;
      span.left = rect.left - bodyRect.left;
      span.right = rect.right - bodyRect.left;
    }
    for (const entry of this.entries.values()) {
      const all = [...entry.spans, ...entry.points];
      let top = Number.POSITIVE_INFINITY;
      let bottom = 0;
      for (const span of all) {
        top = Math.min(top, span.top);
        bottom = Math.max(bottom, span.bottom);
      }
      for (const page of entry.pages) top = Math.min(top, pageTops[page]);
      entry.top = Number.isFinite(top) ? top : 0;
      entry.bottom = bottom;
    }
    this.sequence = Array.from(this.entries.keys()).sort(
      (a, b) => this.entries.get(a)!.top - this.entries.get(b)!.top || this.order.get(a)! - this.order.get(b)!,
    );
    this.updateActive();
  }

  private scheduleMeasure(): void {
    if (this.frame || this.disposed) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      this.measure();
    });
  }

  /** 把当前的「对准的那处」和「视野里的问题」再通知一遍（回调是渲染完才挂上的，第一次通知已经过去了）。 */
  notify(): void {
    this.onActiveChange?.(this.activeId);
    this.onVisibleChange?.(this.visibleIds());
  }

  /** 滚动内容里，视线对准的那一条（离顶部 28% 处） */
  private focusLine(): number {
    return this.host.scrollTop + this.host.clientHeight * REVEAL_OFFSET;
  }

  private get host(): HTMLElement {
    return this.sizer.parentElement as HTMLElement;
  }

  private updateActive(): void {
    const line = this.focusLine();
    let active: string | null = null;
    let best = Number.POSITIVE_INFINITY;
    for (const id of this.sequence) {
      const entry = this.entries.get(id)!;
      const distance = line < entry.top ? entry.top - line : line > entry.bottom ? line - entry.bottom : 0;
      if (distance < best) {
        best = distance;
        active = id;
      }
    }
    if (active === this.activeId) return;
    this.activeId = active;
    this.onActiveChange?.(active);
    this.onVisibleChange?.(this.visibleIds());
  }

  /** 视野里（上下各放宽半个屏）的问题，按文档顺序 */
  visibleIds(): string[] {
    const top = this.host.scrollTop - this.host.clientHeight * VISIBLE_MARGIN;
    const bottom = this.host.scrollTop + this.host.clientHeight * (1 + VISIBLE_MARGIN);
    return this.sequence.filter((id) => {
      const entry = this.entries.get(id)!;
      return [...entry.spans, ...entry.points].some((span) => span.bottom >= top && span.top <= bottom);
    });
  }

  // ---- 缩放 ----

  setZoom(zoom: number, autoFit = false): void {
    this.autoFit = autoFit;
    this.zoom = Math.min(2.5, Math.max(0.2, zoom));
    // 变换不影响布局：宽度按缩放前的尺寸给，内容正好铺满滚动区
    this.body.style.width = `${this.host.clientWidth / this.zoom}px`;
    this.body.style.transform = this.zoom === 1 ? "" : `scale(${this.zoom})`;
    this.measure();
    this.onVisibleChange?.(this.visibleIds());
  }

  /** 页面宽度铺满滚动区 */
  fitWidth(): void {
    const page = this.pages[0];
    if (!page) return;
    const natural = page.getBoundingClientRect().width / this.zoom;
    this.setZoom((this.host.clientWidth - 16) / (natural + WRAPPER_PADDING * 2), true);
  }

  // ---- 选中 / 跳转 ----

  /** 选中一处问题：高亮换成选中色，节级 / 文档级的给所在页加框；`scroll` 为真时滚到它那里。 */
  select(id: string | null, scroll = true): void {
    this.selectedId = id && this.entries.has(id) ? id : null;
    this.refreshHighlights();
    for (const page of this.pages) {
      page.classList.remove(FLAG_CLASS);
      delete page.dataset.bcFlag;
    }
    for (const span of this.spans) span.marker?.classList.toggle(POINT_SELECTED_CLASS, false);
    if (!this.selectedId) return;
    const entry = this.entries.get(this.selectedId)!;
    // 没有文字的定位点（空段落、节首）：高亮画不上，给那个点换选中色
    for (const point of entry.points) point.marker?.classList.toggle(POINT_SELECTED_CLASS, true);
    if (entry.anchor.kind === "section" || entry.anchor.kind === "document") {
      const text = entry.anchor.kind === "section" ? "本节页面设置有问题" : "文档属性有问题";
      for (const number of entry.pages) {
        this.pages[number].classList.add(FLAG_CLASS);
        this.pages[number].dataset.bcFlag = text;
      }
    }
    if (scroll) this.reveal(entry);
  }

  private reveal(entry: PreviewEntry): void {
    const first = [...entry.spans, ...entry.points].sort((a, b) => a.top - b.top)[0];
    const bodyTop = this.body.getBoundingClientRect().top;
    const pageTop = entry.pages.size
      ? Math.min(...Array.from(entry.pages, (number) => this.pages[number].getBoundingClientRect().top)) - bodyTop
      : 0;
    const top = first ? first.top : pageTop;
    this.scrollTo(Math.max(0, top - this.host.clientHeight * REVEAL_OFFSET));
    this.flash(first);
  }

  /** 跳到滚动内容的某处（用户系统设了「减少动态效果」时不做平滑滚动） */
  private scrollTo(top: number): void {
    const reduced = typeof matchMedia !== "undefined" && matchMedia("(prefers-reduced-motion: reduce)").matches;
    this.host.scrollTo({ top, behavior: reduced ? "auto" : "smooth" });
  }

  /** 在选中处描一个框，闪两下（跳转之后帮人找到位置） */
  private flash(span: PreviewSpan | undefined): void {
    this.body.querySelectorAll(`.${FLASH_CLASS}`).forEach((one) => one.remove());
    if (!span) return;
    const bodyRect = this.body.getBoundingClientRect();
    const rect = (span.marker ?? span.range).getBoundingClientRect();
    const ring = document.createElement("div");
    ring.className = FLASH_CLASS;
    // 框放在内容里：内容坐标（已经缩放过的 px）换算回内容自己的尺寸
    ring.style.left = `${(rect.left - bodyRect.left) / this.zoom - 3}px`;
    ring.style.top = `${(rect.top - bodyRect.top) / this.zoom - 3}px`;
    ring.style.width = `${rect.width / this.zoom + 6}px`;
    ring.style.height = `${Math.max(rect.height / this.zoom, 14) + 6}px`;
    this.body.appendChild(ring);
    window.setTimeout(() => ring.remove(), 1800);
  }

  // ---- 命中测试 ----

  /** 页面上某个点落在哪些问题上（按文档顺序）。 */
  hitTest(clientX: number, clientY: number): string[] {
    const point = this.caretAt(clientX, clientY);
    // 量好的矩形是内容坐标（不随滚动变）：视口坐标先换算过去
    const bodyRect = this.body.getBoundingClientRect();
    const x = clientX - bodyRect.left;
    const y = clientY - bodyRect.top;
    const hits = this.sequence.filter((id) =>
      [...this.entries.get(id)!.spans, ...this.entries.get(id)!.points].some(
        (span) => inRect(span, x, y) && (!point || span.marker || span.range.isPointInRange(point.startContainer, point.startOffset)),
      ),
    );
    // 圈住了具体文字的（字体、字号这几处字）排在整段 / 整节的前面：同一个字上点一下，先选最具体的那条
    const specific = (id: string): boolean => {
      const kind = this.entries.get(id)!.anchor.kind;
      return kind === "text" || kind === "header" || kind === "footer";
    };
    return hits.filter(specific).concat(hits.filter((id) => !specific(id)));
  }

  private caretAt(clientX: number, clientY: number): Range | null {
    const doc = this.host.ownerDocument;
    const direct = doc.caretRangeFromPoint?.(clientX, clientY);
    if (direct) return direct;
    const position = doc.caretPositionFromPoint?.(clientX, clientY);
    if (!position) return null;
    const range = doc.createRange();
    range.setEnd(position.offsetNode, position.offset);
    return range;
  }

  /** 当前选中处的前一处 / 后一处（`step` = -1 / 1）；没选中时给第一处 / 最后一处；到头了给 null */
  neighbor(step: number): string | null {
    const current = this.selectedId ? this.sequence.indexOf(this.selectedId) : -1;
    const next = current + (step > 0 ? (this.selectedId ? 1 : 0) : -1);
    return this.sequence[next] ?? null;
  }

  // ---- 事件 ----

  private readonly onScroll = (): void => {
    if (this.frame || this.disposed) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      this.updateActive();
      this.onVisibleChange?.(this.visibleIds());
    });
  };

  /** 鼠标下面是哪处问题：悬停高亮 + 手形光标；每帧最多算一次（上千个区间逐个判定） */
  private readonly onPointerMove = (event: Event): void => {
    const { clientX, clientY } = event as MouseEvent;
    if (this.hoverFrame || this.disposed) return;
    this.hoverFrame = requestAnimationFrame(() => {
      this.hoverFrame = 0;
      const id = this.disposed ? null : this.hitTest(clientX, clientY)[0] ?? null;
      if (id !== this.hoverId) {
        this.hoverId = id;
        this.refreshHighlights();
      }
      this.body.style.cursor = id ? "pointer" : "";
    });
  };

  private readonly onPointerLeave = (): void => {
    if (this.hoverId === null) return;
    this.hoverId = null;
    this.refreshHighlights();
    this.body.style.cursor = "";
  };

  /** 图片是异步解码的：加载完版面会动，重量一次 */
  private readonly onLoad = (): void => {
    this.scheduleMeasure();
  };

  private readonly onResize = (): void => {
    if (this.autoFit) this.fitWidth();
    else this.setZoom(this.zoom, false);
  };

  private listen(): void {
    this.host.addEventListener("scroll", this.onScroll, { passive: true });
    this.body.addEventListener("mousemove", this.onPointerMove);
    this.body.addEventListener("mouseleave", this.onPointerLeave);
    this.body.addEventListener("load", this.onLoad, true);
    if (typeof ResizeObserver !== "undefined") {
      this.observer = new ResizeObserver(this.onResize);
      this.observer.observe(this.host);
    }
    // 字体换进来版面也会动
    void document.fonts?.ready.then(() => this.scheduleMeasure());
    window.setTimeout(() => this.scheduleMeasure(), 400);
    window.setTimeout(() => this.scheduleMeasure(), 1500);
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    const host = this.host;
    if (this.frame) cancelAnimationFrame(this.frame);
    if (this.hoverFrame) cancelAnimationFrame(this.hoverFrame);
    this.observer?.disconnect();
    host?.removeEventListener("scroll", this.onScroll);
    this.body.removeEventListener("mousemove", this.onPointerMove);
    this.body.removeEventListener("mouseleave", this.onPointerLeave);
    this.body.removeEventListener("load", this.onLoad, true);
    if (this.supportsHighlight) {
      for (const name of [HL_PARAGRAPH, HL_TEXT, HL_HOVER, HL_SELECTED]) CSS.highlights.delete(name);
    }
    // 先摘掉监听再清容器：清容器会触发 body 上的 load 之类的事件
    host?.querySelector(".bc-preview-sizer")?.remove();
    host?.querySelector(".bc-preview-styles")?.remove();
    this.entries.clear();
    this.spans = [];
    this.sequence = [];
    this.pages.length = 0;
  }
}

function inRect(span: PreviewSpan, x: number, y: number): boolean {
  // 文字行之间、行的左右两端留一点余量，鼠标压在线上也算
  return x >= span.left - 2 && x <= span.right + 2 && y >= span.top - 1 && y <= span.bottom + 1;
}
