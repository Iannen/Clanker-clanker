import { BaseComponent, register } from './base-component.js';

const html = `
    <details class="content-section mb-2 rounded-2xl max-w-[70%] w-full text-[#e5e7eb]" data-bind-attr="open:open">
        <summary tabindex="-1" class="cursor-pointer select-none px-3 py-2 text-xs font-mono text-[#6ee7b7] list-none">
            (<span data-bind="icon"></span>, ctrl+2) Content: <span data-bind="length"></span> characters
        </summary>
        <div class="content-body px-4 whitespace-pre-wrap w-full text-left leading-[1.6]" data-bind="content"></div>
    </details>
`;

const className = 'flex flex-col w-full items-end transition-all duration-200 rounded-xl p-2 my-4';
const hostAttrs = { tabindex: '-1' };

class UserMessage extends BaseComponent {
    html = html;
    className = className;
    hostAttrs = hostAttrs;

    counter = 0;

    boundProps = {
        content: { initial: '' },
        collapsed: { initial: false },
        open: { derive: () => !this.collapsed },
        length: { derive: () => this.content?.length ?? 0 },
        icon: { derive: () => this.open ? '▼' : '▶' },
    };

    listeners = [
        { target: '.content-section', event: 'toggle', handler: (e) => {
            const open = e.target.open;
            if (this.collapsed !== !open) this.collapsed = !open;
        } },
    ];

    toggleContent() {
        this.collapsed = !this.collapsed;
    }

    setSelected(selected) {
        this.classList.toggle('bg-[#111827]/80', Boolean(selected));
        this.classList.toggle('shadow-[0_0_0_1px_#10b981]', Boolean(selected));
    }

    scrollIntoView(options = {}) {
        super.scrollIntoView({ behavior: 'smooth', block: 'nearest', ...options });
    }
}

register('user-message', UserMessage);