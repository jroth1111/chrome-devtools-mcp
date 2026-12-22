// Copyright 2026 The Chromium Authors
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

import type {CDPSession, Page} from './third_party/browser.js';
import {logger} from './utils/logger.js';
import {setPageHeld, TabControl, targetIdOf} from './utils/tabControl.js';

export type HandoffOutcome =
  'returned' | 'stopped' | 'closed' | 'cancelled' | 'pending';

const WORLD_NAME = 'chrome-devtools-mcp-handoff';
const BINDING_NAME = '__chromeDevToolsMcpHandoff';

/**
 * Runs in an isolated world of every document while the user holds the tab.
 * The page can't read the closed shadow root or call the binding, and only
 * trusted clicks count, so the page can't give the tab back by itself.
 */
function showHandoffBar(bindingName: string, reason: string): void {
  const key = '__chromeDevToolsMcpHandoffBar';
  if (Reflect.has(globalThis, key)) {
    return;
  }
  Reflect.set(globalThis, key, () => undefined);
  const notify = (message: string) => {
    const binding: unknown = Reflect.get(globalThis, bindingName);
    if (typeof binding === 'function') {
      binding(message);
    }
  };
  const isTop = window === window.top;
  const host = document.createElement('div');
  const onUse = (event: Event) => {
    if (event.isTrusted && event.target !== host) {
      notify('used');
    }
  };
  for (const type of ['keydown', 'pointerdown', 'input']) {
    window.addEventListener(type, onUse, {capture: true});
  }
  window.addEventListener('blur', () => {
    // Events inside a frame from another website do not arrive here.
    if (document.activeElement instanceof HTMLIFrameElement) {
      notify('used');
    }
  });
  if (!isTop) {
    return;
  }
  host.popover = 'manual';
  host.style.cssText =
    'all:initial;position:fixed;inset:auto 0 24px 0;margin:auto;width:max-content;max-width:90vw;z-index:2147483647;border:0;padding:0;background:transparent;overflow:visible;';
  const root = host.attachShadow({mode: 'closed'});
  const bar = document.createElement('div');
  bar.style.cssText =
    'display:flex;gap:12px;align-items:center;padding:10px 12px 10px 18px;border-radius:24px;background:#1f1f1f;color:#fff;font:14px system-ui,sans-serif;box-shadow:0 4px 20px rgba(0,0,0,.4);';
  const label = document.createElement('span');
  label.textContent = `You have control: ${reason}`;
  const createButton = (text: string, background: string) => {
    const button = document.createElement('button');
    button.textContent = text;
    button.style.cssText = `border:0;border-radius:16px;padding:8px 14px;cursor:pointer;color:#fff;font:inherit;font-weight:600;background:${background};`;
    return button;
  };
  const giveBack = createButton('Give back to agent', '#0b57d0');
  const stop = createButton('Stop agent', '#5f6368');
  const show = () => {
    // A modal dialog makes everything outside it inert.
    const dialogs = document.querySelectorAll('dialog:modal');
    const parent = dialogs[dialogs.length - 1] ?? document.documentElement;
    if (parent && host.parentNode !== parent) {
      parent.append(host);
      host.showPopover();
    }
  };
  const timer = setInterval(show, 500);
  const remove = () => {
    clearInterval(timer);
    host.remove();
    Reflect.deleteProperty(globalThis, key);
  };
  giveBack.addEventListener('click', event => {
    if (event.isTrusted) {
      remove();
      notify('returned');
    }
  });
  stop.addEventListener('click', event => {
    if (event.isTrusted) {
      stop.remove();
      label.textContent = 'Agent stopped. The tab stays yours.';
      notify('stopped');
    }
  });
  bar.append(label, giveBack, stop);
  root.append(bar);
  Reflect.set(globalThis, key, remove);
  show();
}

const handoffs = new WeakMap<Page, UserHandoff>();

/** Gives a tab to the user until they click the button that returns it. */
export class UserHandoff {
  readonly #page: Page;
  readonly #targetId: string;
  readonly #control: TabControl;
  #session?: CDPSession;
  #wasUsed = false;
  #outcome: HandoffOutcome = 'pending';
  #waiters = new Set<() => void>();

  private constructor(page: Page) {
    this.#page = page;
    this.#targetId = targetIdOf(page);
    this.#control = TabControl.forPage(page);
  }

  static get(page: Page): UserHandoff | undefined {
    return handoffs.get(page);
  }

