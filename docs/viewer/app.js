/**
 * MUP Commercial Documentation Reader - Application Engine
 * Multi-Workspace Architecture with Folder Switcher, Dynamic Local Folder Picker & Folder Memory
 */

(function () {
  "use strict";

  // Workspaces Registry
  const initialWorkspaces = (window.DOCS_WORKSPACES && window.DOCS_WORKSPACES.workspaces)
    ? window.DOCS_WORKSPACES.workspaces
    : { "default": window.DOCS_DATA };

  const savedWorkspaceId = localStorage.getItem("mup_docs_active_workspace");
  const defaultWsId = (savedWorkspaceId && initialWorkspaces[savedWorkspaceId])
    ? savedWorkspaceId
    : ((window.DOCS_WORKSPACES && window.DOCS_WORKSPACES.default_workspace) || Object.keys(initialWorkspaces)[0]);

  const state = {
    workspaces: initialWorkspaces,
    activeWorkspaceId: defaultWsId,
    currentDocId: "",
    theme: localStorage.getItem("mup_docs_theme") || "light",
    fontSizeIndex: parseInt(localStorage.getItem("mup_docs_fontsize") || "1"),
    focusMode: false,
    searchQuery: "",
    selectedSearchResult: 0,
    searchResults: []
  };

  // Sync active workspace data
  window.DOCS_DATA = state.workspaces[state.activeWorkspaceId];

  const fontSizes = ["14px", "15px", "17px", "19px"];

  // Initialize
  document.addEventListener("DOMContentLoaded", () => {
    if (!window.DOCS_WORKSPACES && !window.DOCS_DATA) {
      const body = document.getElementById("markdownBody");
      if (body) {
        body.innerHTML = `<div style="padding:48px;max-width:760px;line-height:1.8;font-family:var(--font-sans)">
          <h2>未找到文档索引</h2>
          <p>缺少 <code>docs/viewer/docs-data.js</code>。请先运行仓库根目录的
          <code>启动文档阅读器.bat</code>，或手动执行：</p>
          <pre style="background:#f5f5f5;padding:12px;border-radius:6px">py -3.11 docs/viewer/build_data.py</pre>
          <p>生成索引后刷新本页即可。</p>
        </div>`;
      }
      return;
    }
    initTheme();
    initFontSize();
    initMermaid();
    initWorkspaceSelector();
    initSidebar();
    initRouter();
    initSearch();
    initHeaderTools();
    initDynamicFolderPicker();
  });

  // Workspace Management
  function initWorkspaceSelector() {
    const btn = document.getElementById("workspaceBtn");
    const dropdown = document.getElementById("workspaceDropdown");
    if (!btn || !dropdown) return;

    updateWorkspaceButton();
    renderWorkspaceDropdownList();

    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      dropdown.classList.toggle("open");
    });

    document.addEventListener("click", (e) => {
      if (!dropdown.contains(e.target) && e.target !== btn) {
        dropdown.classList.remove("open");
      }
    });

    // Custom folder trigger
    document.getElementById("openCustomFolderBtn")?.addEventListener("click", () => {
      dropdown.classList.remove("open");
      document.getElementById("folderPickerInput")?.click();
    });
  }

  function updateWorkspaceButton() {
    const ws = state.workspaces[state.activeWorkspaceId];
    if (!ws) return;
    const nameEl = document.getElementById("currentWorkspaceName");
    const badgeEl = document.getElementById("currentWorkspaceBadge");
    if (nameEl) nameEl.innerText = ws.name;
    if (badgeEl) badgeEl.innerText = ws.badge || `${ws.total_docs} 篇`;
  }

  function renderWorkspaceDropdownList() {
    const list = document.getElementById("workspaceList");
    if (!list) return;

    let html = "";
    Object.values(state.workspaces).forEach(ws => {
      const isActive = ws.id === state.activeWorkspaceId;
      html += `<div class="ws-dropdown-item ${isActive ? "active" : ""}" onclick="window.app.switchWorkspace('${ws.id}')">
        <div class="ws-item-left">
          <span class="ws-icon">${isActive ? "✓" : "📁"}</span>
          <span style="font-weight:${isActive ? "600" : "normal"}">${ws.name}</span>
        </div>
        <span class="ws-badge">${ws.badge || ws.total_docs + " 篇"}</span>
      </div>`;
    });
    list.innerHTML = html;

    renderRecentWorkspacesList();
  }

  function renderRecentWorkspacesList() {
    const recentList = document.getElementById("recentList");
    const recentHeader = document.getElementById("recentHeader");
    if (!recentList) return;

    const recents = getRecentWorkspaces();
    if (recents.length === 0) {
      if (recentHeader) recentHeader.style.display = "none";
      recentList.innerHTML = "";
      return;
    }

    if (recentHeader) recentHeader.style.display = "block";
    let html = "";
    recents.forEach(r => {
      html += `<div class="ws-recent-item" onclick="window.app.switchWorkspace('${r.id}')">
        <div>
          <div style="font-weight:500;">${r.name}</div>
          <div class="ws-recent-path">${r.path}</div>
        </div>
        <span style="font-size:10px; color:var(--text-dim);">${r.badge || ""}</span>
      </div>`;
    });
    recentList.innerHTML = html;
  }

  function getRecentWorkspaces() {
    try {
      return JSON.parse(localStorage.getItem("mup_docs_recent_workspaces") || "[]");
    } catch {
      return [];
    }
  }

  function saveRecentWorkspace(ws) {
    let recents = getRecentWorkspaces().filter(r => r.id !== ws.id);
    recents.unshift({
      id: ws.id,
      name: ws.name,
      path: ws.path || ws.name,
      badge: ws.badge || `${ws.total_docs} 篇`,
      timestamp: Date.now()
    });
    recents = recents.slice(0, 8); // Keep last 8
    localStorage.setItem("mup_docs_recent_workspaces", JSON.stringify(recents));
  }

  function switchWorkspace(workspaceId) {
    if (!state.workspaces[workspaceId]) return;

    state.activeWorkspaceId = workspaceId;
    window.DOCS_DATA = state.workspaces[workspaceId];
    localStorage.setItem("mup_docs_active_workspace", workspaceId);
    saveRecentWorkspace(window.DOCS_DATA);

    document.getElementById("workspaceDropdown")?.classList.remove("open");
    updateWorkspaceButton();
    renderWorkspaceDropdownList();

    // Re-render sidebar navigation for new workspace
    initSidebar();

    // Determine target doc (last viewed doc in this workspace or first doc)
    const lastDoc = localStorage.getItem(`mup_docs_last_doc_${workspaceId}`);
    const targetDoc = (lastDoc && window.DOCS_DATA.docs[lastDoc]) ? lastDoc : window.DOCS_DATA.order[0];

    navigateTo(targetDoc);
  }

  // Dynamic Folder Picker (HTML5 File System / Directory Input)
  function initDynamicFolderPicker() {
    const input = document.getElementById("folderPickerInput");
    if (!input) return;

    input.addEventListener("change", async (e) => {
      const files = Array.from(e.target.files);
      const mdFiles = files.filter(f => f.name.endsWith(".md"));

      if (mdFiles.length === 0) {
        alert("所选文件夹中未发现任何 .md 格式的文档！");
        return;
      }

      // Extract root folder name from relative path
      const firstPath = mdFiles[0].webkitRelativePath || mdFiles[0].name;
      const rootFolderName = firstPath.includes("/") ? firstPath.split("/")[0] : "本地文件夹";

      // Parse markdown files
      const docMap = {};
      const catMap = {};

      for (let i = 0; i < mdFiles.length; i++) {
        const file = mdFiles[i];
        const relPath = file.webkitRelativePath || file.name;
        const parts = relPath.split("/");
        
        let catName = "根目录文档";
        if (parts.length > 2) {
          catName = parts[1]; // Subdirectory name
        }

        const content = await file.text();
        const docId = file.name.replace(".md", "");
        const uniqueId = `${catName}_${docId}`.replace(/[^\w\u4e00-\u9fa5\-]+/g, "_");

        const meta = parseMarkdownMetadata(content, file.name);

        const item = {
          id: uniqueId,
          filename: file.name,
          rel_path: relPath,
          title: meta.title,
          tier: meta.tier,
          status: meta.status,
          headings: meta.headings,
          content: content,
          category_id: catName,
          category_name: catName
        };

        docMap[uniqueId] = item;
        if (!catMap[catName]) catMap[catName] = [];
        catMap[catName].push(uniqueId);
      }

      // Build categories & order
      const categories = [];
      const order = [];

      Object.keys(catMap).sort().forEach(catName => {
        const docIds = catMap[catName];
        const catItems = [];
        docIds.forEach(id => {
          const doc = docMap[id];
          catItems.push({
            id: doc.id,
            filename: doc.filename,
            rel_path: doc.rel_path,
            title: doc.title,
            tier: doc.tier,
            status: doc.status
          });
          order.push(id);
        });
        categories.push({
          id: catName,
          name: catName,
          items: catItems
        });
      });

      const wsId = "custom_" + Date.now();
      const customWs = {
        id: wsId,
        name: `📂 ${rootFolderName}`,
        path: rootFolderName,
        badge: `${order.length} 篇`,
        total_docs: order.length,
        categories: categories,
        docs: docMap,
        order: order,
        isCustom: true
      };

      state.workspaces[wsId] = customWs;
      saveRecentWorkspace(customWs);
      switchWorkspace(wsId);
    });
  }

  function parseMarkdownMetadata(content, filename) {
    const titleMatch = content.match(/^#\s+(.+)$/m);
    const title = titleMatch ? titleMatch[1].trim() : filename.replace(".md", "");

    const tierMatch = content.match(/权威度评级\*\*:?\s*\*?\*?([^\n\*\>]+)/);
    const tier = tierMatch ? tierMatch[1].trim() : "本地导入文档";

    const statusMatch = content.match(/状态\*\*:?\s*\*?\*?([^\n\|\*\>]+)/);
    const status = statusMatch ? statusMatch[1].trim() : "已加载";

    const headings = [];
    const hRegex = /^(#{2,3})\s+(.+)$/gm;
    let match;
    while ((match = hRegex.exec(content)) !== null) {
      const level = match[1].length;
      const hTitle = match[2].trim();
      const cleanTitle = hTitle.replace(/\[([^\]]+)\]\([^\)]+\)/g, "$1").replace(/[`\*_]/g, "");
      const slug = cleanTitle.toLowerCase().replace(/[^\w\u4e00-\u9fa5\-]+/g, "-").replace(/^-+|-+$/g, "");
      headings.push({ level, title: cleanTitle, raw: hTitle, anchor: slug });
    }

    return { title, tier, status, headings };
  }

  // Theme Management
  function initTheme() {
    document.documentElement.setAttribute("data-theme", state.theme);
    updateThemeIcon();
  }

  function toggleTheme() {
    state.theme = state.theme === "light" ? "dark" : "light";
    localStorage.setItem("mup_docs_theme", state.theme);
    document.documentElement.setAttribute("data-theme", state.theme);
    updateThemeIcon();
    renderDoc(state.currentDocId);
  }

  function updateThemeIcon() {
    const btn = document.getElementById("themeToggleBtn");
    if (btn) {
      btn.innerHTML = state.theme === "dark" ? "☀️" : "🌙";
      btn.title = state.theme === "dark" ? "切换为浅色主题" : "切换为深色主题";
    }
  }

  // Font Size
  function initFontSize() {
    document.documentElement.style.setProperty("--content-font-size", fontSizes[state.fontSizeIndex]);
  }

  function cycleFontSize() {
    state.fontSizeIndex = (state.fontSizeIndex + 1) % fontSizes.length;
    localStorage.setItem("mup_docs_fontsize", state.fontSizeIndex);
    document.documentElement.style.setProperty("--content-font-size", fontSizes[state.fontSizeIndex]);
  }

  // Mermaid
  function initMermaid() {
    if (window.mermaid) {
      mermaid.initialize({
        startOnLoad: false,
        theme: state.theme === "dark" ? "dark" : "default",
        securityLevel: "loose",
        fontFamily: "var(--font-sans)"
      });
    }
  }

  // Router
  function initRouter() {
    window.addEventListener("hashchange", handleHashChange);
    if (!window.location.hash) {
      const defaultDoc = window.DOCS_DATA.order[0] || "README";
      window.location.hash = `#ws=${state.activeWorkspaceId}&doc=${defaultDoc}`;
    } else {
      handleHashChange();
    }
  }

  function handleHashChange() {
    const hash = window.location.hash.substring(1);
    const params = new URLSearchParams(hash);
    const ws = params.get("ws");
    const docId = params.get("doc");
    const section = params.get("section");

    // Handle workspace change from URL
    if (ws && state.workspaces[ws] && ws !== state.activeWorkspaceId) {
      state.activeWorkspaceId = ws;
      window.DOCS_DATA = state.workspaces[ws];
      localStorage.setItem("mup_docs_active_workspace", ws);
      updateWorkspaceButton();
      renderWorkspaceDropdownList();
      initSidebar();
    }

    const fallbackDoc = window.DOCS_DATA.order[0] || "README";
    const targetDoc = (docId && window.DOCS_DATA.docs[docId]) ? docId : fallbackDoc;

    renderDoc(targetDoc, section);
  }

  function navigateTo(docId, section = null) {
    let hash = `#ws=${state.activeWorkspaceId}&doc=${docId}`;
    if (section) {
      hash += `&section=${section}`;
    }
    window.location.hash = hash;
  }

  // Sidebar
  function initSidebar() {
    const navContainer = document.getElementById("sidebarNav");
    if (!navContainer || !window.DOCS_DATA) return;

    let html = "";
    window.DOCS_DATA.categories.forEach(cat => {
      html += `<div class="nav-category" data-cat="${cat.id}">
        <div class="category-header" onclick="window.app.toggleCategory('${cat.id}')">
          <span>${cat.name}</span>
          <span class="cat-toggle-icon">▾</span>
        </div>
        <ul class="category-items" id="cat-items-${cat.id}">`;

      cat.items.forEach(item => {
        let badgeHtml = "";
        const tier = item.tier || "";
        if (tier.includes("Tier 0")) {
          badgeHtml = `<span class="nav-item-badge tier-0">T0</span>`;
        } else if (tier.includes("Tier 1")) {
          badgeHtml = `<span class="nav-item-badge tier-1">T1</span>`;
        } else if (tier.includes("Tier 2")) {
          badgeHtml = `<span class="nav-item-badge tier-2">T2</span>`;
        }

        html += `<li>
          <a class="nav-item" id="nav-${item.id}" href="#ws=${state.activeWorkspaceId}&doc=${item.id}" onclick="event.preventDefault(); window.app.navigateTo('${item.id}');">
            <span class="nav-item-title">${item.title}</span>
            ${badgeHtml}
          </a>
        </li>`;
      });

      html += `</ul></div>`;
    });

    navContainer.innerHTML = html;

    // Filter input
    const filterInput = document.getElementById("sidebarFilter");
    if (filterInput) {
      filterInput.value = "";
      filterInput.addEventListener("input", (e) => {
        const query = e.target.value.toLowerCase().trim();
        document.querySelectorAll(".nav-item").forEach(item => {
          const text = item.innerText.toLowerCase();
          item.parentElement.style.display = text.includes(query) ? "" : "none";
        });
      });
    }
  }

  window.toggleCategory = function(catId) {
    const list = document.getElementById(`cat-items-${catId}`);
    if (list) {
      const isHidden = list.style.display === "none";
      list.style.display = isHidden ? "" : "none";
    }
  };

  // Render Document
  async function renderDoc(docId, scrollToSection = null) {
    state.currentDocId = docId;
    localStorage.setItem(`mup_docs_last_doc_${state.activeWorkspaceId}`, docId);

    const doc = window.DOCS_DATA.docs[docId];
    if (!doc) return;

    // Highlight active nav
    document.querySelectorAll(".nav-item").forEach(el => el.classList.remove("active"));
    const activeNav = document.getElementById(`nav-${docId}`);
    if (activeNav) {
      activeNav.classList.add("active");
      activeNav.scrollIntoView({ block: "nearest" });
    }

    // Breadcrumbs
    const breadcrumbCurrent = document.getElementById("breadcrumbCurrent");
    const breadcrumbCategory = document.getElementById("breadcrumbCategory");
    const breadcrumbWorkspace = document.getElementById("breadcrumbWorkspace");

    if (breadcrumbWorkspace) breadcrumbWorkspace.innerText = window.DOCS_DATA.name;
    if (breadcrumbCategory) breadcrumbCategory.innerText = doc.category_name;
    if (breadcrumbCurrent) breadcrumbCurrent.innerText = doc.title;

    // Header Card
    const headerCard = document.getElementById("docHeaderCard");
    let tierClass = "tier-1";
    const tier = doc.tier || "";
    if (tier.includes("Tier 0")) tierClass = "tier-0";
    else if (tier.includes("Tier 2")) tierClass = "tier-2";

    headerCard.innerHTML = `
      <div class="doc-header-top">
        <span class="doc-code-pill">${doc.filename}</span>
        ${doc.tier ? `<span class="tier-pill ${tierClass}">${doc.tier}</span>` : ""}
        ${doc.status ? `<span class="status-pill">${doc.status}</span>` : ""}
      </div>
      <h1 class="doc-title-main">${doc.title}</h1>
      <div class="doc-meta-row">
        <span><strong>文档路径:</strong> ${doc.rel_path}</span>
        <span><strong>所属工作区:</strong> ${window.DOCS_DATA.name}</span>
      </div>
    `;

    // Process & Render Markdown
    const markdownBody = document.getElementById("markdownBody");
    const processedHtml = await processMarkdown(doc.content);
    markdownBody.innerHTML = processedHtml;

    // Post Process Code Highlighting
    if (window.Prism) {
      markdownBody.querySelectorAll("pre code").forEach(block => {
        Prism.highlightElement(block);
      });
    }

    // Post Process Mermaid Diagrams
    await renderMermaidDiagrams(markdownBody);

    // Render TOC
    renderTOC(doc.headings);

    // Render Page Nav Buttons
    renderPageNav(docId);

    // Scroll to section or top
    if (scrollToSection) {
      setTimeout(() => {
        const el = document.getElementById(scrollToSection);
        if (el) el.scrollIntoView({ behavior: "smooth" });
      }, 100);
    } else {
      document.getElementById("mainContent").scrollTop = 0;
    }
  }

  // Resolve a relative Markdown link against the current document's path.
  // Paths in the data bundle are repository-root-relative, e.g.
  //   docs/04-调研与对标/hub.md + ../09-规范与手册/manual.md -> docs/09-规范与手册/manual.md
  //   docs/04-调研与对标/hub.md + ../../_recon/report.md    -> _recon/report.md
  function resolveDocPath(baseRel, href) {
    const clean = (href || "").split("#")[0].replace(/^<|>$/g, "").trim();
    if (!clean) return "";
    if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(clean) || clean.startsWith("/")) return "";
    const baseParts = (baseRel || "").split("/").slice(0, -1);
    for (const part of clean.split("/")) {
      if (!part || part === ".") continue;
      if (part === "..") {
        if (baseParts.length) baseParts.pop();
        continue;
      }
      baseParts.push(part);
    }
    return baseParts.join("/");
  }

  function docIdForHref(href) {
    const doc = window.DOCS_DATA.docs[state.currentDocId];
    if (!doc) return null;
    const raw = (href || "").split("#")[0].replace(/^<|>$/g, "").trim();
    if (!raw || /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(raw) || raw.startsWith("/")) return null;
    const resolved = resolveDocPath(doc.rel_path, raw);
    const index = window.DOCS_DATA.path_index || {};
    const candidates = [resolved];
    try { candidates.push(decodeURIComponent(resolved)); } catch (e) { /* ignore */ }
    for (const candidate of candidates) {
      if (candidate.endsWith(".md")) {
        const key = candidate.slice(0, -3);
        if (index[key]) return index[key];
        try {
          const decoded = decodeURIComponent(key);
          if (index[decoded]) return index[decoded];
        } catch (e) { /* ignore */ }
      }
    }
    // Legacy fallback: unique filename match in the current workspace.
    const filename = raw.split("/").pop();
    if (filename && filename.endsWith(".md")) {
      const matches = Object.values(window.DOCS_DATA.docs).filter(d => d.filename === filename);
      if (matches.length === 1) return matches[0].id;
    }
    return null;
  }

  function externalHref(href) {
    const raw = (href || "").split("#")[0].replace(/^<|>$/g, "").trim();
    if (!raw || /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(raw) || raw.startsWith("/")) return href;
    const doc = window.DOCS_DATA.docs[state.currentDocId];
    if (!doc) return href;
    const resolved = resolveDocPath(doc.rel_path, raw);
    if (!resolved) return href;
    // The viewer lives at docs/viewer/, so ../../ reaches the repository root.
    return "../../" + resolved.split("/").map(encodeURIComponent).join("/");
  }

  // Markdown Processor
  async function processMarkdown(content) {
    let md = content;

    // 1. Protect & Render KaTeX Blocks ($$ ... $$)
    const mathBlocks = [];
    md = md.replace(/\$\$([\s\S]*?)\$\$/g, (match, formula) => {
      const id = `___MATH_BLOCK_${mathBlocks.length}___`;
      let rendered = "";
      try {
        if (window.katex) {
          rendered = katex.renderToString(formula.trim(), { displayMode: true, throwOnError: false });
        } else {
          rendered = `<div class="katex-display">\\[ ${formula} \\]</div>`;
        }
      } catch (e) {
        rendered = `<div class="katex-error">${e.message}</div>`;
      }
      mathBlocks.push(rendered);
      return id;
    });

    // 2. Protect & Render Inline Math ($ ... $)
    const inlineMath = [];
    md = md.replace(/\$([^\$\n]+?)\$/g, (match, formula) => {
      const id = `___MATH_INLINE_${inlineMath.length}___`;
      let rendered = "";
      try {
        if (window.katex) {
          rendered = katex.renderToString(formula.trim(), { displayMode: false, throwOnError: false });
        } else {
          rendered = `\\( ${formula} \\)`;
        }
      } catch (e) {
        rendered = formula;
      }
      inlineMath.push(rendered);
      return id;
    });

    // 3. GitHub Callout Alerts (> [!NOTE], etc.)
    md = md.replace(/^>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*\n((?:>.*(?:\n|$))*)/gim, (match, type, body) => {
      const t = type.toLowerCase();
      const cleanBody = body.replace(/^>\s?/gm, "");
      const titles = {
        note: "备注 (Note)",
        tip: "技巧与建议 (Tip)",
        important: "重要规范 (Important)",
        warning: "风险警告 (Warning)",
        caution: "绝对红线警示 (Caution)"
      };
      return `<div class="callout callout-${t}">
        <div class="callout-header">${titles[t] || type}</div>
        <div class="callout-body">\n\n${cleanBody}\n\n</div>
      </div>\n`;
    });

    // 4. Custom Badges ([Observed], etc.)
    md = md.replace(/\[Observed\]/g, `<span class="badge-observed">Observed 证实</span>`);
    md = md.replace(/\[Derived\]/g, `<span class="badge-derived">Derived 推导</span>`);
    md = md.replace(/\[Inferred\]/g, `<span class="badge-inferred">Inferred 推断</span>`);
    md = md.replace(/\[Unknown[^\]]*\]/g, `<span class="badge-unknown">Unknown 待钉</span>`);

    // 5. Marked Parsing
    let html = "";
    if (window.marked) {
      const renderer = new marked.Renderer();
      
      renderer.heading = function(text, level, raw) {
        const cleanTitle = raw.replace(/\[([^\]]+)\]\([^\)]+\)/g, "$1").replace(/[`\*_]/g, "").trim();
        const slug = cleanTitle.toLowerCase().replace(/[^\w\u4e00-\u9fa5\-]+/g, "-").replace(/^-+|-+$/g, "");
        return `<h${level} id="${slug}">${text}</h${level}>`;
      };

      renderer.code = function(code, lang) {
        if (lang === "mermaid") {
          return `<div class="mermaid-container"><div class="mermaid">${code}</div></div>`;
        }
        const language = lang || "text";
        return `<div class="code-block-wrapper">
          <div class="code-header">
            <span class="code-lang">${language}</span>
            <button class="code-copy-btn" onclick="window.app.copyCode(this)">复制</button>
          </div>
          <pre><code class="language-${language}">${escapeHtml(code)}</code></pre>
        </div>`;
      };

      renderer.link = function(href, title, text) {
        const safeTitle = title ? ` title="${escapeHtml(title)}"` : "";

        // Same-document anchor: keep it in the reader instead of changing the route.
        if (href && href.startsWith("#") && href.length > 1) {
          const anchor = href.slice(1);
          return `<a href="${href}"${safeTitle} onclick="event.preventDefault(); window.app.scrollToHeading('${anchor}');">${text}</a>`;
        }

        const docId = docIdForHref(href);
        if (docId) {
          const hashIndex = href.indexOf("#");
          const section = hashIndex >= 0 ? href.slice(hashIndex + 1) : "";
          const hash = `#ws=${state.activeWorkspaceId}&doc=${docId}${section ? `&section=${section}` : ""}`;
          const call = section
            ? `window.app.navigateTo('${docId}', '${section}')`
            : `window.app.navigateTo('${docId}')`;
          return `<a href="${hash}"${safeTitle} onclick="event.preventDefault(); ${call};">${text}</a>`;
        }

        const external = externalHref(href);
        return `<a href="${external}"${safeTitle} target="_blank" rel="noopener">${text}</a>`;
      };

      marked.setOptions({ renderer: renderer, gfm: true, breaks: false });
      html = marked.parse(md);
    } else {
      html = md;
    }

    // 6. Restore KaTeX Blocks
    mathBlocks.forEach((math, idx) => {
      html = html.replace(`___MATH_BLOCK_${idx}___`, math);
      html = html.replace(`<p>___MATH_BLOCK_${idx}___</p>`, math);
    });

    inlineMath.forEach((math, idx) => {
      html = html.replace(`___MATH_INLINE_${idx}___`, math);
    });

    return html;
  }

  // Mermaid Rendering
  async function renderMermaidDiagrams(container) {
    if (!window.mermaid) return;
    const mermaidDivs = container.querySelectorAll(".mermaid");
    if (!mermaidDivs.length) return;

    mermaid.initialize({
      startOnLoad: false,
      theme: state.theme === "dark" ? "dark" : "default",
      fontFamily: "var(--font-sans)"
    });

    for (let i = 0; i < mermaidDivs.length; i++) {
      const el = mermaidDivs[i];
      const code = el.innerText.trim();
      const id = `mermaid-svg-${Date.now()}-${i}`;
      try {
        const { svg } = await mermaid.render(id, code);
        el.innerHTML = svg;
      } catch (err) {
        console.error("Mermaid Render Error:", err);
        el.innerHTML = `<pre class="mermaid-error">流程图渲染错误: ${err.message}</pre>`;
      }
    }
  }

  // TOC
  function renderTOC(headings) {
    const tocList = document.getElementById("tocList");
    if (!tocList) return;

    if (!headings || headings.length === 0) {
      tocList.innerHTML = `<li class="toc-item"><span class="toc-link" style="color:var(--text-dim)">无次级目录</span></li>`;
      return;
    }

    let html = "";
    headings.forEach(h => {
      html += `<li class="toc-item level-${h.level}">
        <a class="toc-link" href="#ws=${state.activeWorkspaceId}&doc=${state.currentDocId}&section=${h.anchor}" onclick="event.preventDefault(); window.app.scrollToHeading('${h.anchor}');">
          ${h.title}
        </a>
      </li>`;
    });
    tocList.innerHTML = html;

    initScrollSpy();
  }

  function initScrollSpy() {
    const mainContent = document.getElementById("mainContent");
    const headings = Array.from(document.querySelectorAll(".markdown-body h2, .markdown-body h3"));
    if (!headings.length) return;

    mainContent.onscroll = () => {
      const scrollPos = mainContent.scrollTop + 100;
      let activeId = "";

      for (let i = headings.length - 1; i >= 0; i--) {
        if (headings[i].offsetTop <= scrollPos) {
          activeId = headings[i].id;
          break;
        }
      }

      document.querySelectorAll(".toc-link").forEach(link => {
        link.classList.toggle("active", activeId && link.getAttribute("href").includes(`section=${activeId}`));
      });
    };
  }

  window.scrollToHeading = function(anchor) {
    const el = document.getElementById(anchor);
    if (el) {
      el.scrollIntoView({ behavior: "smooth" });
    }
  };

  // Footer Navigation
  function renderPageNav(currentDocId) {
    const navContainer = document.getElementById("pageNav");
    if (!navContainer || !window.DOCS_DATA) return;

    const order = window.DOCS_DATA.order;
    const currentIndex = order.indexOf(currentDocId);

    const prevDoc = currentIndex > 0 ? window.DOCS_DATA.docs[order[currentIndex - 1]] : null;
    const nextDoc = currentIndex < order.length - 1 ? window.DOCS_DATA.docs[order[currentIndex + 1]] : null;

    let html = "";
    if (prevDoc) {
      html += `<a class="page-nav-btn" href="#ws=${state.activeWorkspaceId}&doc=${prevDoc.id}" onclick="event.preventDefault(); window.app.navigateTo('${prevDoc.id}');">
        <span class="page-nav-label">← 上一篇</span>
        <span class="page-nav-title">${prevDoc.title}</span>
      </a>`;
    } else {
      html += `<div></div>`;
    }

    if (nextDoc) {
      html += `<a class="page-nav-btn" style="text-align:right; margin-left:auto;" href="#ws=${state.activeWorkspaceId}&doc=${nextDoc.id}" onclick="event.preventDefault(); window.app.navigateTo('${nextDoc.id}');">
        <span class="page-nav-label">下一篇 →</span>
        <span class="page-nav-title">${nextDoc.title}</span>
      </a>`;
    }

    navContainer.innerHTML = html;
  }

  // Header Tools
  function initHeaderTools() {
    document.getElementById("themeToggleBtn")?.addEventListener("click", toggleTheme);
    document.getElementById("fontSizeBtn")?.addEventListener("click", cycleFontSize);
    document.getElementById("focusModeBtn")?.addEventListener("click", toggleFocusMode);
    document.getElementById("printBtn")?.addEventListener("click", () => window.print());
  }

  function toggleFocusMode() {
    state.focusMode = !state.focusMode;
    document.body.classList.toggle("focus-mode", state.focusMode);
    const btn = document.getElementById("focusModeBtn");
    if (btn) btn.classList.toggle("active", state.focusMode);
  }

  // Full-text Search across current workspace
  function initSearch() {
    const trigger = document.getElementById("searchTrigger");
    const modal = document.getElementById("searchModalBackdrop");
    const input = document.getElementById("searchInput");

    if (!trigger || !modal || !input) return;

    const openSearch = () => {
      modal.classList.add("open");
      input.focus();
      input.select();
    };

    const closeSearch = () => {
      modal.classList.remove("open");
    };

    trigger.addEventListener("click", openSearch);

    modal.addEventListener("click", (e) => {
      if (e.target === modal) closeSearch();
    });

    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "k") {
        e.preventDefault();
        openSearch();
      } else if (e.key === "/" && document.activeElement !== input) {
        e.preventDefault();
        openSearch();
      } else if (e.key === "Escape" && modal.classList.contains("open")) {
        closeSearch();
      }
    });

    input.addEventListener("input", (e) => {
      performSearch(e.target.value.trim());
    });

    input.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        state.selectedSearchResult = Math.min(state.selectedSearchResult + 1, state.searchResults.length - 1);
        updateSelectedSearchResult();
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        state.selectedSearchResult = Math.max(state.selectedSearchResult - 1, 0);
        updateSelectedSearchResult();
      } else if (e.key === "Enter") {
        e.preventDefault();
        if (state.searchResults[state.selectedSearchResult]) {
          const item = state.searchResults[state.selectedSearchResult];
          closeSearch();
          navigateTo(item.docId);
        }
      }
    });
  }

  function performSearch(query) {
    const resultsContainer = document.getElementById("searchResults");
    if (!query || query.length < 2) {
      state.searchResults = [];
      resultsContainer.innerHTML = `<div style="padding: 24px; text-align: center; color: var(--text-dim);">请输入至少 2 个字符开始检索当前文档库 (${window.DOCS_DATA.name})...</div>`;
      return;
    }

    const matches = [];
    const q = query.toLowerCase();

    Object.values(window.DOCS_DATA.docs).forEach(doc => {
      let score = 0;
      let snippet = "";

      if (doc.title.toLowerCase().includes(q)) {
        score += 50;
      }

      const idx = doc.content.toLowerCase().indexOf(q);
      if (idx !== -1) {
        score += 10;
        const start = Math.max(0, idx - 40);
        const end = Math.min(doc.content.length, idx + query.length + 60);
        let text = doc.content.substring(start, end).replace(/\n/g, " ");
        snippet = text.replace(new RegExp(query, "gi"), match => `<mark>${match}</mark>`);
      }

      if (score > 0) {
        matches.push({
          docId: doc.id,
          title: doc.title,
          category: doc.category_name,
          snippet: snippet || doc.content.substring(0, 100),
          score: score
        });
      }
    });

    matches.sort((a, b) => b.score - a.score);
    state.searchResults = matches.slice(0, 25);
    state.selectedSearchResult = 0;

    if (state.searchResults.length === 0) {
      resultsContainer.innerHTML = `<div style="padding: 24px; text-align: center; color: var(--text-dim);">在当前文档库中未发现与 "${escapeHtml(query)}" 相关的知识条目</div>`;
      return;
    }

    let html = "";
    state.searchResults.forEach((item, idx) => {
      html += `<div class="search-result-item ${idx === 0 ? "selected" : ""}" id="search-item-${idx}" onclick="window.app.selectSearch(${idx})">
        <div class="search-result-cat">${item.category}</div>
        <div class="search-result-title">${item.title}</div>
        <div class="search-result-snippet">${item.snippet}</div>
      </div>`;
    });

    resultsContainer.innerHTML = html;
  }

  function updateSelectedSearchResult() {
    document.querySelectorAll(".search-result-item").forEach((el, idx) => {
      el.classList.toggle("selected", idx === state.selectedSearchResult);
      if (idx === state.selectedSearchResult) {
        el.scrollIntoView({ block: "nearest" });
      }
    });
  }

  function selectSearch(index) {
    if (state.searchResults[index]) {
      const item = state.searchResults[index];
      document.getElementById("searchModalBackdrop").classList.remove("open");
      navigateTo(item.docId);
    }
  }

  // Copy Code
  window.copyCode = function(button) {
    const wrapper = button.closest(".code-block-wrapper");
    const code = wrapper ? wrapper.querySelector("code").innerText : "";
    if (code) {
      navigator.clipboard.writeText(code).then(() => {
        button.innerText = "已复制!";
        button.style.color = "#4ade80";
        setTimeout(() => {
          button.innerText = "复制";
          button.style.color = "";
        }, 1800);
      });
    }
  };

  function escapeHtml(text) {
    return text.replace(/[&<>"']/g, m => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;'
    }[m]));
  }

  // Expose API
  window.app = {
    navigateTo,
    scrollToHeading,
    selectSearch,
    copyCode: window.copyCode,
    switchWorkspace,
    toggleCategory: window.toggleCategory
  };

})();
