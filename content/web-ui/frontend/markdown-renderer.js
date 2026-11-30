import { marked } from 'https://cdn.jsdelivr.net/npm/marked@18.3.0/lib/marked.esm.js';
import DOMPurify from 'https://cdn.jsdelivr.net/npm/dompurify@3.5.0/+esm';

const MARKDOWN_BODY_STYLESHEET = `
    .markdown-body h1 { font-size: 1.5rem; font-weight: bold; margin-top: 1rem; margin-bottom: 0.5rem; color: #f9fafb; }
    .markdown-body h2 { font-size: 1.25rem; font-weight: bold; margin-top: 1rem; margin-bottom: 0.5rem; color: #f9fafb; }
    .markdown-body h3 { font-size: 1.1rem; font-weight: bold; margin-top: 0.75rem; margin-bottom: 0.25rem; color: #f9fafb; }
    .markdown-body p { margin-bottom: 0.75rem; line-height: 1.5; }
    .markdown-body ul { list-style-type: disc; padding-left: 1.5rem; margin-bottom: 0.75rem; }
    .markdown-body ol { list-style-type: decimal; padding-left: 1.5rem; margin-bottom: 0.75rem; }
    .markdown-body li { margin-bottom: 0.25rem; }
    .markdown-body blockquote { border-left: 4px solid #374151; padding-left: 1rem; color: #9ca3af; margin-bottom: 0.75rem; font-style: italic; }
    .markdown-body hr { border-color: #1f2937; margin: 1.5rem 0; }
    .markdown-body table { width: 100%; border-collapse: collapse; margin-bottom: 1rem; }
    .markdown-body th, .markdown-body td { border: 1px solid #1f2937; padding: 0.5rem 0.75rem; text-align: left; }
    .markdown-body th { background-color: #111827; color: #6ee7b7; font-weight: 600; }
    .markdown-body tr:nth-child(even) { background-color: rgba(17, 24, 39, 0.4); }
    .markdown-body code:not(pre code) { background-color: #111827; color: #6ee7b7; padding: 0.15rem 0.35rem; border-radius: 0.25rem; font-family: monospace; font-size: 0.875rem; border: 1px solid #1f2937; }
    .markdown-body a { color: #6ee7b7; text-decoration: underline; }
`;

function escapeHtml(s) {
    return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

marked.use({
    renderer: {
        code({ text, lang }) {
            return `
                <div tabindex="-1" class="my-3 rounded-lg border border-[#1f2937] bg-[#030712] overflow-hidden">
                    <div class="bg-[#111827] px-3 py-1 text-xs text-[#6ee7b7] font-mono border-b border-[#1f2937] flex justify-between items-center">
                        <span>${escapeHtml(lang || 'code')}</span>
                        <span class="text-[10px] text-[#6b7280]">custom renderer</span>
                    </div>
                    <pre class="p-3 whitespace-pre-wrap text-sm text-[#f3f4f6] font-mono"><code>${text}</code></pre>
                </div>
            `;
        }
    }
});

function injectMarkdownBodyStylesheet() {
    const style = document.createElement('style');
    style.setAttribute('data-markdown-body', '');
    style.textContent = MARKDOWN_BODY_STYLESHEET;
    document.head.appendChild(style);
}

injectMarkdownBodyStylesheet();

export function renderMarkdown(text) {
    const html = marked.parse(escapeHtml(text), { breaks: true });
    return DOMPurify.sanitize(html, {
        ADD_TAGS: ['mytag'],
        ADD_ATTR: ['class', 'tabindex'],
    });
}