  static async start(page: Page, reason: string): Promise<UserHandoff> {
    const previous = handoffs.get(page);
    if (previous?.isActive) {
      return previous;
    }
    const handoff = new UserHandoff(page);
    const wasHeld = handoff.#control.isHeld(handoff.#targetId);
    handoff.#control.hold(handoff.#targetId, reason);
    setPageHeld(page, true);
    handoffs.set(page, handoff);
    try {
      await handoff.#showBar(reason);
    } catch (error) {
      // Without the bar the user could not return the tab. A tab that was
      // already held stays held, because only the user can return it.
      if (!wasHeld) {
        handoff.#control.release(handoff.#targetId);
        setPageHeld(page, false);
      }
      handoffs.delete(page);
      await handoff.#session?.detach().catch(() => undefined);
      throw error;
    }
    return handoff;
  }

  /** Whether the user still controls the tab. */
  get isActive(): boolean {
    return this.#outcome === 'pending' || this.#outcome === 'stopped';
  }

  async #showBar(reason: string): Promise<void> {
    const session = await this.#page.createCDPSession();
    this.#session = session;
    session.on('Runtime.bindingCalled', event => {
      if (event.name === BINDING_NAME) {
        this.#onAnswer(event.payload);
      }
    });
    this.#page.once('close', () => {
      this.#control.forget(this.#targetId);
      this.#finish('closed');
    });
    await session.send('Page.enable');
    await session.send('Runtime.enable');
    await session.send('Runtime.addBinding', {
      name: BINDING_NAME,
      executionContextName: WORLD_NAME,
    });
    await session.send('Page.addScriptToEvaluateOnNewDocument', {
      source: `(${showHandoffBar.toString()})(${JSON.stringify(BINDING_NAME)}, ${JSON.stringify(reason)})`,
      worldName: WORLD_NAME,
      runImmediately: true,
    });
    await this.#page.bringToFront();
  }

  /**
   * Takes the tab back on behalf of the agent. Only possible while the user has
   * not touched the page, because it can contain what they typed.
   */
  async cancel(): Promise<void> {
    if (this.#outcome !== 'pending' || !this.#session) {
      throw new Error(
        'The user stopped you and keeps this page. Only they can give it back.',
      );
    }
    const {frameTree} = await this.#session.send('Page.getFrameTree');
    // Returns the existing world, in which the bar runs.
    const {executionContextId} = await this.#session.send(
      'Page.createIsolatedWorld',
      {frameId: frameTree.frame.id, worldName: WORLD_NAME},
    );
    // Reports about earlier use arrive before the answers to these calls.
    if (this.#wasUsed) {
      throw new Error(
        'The user has already used this page. Ask them to click "Give back to agent".',
      );
    }
    await this.#session.send('Runtime.evaluate', {
      contextId: executionContextId,
      expression: 'globalThis.__chromeDevToolsMcpHandoffBar?.()',
    });
    this.#giveBack('cancelled');
  }

  #giveBack(outcome: 'returned' | 'cancelled'): void {
    this.#control.release(this.#targetId);
    setPageHeld(this.#page, false);
    // Detaching also removes the script from future documents.
    this.#session?.detach().catch(error => {
      logger?.('Failed to detach the handoff session', error);
    });
    this.#finish(outcome);
  }

  #onAnswer(answer: string): void {
    if (answer === 'used') {
      this.#wasUsed = true;
    } else if (answer === 'returned' && this.isActive) {
      this.#giveBack('returned');
    } else if (answer === 'stopped' && this.#outcome === 'pending') {
      this.#finish('stopped');
    }
  }

  #finish(outcome: HandoffOutcome): void {
    this.#outcome = outcome;
    for (const waiter of this.#waiters) {
      waiter();
    }
    this.#waiters.clear();
  }

  /** Resolves with 'pending' if the user did not answer in time. */
  async wait(timeoutMs: number, signal?: AbortSignal): Promise<HandoffOutcome> {
    if (this.#outcome !== 'pending') {
      return this.#outcome;
    }
    const {promise, resolve} = Promise.withResolvers<void>();
    const timer = setTimeout(resolve, timeoutMs);
    this.#waiters.add(resolve);
    signal?.addEventListener('abort', () => resolve(), {once: true});
    try {
      await promise;
    } finally {
      clearTimeout(timer);
      this.#waiters.delete(resolve);
    }
    signal?.throwIfAborted();
    return this.#outcome;
  }
}
