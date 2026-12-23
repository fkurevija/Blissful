/**
 * Documentation Module
 * Handles markdown rendering and navigation for documentation tab
 */

class DocumentationViewer {
    constructor() {
        this.currentDoc = 'README';
        this.cache = new Map();
        this.init();
    }

    /**
     * Stable fragment id per doc, so sidebar links target real sections
     * (href="#getting-started") instead of href="#", and doc sections stay
     * directly linkable via the URL hash. marked.js heading ids are derived
     * from heading text; these ids pin each doc's first heading instead.
     */
    static DOC_FRAGMENTS = {
        README: 'overview',
        'getting-started': 'getting-started',
        configuration: 'configuration',
        'youtube-login': 'youtube-login',
        'request-system': 'request-system',
        troubleshooting: 'troubleshooting',
    };

    init() {
        // Wait for marked.js to load, or use fallback
        if (typeof marked === 'undefined') {
            console.warn('marked.js not loaded, using basic rendering');
            this.useBasicRenderer = true;
        } else {
            // Configure marked.js
            marked.setOptions({
                breaks: true,
                gfm: true,
                headerIds: true,
                mangle: false,
                sanitize: false,
                smartLists: true,
                smartypants: true
            });
            this.useBasicRenderer = false;
        }

        this.setupEventListeners();

        // Honor an initial hash so a doc opened via URL lands on its section.
        const fragment = location.hash.replace(/^#/, '');
        const docName = Object.keys(DocumentationViewer.DOC_FRAGMENTS).find(
            key => DocumentationViewer.DOC_FRAGMENTS[key] === fragment);
        this.loadDocument(docName ? docName : 'README'); // Load initial document
    }

    setupEventListeners() {
        // Documentation link clicks
        document.addEventListener('click', (e) => {
            if (e.target.classList.contains('doc-link')) {
                e.preventDefault();
                const docName = e.target.dataset.doc;
                this.loadDocument(docName);
                
                // Update active state
                document.querySelectorAll('.doc-link').forEach(link => {
                    link.classList.remove('active');
                });
                e.target.classList.add('active');
            }
        });

        // Keep doc sections directly linkable: back/forward navigation and
        // direct hash URLs load the matching doc or scroll to its section.
        window.addEventListener('hashchange', () => {
            const fragment = location.hash.replace(/^#/, '');
            if (!fragment) {
                return;
            }
            const docName = Object.keys(DocumentationViewer.DOC_FRAGMENTS).find(
                key => DocumentationViewer.DOC_FRAGMENTS[key] === fragment);
            if (docName && docName !== this.currentDoc) {
                this.loadDocument(docName);
            } else {
                const el = document.getElementById(fragment);
                if (el) {
                    el.scrollIntoView({ block: 'start' });
                }
            }
        });
    }

    // Pin the rendered doc to its stable fragment id, scroll to the section,
    // and rewrite the URL hash (no page navigation) so the section is
    // directly linkable and survives reload and back/forward.
    anchorDoc(docName, viewer) {
        const fragment = DocumentationViewer.DOC_FRAGMENTS[docName];
        if (!fragment) {
            return;
        }
        // marked.js derives heading ids from heading text; override the first
        // heading's id so the fragment always resolves to this doc's section.
        const first = viewer.querySelector('h1, h2');
        if (first) {
            first.id = fragment;
        }
        const target = viewer.querySelector('#' + fragment) || first;
        if (target) {
            target.scrollIntoView({ block: 'start' });
        }
        history.replaceState(null, document.title,
                             location.pathname + '#' + fragment + location.search);
    }

    async loadDocument(docName) {
        this.currentDoc = docName;
        const viewer = document.getElementById('markdown-viewer');
        
        if (!viewer) {
            console.error('Markdown viewer element not found');
            return;
        }

        // Show loading state
        viewer.innerHTML = `
            <div class="loading">
                <div class="spinner"></div>
                <p>Loading documentation...</p>
            </div>
        `;

        try {
            // Check cache first
            if (this.cache.has(docName)) {
                this.renderMarkdown(this.cache.get(docName), viewer);
                return;
            }

            // Fetch markdown file
            const response = await fetch(`/api/docs/${docName}`);
            
            if (!response.ok) {
                throw new Error(`HTTP ${response.status}: ${response.statusText}`);
            }

            const markdown = await response.text();
            
            // Cache the content
            this.cache.set(docName, markdown);
            
            // Render markdown
            this.renderMarkdown(markdown, viewer);

            // Pin the doc to its stable fragment id so the rendered section is
            // scrollable and directly linkable via the URL hash.
            this.anchorDoc(docName, viewer);

        } catch (error) {
            console.error('Error loading documentation:', error);
            viewer.innerHTML = `
                <div style="text-align: center; padding: 60px; color: #e74c3c;">
                    <h2>📄 Documentation Not Found</h2>
                    <p>Could not load <strong>${docName}.md</strong></p>
                    <p style="font-size: 14px; color: #666;">${error.message}</p>
                    <button onclick="documentationViewer.loadDocument('README')" 
                            style="margin-top: 20px; padding: 10px 20px; background: var(--primary-color); color: white; border: none; border-radius: 6px; cursor: pointer;">
                        Back to Overview
                    </button>
                </div>
            `;
        }
    }

    renderMarkdown(markdown, container) {
        if (this.useBasicRenderer) {
            // Fallback: Basic text rendering
            container.innerHTML = `<pre style="white-space: pre-wrap; font-family: system-ui;">${this.escapeHtml(markdown)}</pre>`;
        } else {
            // Use marked.js for proper markdown rendering
            try {
                const html = marked.parse(markdown);
                container.innerHTML = html;
                
                // Add syntax highlighting if available
                if (typeof Prism !== 'undefined') {
                    Prism.highlightAllUnder(container);
                }
                
                // Smooth scroll to top
                container.scrollTop = 0;
                
                // Handle internal documentation links
                container.querySelectorAll('a[href*="#!/documentation"]').forEach(link => {
                    const href = link.getAttribute('href');
                    const match = href.match(/doc=([^&]+)/);
                    if (match) {
                        const docName = match[1];
                        link.addEventListener('click', (e) => {
                            e.preventDefault();
                            this.loadDocument(docName);
                            
                            // Update sidebar active state
                            document.querySelectorAll('.doc-link').forEach(navLink => {
                                if (navLink.dataset.doc === docName) {
                                    document.querySelectorAll('.doc-link').forEach(l => l.classList.remove('active'));
                                    navLink.classList.add('active');
                                }
                            });
                        });
                        // Visual indicator that it's an internal link
                        link.style.cursor = 'pointer';
                    }
                });
                
                // Make external links open in new tab
                container.querySelectorAll('a[href^="http"]').forEach(link => {
                    // Skip if already handled as internal doc link
                    if (!link.getAttribute('href').includes('#!/documentation')) {
                        link.setAttribute('target', '_blank');
                        link.setAttribute('rel', 'noopener noreferrer');
                    }
                });

            } catch (error) {
                console.error('Error rendering markdown:', error);
                container.innerHTML = `<pre>${this.escapeHtml(markdown)}</pre>`;
            }
        }
    }

    escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text;
        return div.innerHTML;
    }

    clearCache() {
        this.cache.clear();
    }

    reloadCurrent() {
        this.cache.delete(this.currentDoc);
        this.loadDocument(this.currentDoc);
    }
}

// Initialize documentation viewer when tab is shown
let documentationViewer = null;

function initDocumentation() {
    if (!documentationViewer) {
        documentationViewer = new DocumentationViewer();
        console.log('📚 Documentation viewer initialized');
    }
}

// Auto-initialize if documentation tab is active
document.addEventListener('DOMContentLoaded', () => {
    // Check if documentation tab exists
    const docTab = document.getElementById('documentation');
    if (docTab) {
        // Initialize when tab becomes visible
        const observer = new MutationObserver((mutations) => {
            mutations.forEach((mutation) => {
                if (mutation.target.classList.contains('active')) {
                    initDocumentation();
                }
            });
        });

        observer.observe(docTab, {
            attributes: true,
            attributeFilter: ['class']
        });

        // Also initialize if tab is already active
        if (docTab.classList.contains('active')) {
            initDocumentation();
        }
    }
});

// Publish a live accessor: the viewer is created lazily, so inline handlers
// always resolve the current instance instead of a stale null global.
Object.defineProperty(window, 'documentationViewer', {
    configurable: true,
    get: function () { return documentationViewer; }
});
window.Blissful.register({
    initDocumentation: initDocumentation,
    DocumentationViewer: DocumentationViewer
});
